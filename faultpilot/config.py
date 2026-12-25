"""Load and validate faultpilot.yaml.

People and the AI planner go through the same `check_experiment`, so a plan
written by a model can never do anything a hand-written one could not.
"""

from __future__ import annotations

import copy
import math
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from . import clouds, evidence


class ConfigError(Exception):
    def __init__(self, errors):
        self.errors = [errors] if isinstance(errors, str) else list(errors)
        super().__init__("\n".join(self.errors))


# fault -> {param: (default, minimum, maximum)}
PROXY_FAULTS = {
    "latency": {"latency_ms": (500, 1, 30000), "jitter_ms": (0, 0, 10000), "percent": (100, 1, 100)},
    "error": {"status": (503, 400, 599), "percent": (100, 1, 100)},
    "down": {},
    "blackhole": {},
    "throttle": {"kbps": (64, 1, 1000000)},
}
DOCKER_FAULTS = {
    "pause": {}, "kill": {}, "stop": {},
    "cpu-limit": {"percent": (10, 1, 100)},         # of one core
    "memory-limit": {"mb": (64, 6, 1048576)},
    "disconnect": {},                               # off every Docker network
    "packet-loss": {"percent": (20, 1, 100)},
    "dns-down": {},
}
KUBERNETES_FAULTS = {"pod-kill": {"count": (1, 1, 50)}, "scale": {"replicas": (0, 0, 100)}}

GUARDRAILS = {
    "allowed_hosts": ["localhost", "127.0.0.1", "::1"],
    "max_rate": 100,
    "max_fault_duration": "120s",
    "allow_production": False,
    "abort_error_rate": 0.9,
    "abort_p95_ms": None,  # default: 5x slo.p95_ms
    "abort_window": "5s",
    "unattended_kinds": ["proxy", "docker"],
}
PHASES = {"baseline": "10s", "fault": "20s", "recovery": "15s"}
EXPERIMENT_KEYS = {"name", "hypothesis", "fault", "also", "phases", "rate", "expect"}
MAX_FAULTS = 3
# Ceilings for protected environments. The config can lower them, never raise them.
PRODUCTION = {"max_fault_duration": 30, "abort_error_rate": 0.05, "abort_window": 5, "max_percent": 10}
# Faults that hit one instance, or a small share of calls. The rest take out everything at once.
PRODUCTION_FAULTS = {"latency", "error", "packet-loss", "pod-kill", "stop", "reboot", "restart", "reset", "stop-task",
                     "run-template", "run-experiment"}


def seconds(value) -> float:
    if isinstance(value, bool):
        raise ValueError(f"not a duration: {value!r}")
    if isinstance(value, (int, float)) and 0 <= value < math.inf:
        return float(value)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(ms|s|m)?\s*", str(value))
    if not m:
        raise ValueError(f"not a duration: {value!r} (use 500ms, 10s or 2m)")
    return float(m[1]) * {"ms": 0.001, "s": 1, "m": 60, None: 1}[m[2]]


def _expand(value, missing):
    if isinstance(value, str):
        def sub(m):
            got = os.environ.get(m[1], m[2])
            if got is None:
                missing.add(m[1])
                return ""
            return got
        return re.sub(r"\$\{([A-Za-z_]\w*)(?::-([^}]*))?\}", sub, value)
    if isinstance(value, dict):
        return {k: _expand(v, missing) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v, missing) for v in value]
    return value


def merge(base, over):
    """Deep-merge maps. Lists and scalars are replaced; null removes a key."""
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def faults_for(target: dict) -> dict:
    """Every fault this target supports, with parameter bounds."""
    kind = target.get("kind")
    if kind == "proxy":
        table = dict(PROXY_FAULTS)
        if target.get("protocol", "http") == "tcp":
            table.pop("error")
    elif kind == "docker":
        table = DOCKER_FAULTS
    elif kind == "kubernetes":
        table = dict(KUBERNETES_FAULTS)
        if not target.get("deployment"):
            table.pop("scale")
        if not target.get("selector"):
            table.pop("pod-kill")
    elif kind == "command":
        table = {name: {} for name in (target.get("faults") or {})}
    elif kind in clouds.KINDS:
        table = clouds.faults_for(target)
    else:
        table = {}
    allow = target.get("allow")
    return {k: v for k, v in table.items() if not allow or k in allow}


class Config:
    def __init__(self, raw: dict, root: Path, env: str | None = None):
        if not isinstance(raw, dict):
            raise ConfigError("the config file must be a YAML map")
        self.root = Path(root)
        envs = raw.get("environments") or {}
        self.env_names = list(envs)
        env = env or os.environ.get("FAULTPILOT_ENV") or raw.get("default_environment")
        base = {k: v for k, v in raw.items() if k not in ("environments", "default_environment")}
        if env:
            if env not in envs:
                raise ConfigError(f"unknown environment {env!r}; this file defines: {', '.join(envs) or 'none'}")
            base = merge(base, envs[env])
        elif envs:
            raise ConfigError(f"choose an environment with --env: {', '.join(envs)}")
        missing: set = set()
        self.data = d = _expand(base, missing)
        if missing:
            raise ConfigError([f"environment variable {m} is not set" for m in sorted(missing)])
        self.env = env or d.get("environment") or "default"
        self.name = str(d.get("name") or "system")
        self.description = str(d.get("description") or "")
        self.load = d.get("load") or {}
        self.slo = {"max_error_rate": 0.01, "p95_ms": 1000, "recover_within": "10s", **(d.get("slo") or {})}
        self.targets = d.get("targets") or {}
        self.guardrails = {**GUARDRAILS, **(d.get("guardrails") or {})}
        self.ai = d.get("ai") or {}
        self.evidence = d.get("evidence") or {}
        self.phases = {**PHASES, **(d.get("phases") or {})}
        self._validate()
        if self.protected:
            g = self.guardrails
            g["max_fault_duration"] = min(seconds(g["max_fault_duration"]), PRODUCTION["max_fault_duration"])
            g["abort_window"] = min(seconds(g["abort_window"]), PRODUCTION["abort_window"])
            g["abort_error_rate"] = min(g["abort_error_rate"], PRODUCTION["abort_error_rate"])
            g["abort_p95_ms"] = min(g["abort_p95_ms"] or 1e9, 2 * self.slo["p95_ms"])
        self.experiments = [self.check_experiment(e) for e in d.get("experiments") or []]
        names = [e["name"] for e in self.experiments]
        dup = {n for n in names if names.count(n) > 1}
        if dup:
            raise ConfigError(f"duplicate experiment names: {', '.join(sorted(dup))}")

    @classmethod
    def load_file(cls, path, env=None):
        path = Path(path)
        if not path.exists():
            raise ConfigError(f"{path} not found; run `faultpilot init` to create one")
        try:
            raw = yaml.safe_load(path.read_text())
        except yaml.YAMLError as e:
            raise ConfigError(f"{path} is not valid YAML: {e}") from None
        return cls(raw, path.resolve().parent, env)

    @property
    def protected(self) -> bool:
        """A production-looking name always counts; the config can add protection but not remove it."""
        return (self.data.get("protected") is True
                or bool(re.search(r"(^|[-_.])(prod|production|live)($|[-_.])", self.env, re.I)))

    def faults_for(self, name) -> dict:
        """What may be done to this target here, with bounds."""
        target = self.targets[name]
        table = faults_for(target)
        if not self.protected:
            return table
        if target["kind"] != "command":
            table = {k: v for k, v in table.items() if k in PRODUCTION_FAULTS}
        limits = {"percent": PRODUCTION["max_percent"], "count": 1}
        return {kind: {k: (min(d, limits.get(k, d)), lo, min(hi, limits.get(k, hi))) for k, (d, lo, hi) in spec.items()}
                for kind, spec in table.items()}

    def _validate(self):
        errs = []
        ld = self.load
        url = urlsplit(str(ld.get("base_url") or ""))
        if url.scheme not in ("http", "https") or not url.hostname:
            errs.append("load.base_url must be an http(s) URL")
        elif url.hostname not in [str(h).lower() for h in self.guardrails["allowed_hosts"]]:
            errs.append(f"load.base_url host {url.hostname!r} is not in guardrails.allowed_hosts; "
                        "add it only if you own it or may load-test it")
        rate = ld.setdefault("rate", 10)
        top = self.guardrails["max_rate"]
        if not isinstance(rate, int) or isinstance(rate, bool) or not isinstance(top, int) or not 1 <= rate <= top:
            errs.append(f"load.rate must be a whole number from 1 to {self.guardrails['max_rate']} (guardrails.max_rate)")
        for key, src in (("timeout", ld), ):
            try:
                seconds(src.setdefault(key, "5s"))
            except ValueError as e:
                errs.append(f"load.{key}: {e}")
        for key in ("max_fault_duration", "abort_window"):
            try:
                seconds(self.guardrails[key])
            except ValueError as e:
                errs.append(f"guardrails.{key}: {e}")
        if ld.get("script"):
            if not (self.root / ld["script"]).is_file():
                errs.append(f"load.script {ld['script']!r} not found")
        else:
            reqs = ld.get("requests")
            if not isinstance(reqs, list) or not reqs:
                errs.append("load.requests needs at least one request (or set load.script)")
            for i, r in enumerate(reqs if isinstance(reqs, list) else []):
                if not isinstance(r, dict) or not str(r.get("path", "")).startswith("/"):
                    errs.append(f"load.requests[{i}] needs a path starting with /")
        if self.protected and not self.guardrails["allow_production"]:
            errs.append(f"environment {self.env!r} looks like production; set guardrails.allow_production: true to permit it")
        g = self.guardrails
        rate = g["abort_error_rate"]
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 < rate <= 1:
            errs.append("guardrails.abort_error_rate must be a number above 0 and up to 1")
        if not isinstance(g["max_rate"], int) or isinstance(g["max_rate"], bool) or g["max_rate"] < 1:
            errs.append("guardrails.max_rate must be a whole number of at least 1")
        for where, key, value in (("guardrails", "allow_production", g["allow_production"]),
                                  ("ai", "send_evidence", self.ai.get("send_evidence", False)),
                                  ("", "protected", self.data.get("protected", False))):
            if not isinstance(value, bool):
                errs.append(f"{where + '.' if where else ''}{key} must be true or false")
        limit = self.guardrails["abort_p95_ms"]
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, (int, float)) or not 0 < limit < math.inf):
            errs.append("guardrails.abort_p95_ms must be a number of milliseconds")
        for name, t in self.targets.items():
            errs += [f"targets.{name}: {e}" for e in self._target_errors(t)]
        for name, source in self.evidence.items():
            errs += [f"evidence.{name}: {e}" for e in evidence.errors(source)]
        if errs:
            raise ConfigError(errs)

    @staticmethod
    def _target_errors(t):
        if not isinstance(t, dict):
            return ["must be a map"]
        kind = t.get("kind")
        need = {"proxy": ["listen", "upstream"], "docker": [], "kubernetes": ["context", "namespace"],
                "command": ["faults"]}
        if kind in clouds.KINDS:
            errs = clouds.errors(t)
        elif kind in need:
            errs = [f"{k} is required" for k in need[kind] if not t.get(k)]
        else:
            return [f"unknown kind {kind!r}; use {', '.join([*need, *clouds.KINDS])}"]
        if kind == "proxy":
            for k in ("listen", "upstream"):
                if t.get(k) and not re.fullmatch(r".+:\d{1,5}", str(t[k])):
                    errs.append(f"{k} must be host:port")
            if t.get("protocol", "http") not in ("http", "tcp"):
                errs.append("protocol must be http or tcp")
        if kind == "docker" and not (t.get("container") or t.get("compose_service")):
            errs.append("container or compose_service is required")
        if kind == "kubernetes" and not (t.get("selector") or t.get("deployment")):
            errs.append("selector or deployment is required")
        if kind == "command" and isinstance(t.get("faults"), dict):
            for n, f in t["faults"].items():
                for part in ("inject", "revert"):
                    if not (isinstance(f, dict) and isinstance(f.get(part), list)
                            and f[part] and all(isinstance(a, str) for a in f[part])):
                        errs.append(f"faults.{n}.{part} must be a list of arguments, e.g. [\"systemctl\", \"stop\", \"redis\"]")
        if not errs and not faults_for(t):
            errs.append("no usable faults (check `allow`)")
        return errs

    def check_experiment(self, e) -> dict:
        """Return a normalized experiment, or raise ConfigError."""
        if not isinstance(e, dict):
            raise ConfigError("an experiment must be a map")
        name = str(e.get("name") or "")
        errs = []
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name):
            errs.append("name must be lowercase letters, digits, dots and dashes (max 64)")
        if set(e) - EXPERIMENT_KEYS:
            errs.append(f"unknown keys: {', '.join(sorted(map(str, set(e) - EXPERIMENT_KEYS)))}")

        def number(v, lo, hi, label):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                errs.append(f"{label} must be a number from {lo:g} to {hi:g}")
            return v

        def check_fault(fault):
            fault = fault if isinstance(fault, dict) else {}
            target = self.targets.get(str(fault.get("target")))
            if target is None:
                errs.append(f"fault.target must be one of: {', '.join(self.targets) or '(no targets configured)'}")
                return None
            table = self.faults_for(fault["target"])
            kind = str(fault.get("type"))
            if kind not in table:
                errs.append(f"fault.type for {fault['target']} must be one of: {', '.join(table)}")
                return None
            given = {k: v for k, v in fault.items() if k not in ("target", "type")}
            if set(given) - set(table[kind]):
                errs.append(f"unknown fault parameters: {', '.join(sorted(set(given) - set(table[kind])))}")
            params = {}
            for k, (default, lo, hi) in table[kind].items():
                params[k] = number(given.get(k, default), lo, hi, f"fault.{k}")
            return {"target": fault["target"], "type": kind, **params}

        extra = e.get("also") or []
        if not isinstance(extra, list) or len(extra) >= MAX_FAULTS:
            errs.append(f"also must be a list of at most {MAX_FAULTS - 1} more faults")
            extra = []
        if extra and self.protected:
            errs.append("combined faults are not allowed in a protected environment")
        faults = [check_fault(f) for f in [e.get("fault"), *extra]]
        hit = [f["target"] for f in faults if f]
        if len(set(hit)) < len(hit):
            errs.append("combined faults must each have a different target")
        phases = {}
        given_phases = {**self.phases, **(e.get("phases") or {})}
        if set(given_phases) - set(PHASES):
            errs.append("phases accepts baseline, fault and recovery")
        for k in PHASES:
            try:
                phases[k] = seconds(given_phases[k])
                if phases[k] < 3:
                    errs.append(f"phases.{k} must be at least 3s to measure anything")
            except ValueError as x:
                errs.append(f"phases.{k}: {x}")
        limit = seconds(self.guardrails["max_fault_duration"])
        if phases.get("fault", 0) > limit:
            errs.append(f"phases.fault is over guardrails.max_fault_duration ({limit:g}s)")
        rate = number(e.get("rate", self.load["rate"]), 1, self.guardrails["max_rate"], "rate")
        given_expect = e.get("expect") or {}
        if set(given_expect) - {"max_error_rate", "p95_ms", "recover_within"}:
            errs.append("expect accepts max_error_rate, p95_ms and recover_within")
        expect = {
            "max_error_rate": number(given_expect.get("max_error_rate", self.slo["max_error_rate"]), 0, 1, "expect.max_error_rate"),
            "p95_ms": number(given_expect.get("p95_ms", self.slo["p95_ms"]), 1, 600000, "expect.p95_ms"),
        }
        try:
            expect["recover_within"] = seconds(given_expect.get("recover_within", self.slo["recover_within"]))
        except ValueError as x:
            errs.append(f"expect.recover_within: {x}")
        if errs:
            raise ConfigError([f"experiment {name or '?'}: {x}" for x in errs])
        return {
            "name": name,
            "hypothesis": str(e.get("hypothesis") or "")[:500],
            "fault": faults[0],
            "also": faults[1:],
            "phases": phases,
            "rate": int(rate),
            "expect": expect,
        }
