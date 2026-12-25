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
    state = query(["docker", "inspect", cid])[0]["State"]
    if state["Status"] != "running":
        raise RuntimeError(f"container {cid} is {state['Status']}, not running")
    if fault["type"] == "pause":
        return {"do": [step("docker", "pause", cid)], "undo": [step("docker", "unpause", cid, ok_if="not paused")]}
    return {"do": [step("docker", fault["type"], cid)], "undo": [step("docker", "start", cid)]}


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
    """Applies one fault at a time and guarantees an undo attempt."""

    def __init__(self, targets, hub, workdir):
        self.targets, self.hub = targets, hub
        self.journal = Path(workdir) / "active-fault.json"
        self.active = None

    def _write(self, entry):
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.journal.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(entry, f, indent=2)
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
            self.active = {"proxy": fault["target"]}
            self.hub.set(fault["target"], fault)
            return
        self.active = {"fault": fault, "undo": plan["undo"]}
        self._write(self.active)
        for s in plan["do"]:
            # Never cancel a command whose answer the undo needs.
            out = run_cmd(s["argv"], cancel=None if plan.get("capture") else cancel)
            if cap := plan.get("capture"):
                value = json.loads(out)
                for k in cap["path"]:
                    value = value[k]
                self.active["undo"] = [{**u, "argv": [a.replace(cap["as"], str(value)) for a in u["argv"]]}
                                       for u in plan["undo"]]
                self._write(self.active)

    def undo(self):
        a, self.active = self.active, None
        if a and "proxy" in a:
            self.hub.set(a["proxy"], None)
        elif a:
            self._replay(a)

    def _replay(self, entry):
        for s in entry["undo"]:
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
        self.journal.unlink(missing_ok=True)

    def heal(self):
        if not self.journal.exists():
            return None
        entry = json.loads(self.journal.read_text())
        self._replay(entry)
        return entry["fault"]
