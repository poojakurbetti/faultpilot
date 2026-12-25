import json
import threading
import types
import urllib.error
import urllib.request

import pytest

from faultpilot.server import Console, make_server


@pytest.fixture
def console(make, raw):
    raw["experiments"] = [{"name": "a", "fault": {"target": "db", "type": "down"}}]
    ran = []
    eng = types.SimpleNamespace(cfg=make(raw), history=[], stop_event=threading.Event(), stop=lambda: None,
                                run=lambda e: ran.append(e) or {"notes": []})
    c = Console(eng, use_ai=False)
    s = make_server(c, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()

    def call(path, body=None, **headers):
        req = urllib.request.Request(f"http://127.0.0.1:{s.server_address[1]}{path}",
                                     None if body is None else json.dumps(body).encode(), headers)
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()
    yield c, call, ran
    s.shutdown()


def test_requests_need_the_token_and_a_local_host(console):
    c, call, ran = console
    assert call("/")[0] == 200 and c.token in call("/")[1]
    assert call("/", Host="evil.example")[0] == 403
    assert call("/api/run", {"name": "a"})[0] == 403
    assert not ran
    ok = {"X-Faultpilot": c.token}
    assert call("/api/run", {"name": "zzz"}, **ok)[0] == 400
    assert call("/api/run", {"name": "a"}, **ok)[0] == 200
    with c.job:
        assert ran[0]["name"] == "a" and "source" not in ran[0]


def test_suggestions_appear_in_state(console):
    c, call, _ = console
    call("/api/plan", {}, **{"X-Faultpilot": c.token})
    with c.job:
        names = [e["name"] for e in json.loads(call("/api/state")[1])["experiments"]]
    assert "db-latency" in names
