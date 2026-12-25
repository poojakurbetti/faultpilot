"""Run k6 as a separate process and stream its measurements."""

from __future__ import annotations

import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from .config import seconds


def find_k6(explicit=None):
    path = shutil.which(explicit or os.environ.get("K6_BIN") or "k6")
    if not path:
        raise RuntimeError("k6 is not installed. See https://grafana.com/docs/k6/latest/set-up/install-k6/ "
                           "or use the Docker image, which includes it.")
    return path


def _parse_time(s):
    # k6 prints nanoseconds; Python keeps microseconds.
    s = s.replace("Z", "+00:00")
    head, dot, tail = s.partition(".")
    if dot:
        i = next((i for i, c in enumerate(tail) if not c.isdigit()), len(tail))
        s = f"{head}.{tail[:i][:6].ljust(6, '0')}{tail[i:]}"
    return datetime.fromisoformat(s).timestamp()


def script_requests(load):
    out = []
    for r in load["requests"]:
        body = r.get("body")
        headers = {str(k): str(v) for k, v in (r.get("headers") or {}).items()}
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
            headers.setdefault("Content-Type", "application/json")
        status = r.get("expect_status", [200])
        out.append({"name": r.get("name") or r["path"], "method": str(r.get("method", "GET")).upper(),
                    "path": r["path"], "weight": r.get("weight", 1), "headers": headers, "body": body,
                    "expect_status": status if isinstance(status, list) else [status],
                    "expect_body": r.get("expect_body"), "follow_redirects": r.get("follow_redirects") is True})
    return out


class K6Run:
    """samples: (start_time, latency_ms, failed, endpoint, end_time)."""

    def __init__(self, k6, cfg, rate, duration):
        self.samples = []
        self.checks = []      # (time, ok)
        self.dropped = []     # times
        self.lock = threading.Lock()
        self.tmp = tempfile.TemporaryDirectory(prefix="faultpilot-")
        d = Path(self.tmp.name)
        self.out, self.log = d / "out.json", d / "k6.log"
        self.out.touch()
        load = cfg.load
        timeout = seconds(load["timeout"])
        vus = min(2000, max(5, math.ceil(rate * (timeout + 1) * 1.1)))
        env = {**os.environ, "FP_BASE_URL": load["base_url"], "FP_RATE": str(rate),
               "FP_DURATION": f"{int(duration)}s", "FP_VUS": str(vus)}
        if load.get("script"):
            script = cfg.root / load["script"]
        else:
            script = Path(__file__).with_name("load.js")
            plan = d / "plan.json"
            plan.touch(mode=0o600)  # may hold auth headers
            plan.write_text(json.dumps({"rate": rate, "duration": int(duration), "vus": vus,
                                        "timeout_ms": int(timeout * 1000), "base_url": load["base_url"].rstrip("/"),
                                        "requests": script_requests(load)}))
            env["FP_PLAN"] = str(plan)
        self._log = open(self.log, "w")
        # Its own session, so Ctrl-C reaches faultpilot first and the fault is undone before k6 stops.
        self.proc = subprocess.Popen(
            [k6, "run", "--quiet", "--no-usage-report", "--address", "localhost:0",
             "--out", f"json={self.out}", str(script)],
            stdout=self._log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env, start_new_session=True)
        # If faultpilot is killed outright, nothing else would stop the load.
        self.watchdog = subprocess.Popen(
            ["sh", "-c", 'while kill -0 "$0" 2>/dev/null; do sleep 1; done; kill -INT "$1"', str(os.getpid()), str(self.proc.pid)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self._done = threading.Event()
        self.tail = threading.Thread(target=self._tail, daemon=True)
        self.tail.start()

    def _tail(self):
        buf, latency = "", (None, 0.0)
        with open(self.out) as f:
            while True:
                finished = self._done.is_set()
                data = f.read(1 << 20)
                if not data:
                    if finished:
                        return
                    time.sleep(0.1)
                    continue
                buf += data
                *lines, buf = buf.split("\n")
                for line in lines:
                    latency = self._line(line, latency)

    def _line(self, line, latency):
        try:
            p = json.loads(line)
        except ValueError:
            return latency
        if p.get("type") != "Point":
            return latency
        m, d = p["metric"], p["data"]
        if m == "http_req_duration":
            return d["time"], d["value"]
        if m == "http_req_failed":
            # k6 writes one request's points together, so the last duration is this request's.
            ms = latency[1] if latency[0] == d["time"] else 0.0
            end = _parse_time(d["time"])
            with self.lock:
                self.samples.append((end - ms / 1000, ms, d["value"] > 0, d["tags"].get("name", "?"), end))
        elif m == "checks":
            with self.lock:
                self.checks.append((_parse_time(d["time"]), d["value"] > 0))
        elif m == "dropped_iterations":
            with self.lock:
                self.dropped += [_parse_time(d["time"])] * int(d["value"])
        return latency

    def snapshot(self):
        with self.lock:
            return list(self.samples)

    def exited(self):
        return self.proc.poll() is not None

    def error_text(self):
        self._log.flush()
        return self.log.read_text()[-800:].strip()

    def stop(self):
        self.watchdog.kill()
        self.watchdog.wait()
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self._done.set()
        self.tail.join(10)
        self._log.close()

    def cleanup(self):
        self.tmp.cleanup()
