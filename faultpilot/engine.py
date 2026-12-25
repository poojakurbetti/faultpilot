"""Runs one experiment and decides the verdict. No AI in this file.

baseline (healthy?) -> inject -> watch the abort guard -> undo -> recovery
"""

from __future__ import annotations

import json
import math
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import evidence, report
from .config import Config, seconds
from .faults import Injector
from .k6 import K6Run, find_k6
from .proxy import ProxyHub

HELD, BROKE, INCONCLUSIVE, ABORTED, ERROR = "HELD", "BROKE", "INCONCLUSIVE", "ABORTED", "ERROR"

ADVICE = {
    "latency": "Set a timeout on calls to {target} below your own latency budget, and cap how many workers may wait on it at once.",
    "error": "Retry idempotent calls to {target} with backoff and a retry budget, then fall back to cached or partial data.",
    "blackhole": "Hung calls to {target} need a client-side timeout and a circuit breaker so workers are not held forever.",
    "down": "Fail fast when {target} is unreachable, and serve a degraded response where the feature is not essential.",
    "throttle": "Stream or trim large responses from {target}, and set a total deadline rather than only a connect timeout.",
}
INFRA_ADVICE = {
    "cpu-limit": "Give {target} CPU headroom, scale out on CPU use, and shed load before requests queue up.",
    "memory-limit": "Bound the caches and queues in {target}, and set a memory limit with room for peak traffic.",
    "packet-loss": "Reuse connections to {target}, and retry idempotent calls with short timeouts.",
    "dns-down": "Cache DNS answers in {target} and keep connections open, so a resolver outage does not stop it.",
}
CAPACITY_ADVICE = ("Run more than one replica of {target} across failure domains, check that health checks remove it "
                   "quickly, and give callers a timeout and fallback.")


class Stopped(Exception):
    """The user asked to stop."""


class GuardrailTripped(Exception):
    """Too many failures: undo now, then see whether the system recovers."""


def load_history(cfg, workdir, limit=200):
    """Earlier runs against this system and environment, oldest first."""
    out = []
    for path in sorted((Path(workdir) / "runs").glob("*.json"))[-limit:]:
        try:
            r = json.loads(path.read_text())
            if (r["system"], r["environment"]) == (cfg.name, cfg.env) and r["experiment"]["fault"]:
                out.append(r)
        except (OSError, ValueError, KeyError, TypeError):
            continue  # a damaged file only costs us one memory
    return out


def percentile(sorted_values, q):
    if not sorted_values:
        return None
    return sorted_values[max(0, math.ceil(q * len(sorted_values)) - 1)]


def stats(samples, span=None):
    ms = sorted(s[1] for s in samples)
    n = len(ms)
    failed = sum(1 for s in samples if s[2])

    def rnd(v):
        return None if v is None else round(v, 1)
    out = {"requests": n, "failed": failed, "error_rate": round(failed / n, 4) if n else None,
           "p50_ms": rnd(percentile(ms, .5)), "p95_ms": rnd(percentile(ms, .95)), "p99_ms": rnd(percentile(ms, .99))}
    if span:
        out["rps"] = round(n / span, 1)
    return out


def breaches(st, limit):
    """Which limits a set of stats violates, in words."""
    if not st["requests"]:
        return ["no request completed"]
    out = []
    if st["error_rate"] > limit["max_error_rate"]:
        out.append(f"error rate {st['error_rate']:.1%} (limit {limit['max_error_rate']:.1%})")
    if st["p95_ms"] > limit["p95_ms"]:
        out.append(f"p95 latency {st['p95_ms']:.0f} ms (limit {limit['p95_ms']:.0f} ms)")
    return out


def recovery_time(samples, start, end, slo, window=3):
    """Seconds after `start` until traffic is back within the SLO and stays there."""
    for t in range(0, max(1, int(end - start) - window + 1)):
        a = start + t
        near = [s for s in samples if a <= s[0] < a + window]
        rest = [s for s in samples if a <= s[0] < end]
        if near and not breaches(stats(near), slo) and not breaches(stats(rest), slo):
            return t
    return None


class Engine:
    def __init__(self, cfg: Config, workdir=None, k6=None, on_update=None, remember=True):
        self.cfg = cfg
        self.workdir = Path(workdir or cfg.root / ".faultpilot")
        self.k6 = find_k6(k6)
        self.on_update = on_update or (lambda live: None)
        self.hub = ProxyHub({n: t for n, t in cfg.targets.items() if t["kind"] == "proxy"})
        self.injector = Injector(cfg.targets, self.hub, self.workdir)
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.history: list[dict] = load_history(cfg, self.workdir) if remember else []

    def __enter__(self):
        self.hub.start()
        return self

    def __exit__(self, *exc):
        try:
            self.injector.undo()
        finally:
            self.hub.stop()

    def stop(self):
        self.stop_event.set()

    def run(self, exp: dict) -> dict:
        if not self.lock.acquire(blocking=False):
            raise RuntimeError("another experiment is already running")
        try:
            self.stop_event.clear()
            return self._run(exp)
        finally:
            self.lock.release()

    # -- one experiment ---------------------------------------------------

    def _run(self, exp):
        cfg, ph = self.cfg, exp["phases"]
        faults = [exp["fault"], *exp.get("also", [])]
        started = datetime.now(timezone.utc)
        r = {"id": f"{started:%Y%m%d-%H%M%S}-{exp['name']}", "system": cfg.name, "environment": cfg.env,
             "started": started.isoformat(timespec="seconds"), "experiment": exp, "slo": cfg.slo,
             "verdict": ERROR, "headline": "", "reasons": [], "phases": {}, "series": [], "marks": {}, "notes": []}
        run, t0, t1, t2 = None, None, None, None
        try:
            plans = [self.injector.prepare(f) for f in faults]
            timeout = seconds(cfg.load["timeout"])
            # Generous length: cloud faults take minutes to apply. We stop k6 ourselves.
            run = K6Run(self.k6, cfg, exp["rate"], sum(ph.values()) + 1800)
            t0 = self._first_sample(run)
            watcher = evidence.Watcher(cfg.evidence, cfg.root)

            def watch(until, phase, guard_from=None):
                self._watch(run, until, phase, r, t0, guard_from)

            watch(t0 + ph["baseline"], "baseline")
            end = time.time()
            base = [s for s in run.snapshot() if s[0] < end]
            r["phases"]["baseline"] = b = stats(base, ph["baseline"])
            bad = breaches(b, cfg.slo) + self._checks(run, t0, end, cfg.slo)
            if not cfg.load.get("script") and b["requests"] < 0.7 * exp["rate"] * ph["baseline"]:
                bad.append(f"only {b['requests']} of about {exp['rate'] * ph['baseline']:.0f} requests completed")
            if bad:
                r["verdict"] = INCONCLUSIVE
                r["reasons"] = bad
                r["headline"] = "The system was already outside its SLO, so no fault was injected."
                return r
            t1 = time.time()
            watcher.mark()
            r["marks"]["inject"] = round(t1 - t0, 1)
            tripped = None
            try:
                self._inject(faults, plans, lambda busy: watch(busy, "fault", guard_from=t1))
                applied = time.time()
                if applied - t1 > 2:
                    r["notes"].append(f"The fault took {applied - t1:.0f}s to apply.")
                watch(applied + ph["fault"], "fault", guard_from=t1)
            except GuardrailTripped as e:
                tripped = str(e)
            undoing = time.time()
            self.injector.undo()
            t2 = time.time()
            if t2 - undoing > 2:
                r["notes"].append(f"Undoing the fault took {t2 - undoing:.0f}s; recovery is timed from when that finished.")
            r["marks"]["revert"] = round(t2 - t0, 1)
            watcher.mark()
            t3 = t2 + ph["recovery"]
            watch(t3, "recovery")
            self._drain(run, t2, t3, exp["rate"] * ph["recovery"], timeout)
            self._judge(r, run, exp, t1, t2, t3)
            if tripped:
                r["verdict"], r["headline"] = ABORTED, tripped
            r["evidence"] = watcher.compare(t0, t1, t2)
        except Stopped as e:
            r["verdict"], r["headline"] = ABORTED, str(e)
            r["reasons"] = [str(e)]
        except Exception as e:  # recorded in the result, whatever went wrong
            r["verdict"], r["headline"], r["reasons"] = ERROR, str(e), [str(e)]
        finally:
            was_active = bool(self.injector.active)
            try:
                self.injector.undo()
            except Exception as e:
                r["verdict"], r["headline"] = ERROR, str(e)
                r["reasons"].append(str(e))
            if was_active and t2 is None:
                t2 = time.time()
                r["marks"].setdefault("revert", round(t2 - t0, 1))
            if run:
                run.stop()
                if t0:
                    self._finish(r, run, t0, t1, t2)
                run.cleanup()
            self.history.append(r)
            self._save(r)
            self.on_update({"phase": "done", "result": r})
        return r

    def _inject(self, faults, plans, watch):
        """Apply the faults while still watching users, since cloud commands can take minutes."""
        cancel, failed = threading.Event(), []

        def go():
            try:
                for fault, plan in zip(faults, plans):
                    if not cancel.is_set():
                        self.injector.inject(fault, plan, cancel)
            except Exception as e:  # re-raised below, on the engine's thread
                failed.append(e)
        worker = threading.Thread(target=go, daemon=True)
        worker.start()
        try:
            watch(worker.is_alive)
        finally:
            cancel.set()
            worker.join()
        if failed:
            raise failed[0]

    def _first_sample(self, run):
        deadline = time.time() + 30
        while time.time() < deadline:
            if got := run.snapshot():
                return min(s[0] for s in got)
            if self.stop_event.is_set():
                raise Stopped("Stopped by the user before any fault was injected.")
            if run.exited():
                raise RuntimeError(f"k6 exited early: {run.error_text()}")
            time.sleep(0.1)
        raise RuntimeError("k6 produced no requests within 30s; is load.base_url reachable?")

    def _watch(self, run, until, phase, r, t0, guard_from):
        """Watch until a time, or for as long as until() is true."""
        g = self.cfg.guardrails
        window = seconds(g["abort_window"])
        slow = g["abort_p95_ms"] or 5 * self.cfg.slo["p95_ms"]
        if not self.cfg.protected:
            slow = max(slow, r["experiment"]["expect"]["p95_ms"])
        going = until if callable(until) else lambda: time.time() < until
        last = 0
        while going():
            now = time.time()
            if self.stop_event.is_set():
                raise Stopped("Stopped by the user; the fault was undone.")
            if run.exited():
                raise RuntimeError(f"k6 exited early: {run.error_text()}")
            if guard_from and now - guard_from >= window:
                recent = [s for s in run.snapshot() if s[4] > now - window and s[0] >= guard_from]
                if len(recent) >= 10:
                    rate = sum(s[2] for s in recent) / len(recent)
                    if rate >= g["abort_error_rate"]:
                        raise GuardrailTripped(f"Guardrail tripped: {rate:.0%} of requests failed over {window:g}s, "
                                               "so the fault was undone early.")
                    p95 = stats(recent)["p95_ms"]
                    if p95 > slow:
                        raise GuardrailTripped(f"Guardrail tripped: p95 latency reached {p95:.0f} ms over {window:g}s "
                                               f"(abort limit {slow:g} ms), so the fault was undone early.")
            if now - last >= 1:
                last = now
                self.on_update({"phase": phase, "elapsed": round(now - t0, 1), "marks": r["marks"],
                                "experiment": r["experiment"], "slo": self.cfg.slo,
                                "series": self._series(run, t0, now)})
            time.sleep(0.1)

    def _drain(self, run, start, end, expected, timeout):
        """Hung requests report only when they time out. Wait, or a system that
        never recovered would look healthy in its final seconds."""
        deadline = time.time() + timeout + 1
        while time.time() < deadline and not self.stop_event.is_set() and not run.exited():
            if (not self.cfg.load.get("script")
                    and sum(1 for s in run.snapshot() if start <= s[0] < end) >= 0.98 * expected):
                return
            time.sleep(0.2)

    @staticmethod
    def _checks(run, a, b, limit):
        with run.lock:
            got = [ok for t, ok in run.checks if a <= t < b]
        bad = got.count(False)
        if got and bad / len(got) > limit["max_error_rate"]:
            return [f"{bad / len(got):.1%} of content checks failed (limit {limit['max_error_rate']:.1%})"]
        return []

    def _judge(self, r, run, exp, t1, t2, t3):
        samples = run.snapshot()
        expect, faults = exp["expect"], [exp["fault"], *exp.get("also", [])]
        during = [s for s in samples if t1 <= s[0] < t2]
        reasons = [f"During the fault: {x}" for x in
                   breaches(stats(during), expect) + self._checks(run, t1, t2, expect)]
        rec = recovery_time(samples, t2, t3, self.cfg.slo)
        r["recovery_s"] = rec
        if rec is None:
            reasons.append(f"Did not return to its SLO within {t3 - t2:.0f}s of the fault being undone")
        elif rec > expect["recover_within"]:
            reasons.append(f"Took {rec}s to recover (limit {expect['recover_within']:g}s)")
        r["reasons"] = reasons
        r["verdict"] = BROKE if reasons else HELD
        if reasons:
            tips = [(ADVICE if self.cfg.targets[f["target"]]["kind"] == "proxy" else INFRA_ADVICE)
                    .get(f["type"], CAPACITY_ADVICE).format(target=f["target"]) for f in faults]
            r["advice"] = " ".join(dict.fromkeys(tips))
            r["headline"] = f"{describe_all(exp)} pushed the system outside its limits."
        else:
            r["headline"] = f"{describe_all(exp)}: users stayed within limits."

    def _finish(self, r, run, t0, t1, t2):
        samples = run.snapshot()
        end = max((s[0] for s in samples), default=t0)
        if t1:
            stop = t2 or end
            r["phases"]["fault"] = stats([s for s in samples if t1 <= s[0] < stop], stop - t1)
            if t2 and end > t2:
                r["phases"]["recovery"] = stats([s for s in samples if s[0] >= t2], end - t2)
            names = sorted({s[3] for s in samples})
            r["endpoints"] = {}
            for n in names:
                before = stats([s for s in samples if s[3] == n and s[0] < t1])
                during = stats([s for s in samples if s[3] == n and t1 <= s[0] < stop])
                r["endpoints"][n] = {"baseline": before, "fault": during,
                                     "affected": bool(breaches(during, r["experiment"]["expect"]))}
        r["series"] = self._series(run, t0, end + 1)
        if run.dropped:
            r["notes"].append(f"k6 could not start {len(run.dropped)} requests because every virtual user was waiting; "
                              "real impact is worse than the error rate shows.")

    @staticmethod
    def _series(run, t0, until):
        buckets: dict[int, list] = {}
        for s in run.snapshot():
            if s[0] < until:
                buckets.setdefault(max(0, int(s[0] - t0)), []).append(s)
        out = []
        for t in sorted(buckets):
            st = stats(buckets[t])
            out.append({"t": t, "requests": st["requests"], "error_rate": st["error_rate"], "p95_ms": st["p95_ms"]})
        return out

    def _save(self, r):
        d = self.workdir / "runs"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{r['id']}.json").write_text(json.dumps(r, indent=2))
        (d / f"{r['id']}.html").write_text(report.render([r]))


def describe_all(exp):
    first, *rest = [describe(f) for f in [exp["fault"], *exp.get("also", [])]]
    return " together with ".join([first, *(x[0].lower() + x[1:] if not x.startswith("HTTP") else x for x in rest)])


def describe(fault):
    try:
        return _describe(fault)
    except KeyError:  # a command target may reuse a built-in name without its parameters
        return f"Fault '{fault['type']}' on {fault['target']}"


def _describe(fault):
    f, t = fault, fault["target"]
    share = f" on {f['percent']:g}% of calls" if f.get("percent", 100) != 100 else ""
    return {
        "latency": lambda: f"{f['latency_ms']:g} ms of added latency to {t}{share}",
        "error": lambda: f"HTTP {f['status']:g} errors from {t}{share}",
        "down": lambda: f"Refused connections to {t}",
        "blackhole": lambda: f"Unanswered connections to {t}",
        "throttle": lambda: f"Bandwidth to {t} cut to {f['kbps']:g} kbit/s",
        "cpu-limit": lambda: f"{t} limited to {f['percent']:g}% of one CPU",
        "memory-limit": lambda: f"{t} limited to {f['mb']:g} MB of memory",
        "disconnect": lambda: f"{t} cut off from its network",
        "packet-loss": lambda: f"{f['percent']:g}% packet loss on {t}",
        "dns-down": lambda: f"DNS lookups failing in {t}",
        "stop": lambda: f"Stopping {t}",
        "kill": lambda: f"Killing {t}",
        "pause": lambda: f"Freezing {t}",
        "pod-kill": lambda: f"Killing {f['count']:g} pod(s) of {t}",
        "scale": lambda: f"Scaling {t} to {f.get('replicas', f.get('size')):g}",
    }.get(f["type"], lambda: f"Fault '{f['type']}' on {t}")()
