import json

import pytest

from faultpilot import demo
from faultpilot.planner import LLMPlanner, RulePlanner, unattended


def result(cfg, ms, verdict):
    e = cfg.check_experiment({"name": f"l{ms}", "fault": {"target": "db", "type": "latency", "latency_ms": ms}})
    return {"experiment": e, "verdict": verdict, "headline": "", "reasons": []}


def test_rules_search_for_the_breaking_point(make, raw):
    cfg = make(raw)
    p = RulePlanner(cfg)
    history = []
    ms = p.propose(history, 1)["experiments"][0]["fault"]["latency_ms"]
    for _ in range(12):
        history.append(result(cfg, ms, "HELD" if ms <= 900 else "BROKE"))
        nxt = p._refine("db", history)
        if not nxt:
            break
        ms = nxt["fault"]["latency_ms"]
    held = max(h["experiment"]["fault"]["latency_ms"] for h in history if h["verdict"] == "HELD")
    broke = min(h["experiment"]["fault"]["latency_ms"] for h in history if h["verdict"] == "BROKE")
    assert held <= 900 < broke and broke / held <= 1.5 and len(history) < 8


def test_rules_stop_when_everything_is_tried(make, raw):
    raw["targets"]["db"]["allow"] = ["down"]
    cfg = make(raw)
    p = RulePlanner(cfg)
    e = p.propose([])["experiments"]
    assert [x["fault"]["type"] for x in e] == ["down"]
    assert p.propose([{"experiment": e[0], "verdict": "BROKE"}])["experiments"] == []


def test_failed_runs_are_tried_again(make, raw):
    raw["targets"]["db"]["allow"] = ["down"]
    cfg = make(raw)
    p = RulePlanner(cfg)
    e = p.propose([])["experiments"][0]
    for verdict in ("ERROR", "INCONCLUSIVE", "ABORTED"):
        assert p.propose([{"experiment": e, "verdict": verdict}])["experiments"] == [e]
    assert p.propose([{"experiment": e, "verdict": "ABORTED", "recovery_s": 2}])["experiments"] == []


@pytest.fixture
def llm(make, raw):
    """An LLM planner talking to a local HTTP server that replays canned answers."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    answers, seen = [], []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            text = answers.pop(0)
            body = ({"content": [{"type": "thinking", "thinking": "x"}, {"type": "text", "text": text}]}
                    if self.path == "/v1/messages" else {"choices": [{"message": {"content": text}}]})
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass
    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    raw["load"]["requests"][0]["headers"] = {"Authorization": "Bearer s3cret"}
    cfg = make(raw)

    def build(provider="anthropic"):
        return LLMPlanner(cfg, provider, "m", f"http://127.0.0.1:{s.server_address[1]}", "k")
    yield build, answers, seen
    s.shutdown()


GOOD = {"name": "ok", "fault": {"target": "db", "type": "down"}}


@pytest.mark.parametrize("provider", ["anthropic", "openai-compatible"])
def test_llm_plan_is_validated(llm, provider):
    build, answers, seen = llm
    evil = {"name": "evil", "fault": {"target": "db", "type": "exec", "cmd": "rm -rf /"}}
    answers.append("Here you go:\n```json\n" + json.dumps({"note": "n", "experiments": [GOOD, evil]}) + "\n```")
    plan = build(provider).propose([])
    assert [e["name"] for e in plan["experiments"]] == ["ok"] and plan["rejected"]
    assert "s3cret" not in json.dumps(seen) and "127.0.0.1" not in json.dumps(seen)


def test_llm_gets_one_chance_to_repair(llm):
    build, answers, seen = llm
    answers += ["sorry, no JSON", json.dumps({"experiments": [GOOD]})]
    assert build().propose([])["experiments"][0]["name"] == "ok"
    assert "Rejected by the validator" in seen[1]["messages"][-1]["content"]


def test_unattended_runs_skip_infrastructure(make, raw):
    raw["targets"]["vm"] = {"kind": "gcp", "resource": "vm", "project": "p", "zone": "z", "name": "n"}
    raw["experiments"] = [GOOD, {"name": "vm", "fault": {"target": "vm", "type": "stop"}}]
    cfg = make(raw)
    assert [e["name"] for e in unattended(cfg, cfg.experiments)] == ["ok"]
    raw["protected"], raw["guardrails"] = True, {"allow_production": True}
    assert unattended(make(raw), cfg.experiments) == []


def test_demo_config_is_valid(monkeypatch):
    from faultpilot.config import Config
    monkeypatch.delenv("FAULTPILOT_ENV", raising=False)
    assert len(Config.load_file(demo.CONFIG).targets) == 2
