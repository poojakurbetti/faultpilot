import http.client
import socket
import time

import pytest

from faultpilot import demo
from faultpilot.proxy import ProxyHub


@pytest.fixture(scope="module")
def upstream():
    s = demo._serve(0, {"/": lambda: (200, {"ok": True})})
    yield s.server_address[1]
    s.shutdown()


@pytest.fixture(params=["http", "tcp"])
def hub(request, upstream):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    h = ProxyHub({"t": {"listen": f"127.0.0.1:{port}", "upstream": f"127.0.0.1:{upstream}", "protocol": request.param}}).start()
    h.port, h.protocol = port, request.param
    yield h
    h.stop()


def get(conn):
    t = time.time()
    conn.request("GET", "/")
    r = conn.getresponse()
    r.read()
    return r.status, time.time() - t


def test_faults_apply_to_open_keepalive_connections_and_clear(hub):
    c = http.client.HTTPConnection("127.0.0.1", hub.port, timeout=3)
    assert get(c)[0] == 200
    sock = c.sock
    hub.set("t", {"type": "latency", "latency_ms": 300, "jitter_ms": 0, "percent": 100})
    status, took = get(c)
    assert status == 200 and 0.28 < took < 0.6
    hub.set("t", None)
    assert get(c)[1] < 0.2
    assert c.sock is sock


def test_error_then_normal(hub):
    if hub.protocol == "tcp":
        pytest.skip("HTTP only")
    c = http.client.HTTPConnection("127.0.0.1", hub.port, timeout=3)
    assert get(c)[0] == 200
    hub.set("t", {"type": "error", "status": 503, "percent": 100})
    c.request("POST", "/", body=b"x" * 200000)
    r = c.getresponse()
    assert r.status == 503 and r.read() == b"injected by faultpilot\n"
    hub.set("t", None)
    assert get(c)[0] == 200


def test_down_resets_open_and_new_connections(hub):
    c = http.client.HTTPConnection("127.0.0.1", hub.port, timeout=3)
    get(c)
    hub.set("t", {"type": "down"})
    with pytest.raises((OSError, http.client.HTTPException)):
        get(c)
    with pytest.raises((OSError, http.client.HTTPException)):
        get(http.client.HTTPConnection("127.0.0.1", hub.port, timeout=3))
    hub.set("t", None)
    assert get(http.client.HTTPConnection("127.0.0.1", hub.port, timeout=3))[0] == 200


def test_blackhole_hangs_until_cleared(hub):
    hub.set("t", {"type": "blackhole"})
    c = http.client.HTTPConnection("127.0.0.1", hub.port, timeout=0.5)
    with pytest.raises(TimeoutError):
        get(c)
    hub.set("t", None)
    assert get(http.client.HTTPConnection("127.0.0.1", hub.port, timeout=3))[0] == 200


def test_throttle(hub):
    hub.set("t", {"type": "throttle", "kbps": 2})
    status, took = get(http.client.HTTPConnection("127.0.0.1", hub.port, timeout=5))
    assert status == 200 and took > 0.3


def test_port_in_use_is_explained(hub):
    with pytest.raises(RuntimeError, match="cannot listen"):
        ProxyHub({"x": {"listen": f"127.0.0.1:{hub.port}", "upstream": "127.0.0.1:1"}}).start()
