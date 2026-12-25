"""A tiny shop with one good dependency and one deliberate design flaw.

/products  -> recommendations, with a 150 ms timeout and a fallback   (resilient)
/checkout  -> payments, with no useful timeout, retry or fallback     (fragile)
Both share a pool of 8 workers, so slow payments also starve /products. That
only shows up under steady traffic, which is why the kit is built around k6.
"""

import json
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONFIG = Path(__file__).with_name("faultpilot.yaml")
SHOP, PAYMENTS, RECS = 18080, 18081, 18082


def _serve(port, routes):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            fn = routes.get(self.path)
            status, body = fn() if fn else (404, {"error": "not found"})
            data = json.dumps(body).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass

        def log_message(self, *a):
            pass

    class S(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 256

        def handle_error(self, *a):
            pass
    s = S(("127.0.0.1", port), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def _get(url, timeout):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as r:
        return json.load(r)


def start(payments_url="http://127.0.0.1:19081", recs_url="http://127.0.0.1:19082"):
    workers = threading.Semaphore(8)

    def slow(ms, body):
        time.sleep(ms / 1000)
        return 200, body

    def products():
        with workers:
            try:
                recs = _get(f"{recs_url}/recommendations", 0.15)
            except (OSError, ValueError):
                recs = {"items": [], "fallback": True}
            return 200, {"products": ["mug", "lamp"], "recommendations": recs}

    def checkout():
        with workers:
            try:
                return 200, {"order": "ok", "payment": _get(f"{payments_url}/charge", 30)}
            except (OSError, ValueError):
                return 502, {"error": "payment failed"}

    return [_serve(PAYMENTS, {"/charge": lambda: slow(20, {"charged": True})}),
            _serve(RECS, {"/recommendations": lambda: slow(10, {"items": ["teapot"]})}),
            _serve(SHOP, {"/products": products, "/checkout": checkout})]
