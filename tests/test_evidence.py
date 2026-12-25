import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from faultpilot.evidence import Watcher, clean, log_changes, metric_changes


def test_only_unusual_lines_are_reported():
    ok = [f"GET /a 200 in {i} ms" for i in range(50)]
    bad = [f"2026-01-01T00:00:{i} pool exhausted, waiting {i}" for i in range(9)]
    got = log_changes(ok, ok + bad, 10, 10)
    assert len(got) == 1 and got[0]["during"] == 9 and "pool exhausted" in got[0]["text"]
    assert log_changes(ok, ok * 2, 10, 20) == []


@pytest.mark.parametrize("line", [
    "access_token=S3CRET-value", "refresh_token: S3CRET", "client_secret=S3CRET", "DB_PASSWORD=S3CRET", "AWS_SECRET_ACCESS_KEY=S3CRET/x+y",
    '{"accessToken":"S3CRET"}', "postgres://app:S3CRET@db:5432/x", "Cookie: session=S3CRET; b=S3CRET", "Authorization: Token S3CRET",
    "Authorization: Bearer S3CRET", 'password="my S3CRET x"', r'{\"password\":\"S3CRET\"}', "\x1b[36mpassword=\x1b[0mS3CRET",
    "got eyJhbGciS3CRET.eyJzdWIiS3CRET.S3CRET", "key sk-ant-api03-S3CRETS3CRET", "calling with Bearer S3CRETS3CRET", "api_key=S3CRET",
    "password is S3CRET", "http://u:S3CRET@prom"])
def test_secrets_are_hidden(line):
    assert "S3CRET" not in clean(line), clean(line)


def test_ordinary_lines_survive():
    assert clean("a@b.com pool exhausted after 30 ms ok") == "[email] pool exhausted after 30 ms ok"
    assert "\x1b" not in clean("\x1b]0;title\x07 \x1b[31mred")


def test_unreadable_evidence_is_reported_not_raised(tmp_path):
    w = Watcher({"p": {"prometheus": "http://u:S3CRET@prom:x", "query": "q"}, "f": {"file": "nope.log"}}, tmp_path)
    w.mark()
    w.mark()
    got = w.compare(0, 1, 2)
    assert got["p"]["error"] and got["f"]["error"] and "S3CRET" not in str(got)


def test_prometheus():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            v = "8" if float(q["start"][0]) >= 100 else "2"
            data = json.dumps({"data": {"result": [
                {"metric": {"pool": "web"}, "values": [[0, v], [1, "NaN"]]},
                {"metric": {"pool": "same"}, "values": [[0, "5"]]}]}}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass
    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    got = metric_changes({"prometheus": f"http://127.0.0.1:{s.server_address[1]}", "query": "busy"}, 90, 100, 120)
    s.shutdown()
    assert [x["text"] for x in got] == ["pool=web went from 2 to 8"]
