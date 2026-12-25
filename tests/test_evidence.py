import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

from faultpilot.evidence import clean, log_changes, metric_changes


def test_only_unusual_lines_are_reported():
    ok = [f"GET /a 200 in {i} ms" for i in range(50)]
    bad = [f"2026-01-01T00:00:{i} pool exhausted, waiting {i}" for i in range(9)]
    got = log_changes(ok, ok + bad, 10, 10)
    assert len(got) == 1 and got[0]["during"] == 9 and "pool exhausted" in got[0]["text"]
    assert log_changes(ok, ok * 2, 10, 20) == []


def test_secrets_are_hidden():
    line = clean('user=a@b.com Authorization: Bearer abc.def password="hunter2" api_key=xyz ok')
    assert not any(x in line for x in ("a@b.com", "abc.def", "hunter2", "xyz")) and line.endswith("ok")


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
