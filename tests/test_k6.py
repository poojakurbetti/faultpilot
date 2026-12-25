import subprocess
import sys
import time

from faultpilot.k6 import _parse_time, script_requests


def test_k6_timestamps():
    a = _parse_time("2026-01-01T00:00:00.123456789Z")
    assert abs(a - _parse_time("2026-01-01T05:30:00.1234+05:30")) < 0.001
    assert _parse_time("2026-01-01T00:00:01Z") - a < 1


def test_json_bodies_get_a_content_type():
    r = script_requests({"requests": [{"path": "/o", "method": "post", "body": {"a": 1}, "expect_status": 201}]})[0]
    assert (r["method"], r["body"], r["expect_status"]) == ("POST", '{"a": 1}', [201])
    assert r["headers"] == {"Content-Type": "application/json"}


def test_load_stops_if_faultpilot_is_killed(tmp_path, make, raw):
    fake = tmp_path / "k6"
    fake.write_text("#!/bin/sh\nexec sleep 60\n")
    fake.chmod(0o755)
    code = ("import sys, time, pathlib\nfrom faultpilot.config import Config\nfrom faultpilot.k6 import K6Run\n"
            f"k = K6Run({str(fake)!r}, Config({raw!r}, pathlib.Path('.')), 1, 10)\n"
            "print(k.proc.pid, flush=True)\ntime.sleep(60)")
    parent = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    pid = parent.stdout.readline().strip()
    alive = ["kill", "-0", pid]
    assert subprocess.run(alive).returncode == 0
    parent.kill()
    parent.wait()
    deadline = time.time() + 5
    while time.time() < deadline and _running(pid):
        time.sleep(0.2)
    assert not _running(pid)


def _running(pid):
    state = subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")
