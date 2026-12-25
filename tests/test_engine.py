import shutil
import threading
import time

import pytest
import yaml

from faultpilot import demo, report
from faultpilot.config import Config
from faultpilot.engine import Engine, breaches, recovery_time, stats

SLO = {"max_error_rate": 0.01, "p95_ms": 500}


def traffic(a, b, ms=10, failed=False):
    return [(t / 10, ms, failed, "x", t / 10 + ms / 1000) for t in range(a * 10, b * 10)]


def test_recovery_time():
    assert recovery_time(traffic(0, 15), 0, 15, SLO) == 0
    assert recovery_time(traffic(0, 4, failed=True) + traffic(4, 15), 0, 15, SLO) == 4
    assert recovery_time(traffic(0, 15, ms=900), 0, 15, SLO) is None
    # Healthy for a moment, then bad again: not recovered at 0.
    assert recovery_time(traffic(0, 5) + traffic(5, 8, failed=True) + traffic(8, 15), 0, 15, SLO) == 8
    assert recovery_time([], 0, 15, SLO) is None


def test_no_traffic_is_a_breach():
    assert breaches(stats([]), SLO) == ["no request completed"]


def test_report_escapes_script_tags():
    r = {"system": "</script><script>alert(1)", "environment": "e", "started": "2026-01-01"}
    assert "</script><script>alert" not in report.render([r])


needs_k6 = pytest.mark.skipif(not shutil.which("k6"), reason="k6 not installed")


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    servers = demo.start()
    raw = yaml.safe_load(demo.CONFIG.read_text())
    raw["phases"] = {"baseline": "3s", "fault": "6s", "recovery": "5s"}
    raw["load"]["timeout"] = "2s"
    raw["guardrails"] = {"abort_window": "3s"}
    d = tmp_path_factory.mktemp("e")
    raw["targets"]["ops"] = {"kind": "command", "faults": {"flag": {
        "inject": ["touch", str(d / "flag")], "revert": ["rm", str(d / "flag")]}}}
    with Engine(Config(raw, d)) as e:
        yield e
    for s in servers:
        s.shutdown()
        s.server_close()


@needs_k6
def test_combined_faults(engine):
    r = engine.run(engine.cfg.check_experiment({
        "name": "both", "fault": {"target": "recommendations", "type": "down"},
        "also": [{"target": "payments", "type": "error"}]}))
    assert r["verdict"] == "BROKE" and "together with" in r["headline"] and "payments" in r["advice"]
    assert all(p.fault is None for p in engine.hub.proxies.values())


@needs_k6
def test_logs_show_what_changed(engine):
    log = engine.cfg.root / "app.log"
    engine.cfg.evidence = {"shop": {"file": "app.log"}, "gone": {"docker": "no-such-container"}}

    def write(live):
        with log.open("a") as f:
            f.write(f"served {time.time()}\n" * 3)
            if live["phase"] == "fault":
                f.write(f"payment timed out after {time.time()} ms token=abc123\n" * 2)
    engine.on_update = write
    try:
        e = run(engine, "payments", "latency", latency_ms=100)["evidence"]
    finally:
        engine.on_update, engine.cfg.evidence = (lambda live: None), {}
    assert len(e["shop"]["changes"]) == 1 and "payment timed out" in e["shop"]["changes"][0]["text"]
    assert "abc123" not in str(e) and e["gone"]["error"]


def run(engine, target, kind, **params):
    return engine.run(engine.cfg.check_experiment(
        {"name": f"{target}-{kind}", "fault": {"target": target, "type": kind, **params}}))


@needs_k6
def test_resilient_dependency_holds(engine):
    r = run(engine, "recommendations", "down")
    assert r["verdict"] == "HELD", r["reasons"]
    assert (engine.workdir / "runs" / f"{r['id']}.html").exists()


@needs_k6
def test_fragile_dependency_breaks_only_its_endpoint(engine):
    r = run(engine, "payments", "error")
    assert r["verdict"] == "BROKE" and r["recovery_s"] == 0
    assert {n: v["affected"] for n, v in r["endpoints"].items()} == {"checkout": True, "products": False}


@needs_k6
def test_hang_cascades_and_trips_the_guardrail(engine):
    r = run(engine, "payments", "blackhole")
    assert r["verdict"] == "ABORTED" and "Guardrail" in r["headline"]
    assert r["endpoints"]["products"]["affected"]


@needs_k6
def test_stop_undoes_the_fault(engine):
    threading.Timer(6, engine.stop).start()
    t = time.time()
    r = run(engine, "payments", "latency", latency_ms=100)
    assert r["verdict"] == "ABORTED" and "Stopped by the user" in r["headline"] and time.time() - t < 12
    assert not engine.injector.active and engine.hub.proxies["payments"].fault is None


@needs_k6
def test_unhealthy_system_is_left_alone(engine):
    old = engine.cfg.slo
    engine.cfg.slo = {**old, "p95_ms": 1}
    try:
        r = run(engine, "payments", "down")
    finally:
        engine.cfg.slo = old
    assert r["verdict"] == "INCONCLUSIVE" and "inject" not in r["marks"]


@needs_k6
def test_infrastructure_fault_is_undone_during_the_run(engine):
    seen = []
    engine.on_update = lambda live: seen.append((live["phase"], (engine.cfg.root / "flag").exists()))
    try:
        r = run(engine, "ops", "flag")
    finally:
        engine.on_update = lambda live: None
    assert r["verdict"] == "HELD", r["reasons"]
    # The first look may come while the fault is still being applied.
    assert {flag for phase, flag in seen if phase == "fault"} >= {True}
    assert [flag for phase, flag in seen if phase == "fault"][1:].count(False) == 0
    assert {flag for phase, flag in seen if phase != "fault"} == {False}
    assert not engine.injector.journal.exists()


@needs_k6
@pytest.mark.parametrize("how", ["stop", "guardrail"])
def test_slow_injection_can_be_interrupted(engine, how):
    """A cloud CLI may block for minutes; stop and the guard must still work."""
    flag = engine.cfg.root / "slow"
    engine.cfg.targets["cloud"] = {"kind": "command", "faults": {"slow": {
        "inject": ["sh", "-c", f"touch {flag}; sleep 60"], "revert": ["rm", str(flag)]}}}
    if how == "stop":
        engine.on_update = lambda live: live["phase"] == "fault" and flag.exists() and engine.stop()
    else:
        engine.on_update = lambda live: live["phase"] == "fault" and engine.hub.set("payments", {"type": "blackhole"})
        threading.Timer(12, lambda: engine.hub.set("payments", None)).start()
    t = time.time()
    try:
        r = run(engine, "cloud", "slow")
    finally:
        engine.on_update = lambda live: None
        engine.hub.set("payments", None)
        del engine.cfg.targets["cloud"]
    assert r["verdict"] == "ABORTED" and time.time() - t < 30, r["reasons"]
    assert ("Guardrail" in r["headline"]) == (how == "guardrail")
    assert not flag.exists() and not engine.injector.journal.exists()


@needs_k6
def test_severe_slowness_trips_the_guardrail(engine):
    engine.cfg.guardrails["abort_p95_ms"] = 700
    try:
        r = run(engine, "payments", "latency", latency_ms=800)
    finally:
        engine.cfg.guardrails["abort_p95_ms"] = None
    assert r["verdict"] == "ABORTED" and "p95 latency" in r["headline"] and "recovery_s" in r


@needs_k6
def test_results_survive_a_restart(engine):
    if not engine.history:
        run(engine, "recommendations", "down")
    (engine.workdir / "runs" / "99999999-broken.json").write_text("{")
    again = Engine(engine.cfg)
    assert [h["id"] for h in again.history] == [h["id"] for h in engine.history]
    assert Engine(engine.cfg, remember=False).history == []


@needs_k6
def test_bring_your_own_k6_script(engine):
    (engine.cfg.root / "mine.js").write_text("""
import http from 'k6/http';
export const options = { scenarios: { s: { executor: 'constant-arrival-rate', rate: Number(__ENV.FP_RATE),
  timeUnit: '1s', duration: __ENV.FP_DURATION, preAllocatedVUs: Number(__ENV.FP_VUS) } } };
export default () => { http.get(`${__ENV.FP_BASE_URL}/products`); };""")
    engine.cfg.load["script"] = "mine.js"
    try:
        assert run(engine, "recommendations", "latency")["verdict"] == "HELD"
    finally:
        del engine.cfg.load["script"]
