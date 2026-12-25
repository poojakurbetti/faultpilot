"""Look inside the system: which log lines and metrics changed during the fault?

The comparison is plain counting, before the fault against during it. It narrows
down the cause; it does not prove one.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

KINDS = {"file": [], "docker": [], "kubernetes": [], "cloudwatch": ["region"], "prometheus": ["query"]}
CONTROL = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]")
# Hide too much rather than too little: these lines are saved, shown and possibly sent to an AI.
SECRETS = [
    (re.compile(r"(?i)((?:authorization|cookie)[\\\"']*\s*[:=]\s*).*"), r"\1[hidden]"),
    (re.compile(r"""(?ix)([\w-]*(?:token|secret|passw(?:or)?d|pwd|api[-_]?key|access[-_]?key|private[-_]?key|credential|session)[\w-]*
                    [\\"']*\s*(?:[:=]|=>|\sis\s)\s*)(\\?"(?:[^"\\]|\\[^"])*\\?"|'[^']*'|[^\s,;&}\])]+)"""), r"\1[hidden]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{6,}"), r"\1 [hidden]"),
    (re.compile(r"(\w+://[^\s:/@]*):[^\s@]+@"), r"\1:[hidden]@"),
    (re.compile(r"\beyJ[\w-]+\.[\w-]+(?:\.[\w-]*)?"), "[hidden]"),
    (re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghs|github_pat|xox[a-z]|glpat|AKIA|ASIA)[-_]?[A-Za-z0-9_-]{12,}"), "[hidden]"),
]
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
MAX_BYTES = 5_000_000


def errors(source):
    if not isinstance(source, dict):
        return ["must be a map"]
    kinds = [k for k in KINDS if source.get(k)]
    if len(kinds) != 1:
        return [f"needs exactly one of: {', '.join(KINDS)}"]
    errs = [f"{k} is required" for k in KINDS[kinds[0]] if not source.get(k)]
    if kinds[0] == "kubernetes":
        k = source["kubernetes"]
        if not isinstance(k, dict) or not all(k.get(x) for x in ("context", "namespace", "selector")):
            errs.append("kubernetes needs context, namespace and selector")
    elif not all(isinstance(v, str) for v in source.values()):
        errs.append("values must be text")
    if any(isinstance(v, str) and v.startswith("-") for v in source.values()):
        errs.append("values must not start with '-'")
    return errs


class Watcher:
    def __init__(self, sources, root):
        self.sources, self.root = sources, Path(root)
        self.marks = {n: [] for n, s in sources.items() if s.get("file")}
        self.mark()

    def mark(self):
        """Remember how long each log file is, so phases can be read back later."""
        for n, sizes in self.marks.items():
            try:
                sizes.append((self.root / self.sources[n]["file"]).stat().st_size)
            except OSError:
                sizes.append(0)

    def compare(self, t0, t1, t2):
        out = {}
        for name, s in self.sources.items():
            try:
                if s.get("prometheus"):
                    out[name] = {"changes": metric_changes(s, t0, t1, t2)}
                else:
                    before, during = self._lines(name, s, t0, t1, t2)
                    out[name] = {"changes": log_changes(before, during, t1 - t0, t2 - t1)}
            except Exception as e:  # missing evidence must never change a verdict
                out[name] = {"changes": [], "error": clean(str(e))[:200]}
        return out

    def _lines(self, name, s, t0, t1, t2):
        from .faults import query, run_cmd
        if s.get("file"):
            a, b, c = self.marks[name]
            with open(self.root / s["file"], "rb") as f:
                def part(x, y):
                    f.seek(x)
                    return f.read(min(max(0, y - x), MAX_BYTES)).decode(errors="replace").splitlines()
                return part(a, b), part(b, c)
        if s.get("docker"):
            def part(x, y):
                # Docker sends the app's stderr to ours, so ask a shell to join them.
                return run_cmd(["sh", "-c", 'exec docker logs --since "$1" --until "$2" "$3" 2>&1', "sh",
                                f"{x:.3f}", f"{y:.3f}", s["docker"]], 60).splitlines()
            return part(t0, t1), part(t1, t2)
        if s.get("kubernetes"):
            k = s["kubernetes"]
            text = run_cmd(["kubectl", "--context", k["context"], "--namespace", k["namespace"], "logs", "-l", k["selector"],
                            "--tail=-1", "--timestamps", f"--since-time={_iso(t0)}"], 60)
            before, during = [], []
            for line in text.splitlines():
                stamp, _, rest = line.partition(" ")
                if _iso(t0) <= stamp < _iso(t1):
                    before.append(rest)
                elif _iso(t1) <= stamp < _iso(t2):
                    during.append(rest)
            return before, during

        def part(x, y):
            got = query(["aws", "--region", s["region"], "--output", "json", "logs", "filter-log-events", "--log-group-name",
                         s["cloudwatch"], "--start-time", str(int(x * 1000)), "--end-time", str(int(y * 1000)),
                         "--max-items", "5000"])
            return [e["message"] for e in got.get("events", [])]
        return part(t0, t1), part(t1, t2)


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean(line):
    line = CONTROL.sub("", line)
    for rule, to in SECRETS:
        line = rule.sub(to, line)
    return EMAIL.sub("[email]", line).strip()[:300]


def pattern(line):
    """The line without the parts that differ every time, so repeats can be counted."""
    line = re.sub(r"\b[0-9a-fA-F-]{16,}\b", "#", line)
    return re.sub(r"\d+(?:[.:]\d+)*", "#", line).strip()


def log_changes(before, during, span_before, span_during, limit=8):
    old, new = Counter(map(pattern, before)), Counter(map(pattern, during))
    example = {}
    for line in during:
        example.setdefault(pattern(line), line)
    found = []
    for p, n in new.items():
        usual = old[p] * span_during / max(span_before, 1)
        if p and n >= 3 and n > 3 * usual:
            found.append((n - usual, n, old[p], example[p]))
    found.sort(key=lambda x: (-x[0], x[3]))
    return [{"text": f"{n} times during the fault, {was or 'never'} before: {clean(line)}", "during": n, "before": was}
            for _, n, was, line in found[:limit]]


def metric_changes(s, t0, t1, t2):
    def average(a, b):
        q = urllib.parse.urlencode({"query": s["query"], "start": a, "end": b, "step": max(1, int((b - a) / 30))})
        with urllib.request.urlopen(f"{s['prometheus'].rstrip('/')}/api/v1/query_range?{q}", timeout=10) as r:
            series = json.load(r)["data"]["result"]
        out = {}
        for x in series:
            values = [float(v) for _, v in x["values"] if v not in ("NaN", "+Inf", "-Inf")]
            if values:
                out[", ".join(f"{k}={v}" for k, v in sorted(x["metric"].items())) or s["query"]] = sum(values) / len(values)
        return out
    before, during = average(t0, t1), average(t1, t2)
    out = []
    for k in sorted(set(before) & set(during)):
        a, b = before[k], during[k]
        if abs(b - a) > 0.25 * max(abs(a), 1e-9):
            out.append({"text": f"{clean(k)} went from {a:.4g} to {b:.4g}", "before": a, "during": b})
    return out[:8]
