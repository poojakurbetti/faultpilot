"""Turn a validated fault into inject and undo steps, and journal the undo.

The undo is written to disk before the fault is applied. If faultpilot is
killed mid-experiment, `faultpilot heal` replays it.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path

from . import clouds
from .clouds import step


class Cancelled(RuntimeError):
    pass


def run_cmd(argv, timeout=900, cancel=None):
    """Run a command to completion, or kill it when `cancel` (an Event) is set."""
    try:
        # Its own session, so Ctrl-C in the terminal cannot cut an undo short.
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             stdin=subprocess.DEVNULL, start_new_session=True)
    except FileNotFoundError:
        raise RuntimeError(f"`{argv[0]}` is not installed or not on PATH") from None
    except OSError as e:
        raise RuntimeError(f"`{argv[0]}` could not be started: {e.strerror or e}") from None
    deadline = time.time() + timeout
    while True:
        try:
            out, err = p.communicate(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            stop = cancel is not None and cancel.is_set()
            if stop or time.time() > deadline:
                os.killpg(p.pid, signal.SIGKILL)
                p.communicate()
                if stop:
                    raise Cancelled(f"`{' '.join(argv[:4])} ...` was cancelled") from None
                raise RuntimeError(f"`{' '.join(argv[:4])} ...` timed out after {timeout}s") from None
    if p.returncode:
        raise RuntimeError(f"`{' '.join(argv[:6])}` failed: {(err or out).strip()[-600:]}")
    return out


def query(argv):
    out = run_cmd(argv, timeout=120)
    try:
        return json.loads(out)
    except ValueError:
        raise RuntimeError(f"`{' '.join(argv[:4])}` did not return JSON") from None


def prepare(target: dict, fault: dict) -> dict:
    """Read current state and return {'do': [...], 'undo': [...]}. Changes nothing."""
    kind = target["kind"]
    if kind == "command":
        f = target["faults"][fault["type"]]
        return {"do": [step(*f["inject"])], "undo": [step(*f["revert"])]}
    if kind == "docker":
        return _docker(target, fault)
    if kind == "kubernetes":
        return _kubernetes(target, fault)
    return clouds.plan(target, fault, query)


def _docker(t, fault):
    cid = t.get("container")
    if not cid:
        cmd = ["docker", "ps", "-q", "--filter", f"label=com.docker.compose.service={t['compose_service']}"]
        if t.get("compose_project"):
            cmd += ["--filter", f"label=com.docker.compose.project={t['compose_project']}"]
        ids = run_cmd(cmd, 30).split()
        if len(ids) != 1:
            raise RuntimeError(f"compose service {t['compose_service']!r} matches {len(ids)} running containers; "
                               "need exactly 1 (set compose_project or container)")
        cid = ids[0]
    info = query(["docker", "inspect", cid])[0]
    if info["State"]["Status"] != "running":
        raise RuntimeError(f"container {cid} is {info['State']['Status']}, not running")
    if info["HostConfig"].get("AutoRemove") and fault["type"] in ("stop", "kill", "memory-limit"):
        raise RuntimeError(f"container {cid} was started with --rm, so Docker would delete it when it stops")
    more = {"cpu-limit": _cpu, "memory-limit": _memory, "disconnect": _disconnect,
            "packet-loss": _netns, "dns-down": _netns}.get(fault["type"])
    if more:
        plan = more(t, cid, fault, info)
        # The app may have died from the fault (out of memory, say). This does nothing if it is still running.
        plan["undo"].insert(0, step("docker", "start", cid))
        return plan
    if fault["type"] == "pause":
        return {"do": [step("docker", "pause", cid)], "undo": [step("docker", "unpause", cid, ok_if="not paused")]}
    return {"do": [step("docker", fault["type"], cid)], "undo": [step("docker", "start", cid)]}


def _cpu(t, cid, fault, info):
    host = info["HostConfig"]
    if host.get("NanoCpus"):  # started with --cpus; Docker refuses to mix that with a quota
        return {"do": [step("docker", "update", "--cpus", fault["percent"] / 100, cid)],
                "undo": [step("docker", "update", "--cpus", host["NanoCpus"] / 1e9, cid)]}
    cmd = ["docker", "update", "--cpu-period"]
    return {"do": [step(*cmd, 100000, "--cpu-quota", int(fault["percent"] * 1000), cid)],
            "undo": [step(*cmd, host.get("CpuPeriod") or 100000, "--cpu-quota", host.get("CpuQuota") or -1, cid)]}


def _memory(t, cid, fault, info):
    host = info["HostConfig"]
    # Docker cannot set memory or swap back to "no limit", so an unlimited container gets the whole machine instead.
    before = host.get("Memory") or query(["docker", "info", "--format", "{{json .MemTotal}}"])
    swap = max(host.get("MemorySwap") or 0, 0) or 2 * before
    size = int(fault["mb"] * 1024 * 1024)
    cmd = ["docker", "update", "--memory"]
    return {"do": [step(*cmd, size, "--memory-swap", size, cid)],
            "undo": [step(*cmd, before, "--memory-swap", swap, cid)]}


def _disconnect(t, cid, fault, info):
    nets = info["NetworkSettings"]["Networks"]
    if not nets or set(nets) & {"host", "none"}:
        raise RuntimeError(f"container {cid} is not on a network it can be disconnected from")
    undo = []
    for name, n in nets.items():
        aliases = [a for a in n.get("Aliases") or [] if not info["Id"].startswith(a)]
        # The default bridge takes no aliases.
        flags = [] if name == "bridge" else [x for a in aliases for x in ("--alias", a)]
        for key, flag in (("IPv4Address", "--ip"), ("IPv6Address", "--ip6")):
            if (n.get("IPAMConfig") or {}).get(key):
                flags += [flag, n["IPAMConfig"][key]]
        undo.append(step("docker", "network", "connect", *flags, name, cid, ok_if="already exists"))
    return {"do": [step("docker", "network", "disconnect", name, cid) for name in nets], "undo": undo}


def _netns(t, cid, fault, info):
    """Run tc or iptables from a helper container inside the target's network."""
    mode = info["HostConfig"].get("NetworkMode", "")
    if mode in ("host", "none") or mode.startswith("container:"):
        raise RuntimeError(f"container {cid} shares its network ({mode}), so this fault would hit more than the container")
    image = t.get("tools_image", "nicolaka/netshoot")
    try:
        run_cmd(["docker", "image", "inspect", image], 60)
    except RuntimeError:
        run_cmd(["docker", "pull", "--quiet", image])
    run = ["docker", "run", "--rm", "--network", f"container:{info['Id']}", "--cap-add", "NET_ADMIN", image]
    if fault["type"] == "packet-loss":
        found = re.findall(r"^qdisc (\S+) .*?\bdev (eth\d+) root", run_cmd([*run, "tc", "qdisc", "show"], 120), re.M)
        if not found or any(kind != "noqueue" for kind, _ in found):
            raise RuntimeError(f"container {cid} already has traffic rules of its own; refusing to replace them")
        rule, devs = [*run, "tc", "qdisc"], [dev for _, dev in found]
        return {"do": [step(*rule, "add", "dev", d, "root", "netem", "loss", f"{fault['percent']:g}%") for d in devs],
                "undo": [step(*rule, "del", "dev", d, "root", ok_if="No such file|Invalid argument|handle of zero|Cannot find device")
                         for d in devs]}
    do, undo = [], []
    for proto in ("udp", "tcp"):
        # The mangle table sees the query before Docker redirects it to its own resolver.
        rule = ["OUTPUT", "-p", proto, "--dport", "53", "-j", "DROP"]
        do.append(step(*run, "iptables", "-t", "mangle", "-I", *rule))
        undo.append(step(*run, "iptables", "-t", "mangle", "-D", *rule, ok_if="does a matching rule exist|Bad rule"))
    return {"do": do, "undo": undo}


def _kubernetes(t, fault):
    base = ["kubectl", "--context", t["context"], "--namespace", t["namespace"]]
    if fault["type"] == "scale":
        dep = f"deployment/{t['deployment']}"
        now = query([*base, "get", dep, "-o", "json"])["spec"].get("replicas", 1)
        cmd = [*base, "scale", dep]
        return {"do": [step(*cmd, f"--replicas={fault['replicas']}")], "undo": [step(*cmd, f"--replicas={now}")]}
    pods = query([*base, "get", "pods", "-l", t["selector"], "-o", "json"])["items"]
    pods = [p["metadata"] for p in pods
            if p.get("status", {}).get("phase") == "Running" and not p["metadata"].get("deletionTimestamp")]
    if len(pods) < fault["count"]:
        raise RuntimeError(f"selector {t['selector']!r} matches {len(pods)} running pods, need {fault['count']}")
    names = [p["name"] for p in pods[: fault["count"]] if p.get("ownerReferences")]
    if len(names) < fault["count"]:
        raise RuntimeError("refusing to delete a pod with no controller: nothing would recreate it")
    return {"do": [step(*base, "delete", "pod", *names, "--grace-period=0", "--force")], "undo": []}


class Injector:
    """Applies faults and guarantees an undo attempt for every one of them."""

    def __init__(self, targets, hub, workdir):
        self.targets, self.hub = targets, hub
        self.journal = Path(workdir) / "active-fault.json"
        self.active = []

    def _write(self, entries):
        """Save what must be undone. An empty list removes the journal."""
        entries = [e for e in entries if "undo" in e]
        if not entries:
            self.journal.unlink(missing_ok=True)
            return
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.journal.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(entries, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.journal)

    def prepare(self, fault):
        if self.journal.exists():
            raise RuntimeError("an earlier fault was never undone; run `faultpilot heal` first")
        target = self.targets[fault["target"]]
        return None if target["kind"] == "proxy" else prepare(target, fault)

    def inject(self, fault, plan, cancel=None):
        if plan is None:
            self.active.append({"fault": fault})
            self.hub.set(fault["target"], fault)
            return
        entry = {"fault": fault, "undo": plan["undo"]}
        self.active.append(entry)
        self._write(self.active)
        for s in plan["do"]:
            # Never cancel a command whose answer the undo needs, or a docker one: the daemon would
            # finish it anyway, possibly after the undo.
            keep = plan.get("capture") or s["argv"][0] == "docker"
            out = run_cmd(s["argv"], cancel=None if keep else cancel)
            if cap := plan.get("capture"):
                value = json.loads(out)
                for k in cap["path"]:
                    value = value[k]
                entry["undo"] = [{**u, "argv": [a.replace(cap["as"], str(value)) for a in u["argv"]]}
                                 for u in plan["undo"]]
                self._write(self.active)

    def undo(self):
        """Undo everything, newest first. One failure never stops the others."""
        self._undo_all(self.active)

    def _undo_all(self, entries):
        problems = []
        for e in reversed(list(entries)):
            try:
                if "undo" in e:
                    self._replay(e)
                else:
                    self.hub.set(e["fault"]["target"], None)
                entries.remove(e)
                self._write(entries)
            except Exception as x:  # whatever went wrong, the other faults still need undoing
                problems.append(str(x))
        if problems:
            raise RuntimeError("; ".join(problems))

    def _replay(self, entry):
        problems = []
        for s in entry["undo"]:
            try:
                self._undo_step(s)
            except RuntimeError as e:
                problems.append(str(e))
        if problems:
            raise RuntimeError("; ".join(problems))

    def _undo_step(self, s):
        if any("{captured}" in x for x in s["argv"]):
            raise RuntimeError("the fault may have started but its id was never returned; check the cloud console, "
                               f"then delete {self.journal}")
        attempt, deadline = 0, time.time() + 900
        while True:
            try:
                run_cmd(s["argv"])
                break
            except RuntimeError as e:
                if s.get("ok_if") and re.search(s["ok_if"], str(e), re.I):
                    break
                if s.get("retry_if") and re.search(s["retry_if"], str(e)) and time.time() < deadline:
                    time.sleep(5)
                    continue
                attempt += 1
                if attempt == 3:
                    raise RuntimeError(f"COULD NOT UNDO THE FAULT: {e}. It may still be active. Fix the cause, "
                                       "then run `faultpilot heal`.") from None
                time.sleep(2 * attempt)

    def heal(self):
        """Undo what a crashed run left behind. Returns the faults it undid."""
        if not self.journal.exists():
            return []
        entries = json.loads(self.journal.read_text())
        entries = [entries] if isinstance(entries, dict) else entries  # written by version 0.1
        faults = [e["fault"] for e in entries]
        self._undo_all(entries)
        return faults
