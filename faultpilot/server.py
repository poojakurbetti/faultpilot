"""The self-service console: a small local web server."""

from __future__ import annotations

import hmac
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .engine import describe_all
from .planner import add_explanation, autopilot, coverage, make_planner, unattended
from .report import WEB

LOCAL = {"localhost", "127.0.0.1", "::1"}


class Console:
    def __init__(self, engine, use_ai=True):
        self.engine, self.cfg = engine, engine.cfg
        self.planner = make_planner(self.cfg, use_ai)
        self.token = secrets.token_urlsafe(24)
        self.experiments = [{**e, "source": "config"} for e in self.cfg.experiments]
        self.live = None
        self.error = self.note = ""
        self.planning = False
        self.job = threading.Lock()
        engine.on_update = self._update

    def _update(self, live):
        self.live = None if live["phase"] == "done" else live

    def state(self):
        return {
            "system": self.cfg.name, "environment": self.cfg.env, "protected": self.cfg.protected,
            "targets": list(self.cfg.targets), "unattended": self.cfg.guardrails["unattended_kinds"],
            "planner": self.planner.name, "note": self.note, "error": self.error, "planning": self.planning,
            "busy": self.job.locked(), "live": self.live,
            "experiments": [{"name": e["name"], "hypothesis": e["hypothesis"], "source": e["source"],
                             "summary": describe_all(e)} for e in self.experiments],
            "coverage": {k: v for k, v in coverage(self.cfg, self.engine.history).items() if k != "rows"},
            "history": [{"id": h["id"], "name": h["experiment"]["name"], "verdict": h["verdict"]}
                        for h in reversed(self.engine.history)],
        }

    def background(self, fn):
        if not self.job.acquire(blocking=False):
            raise ValueError("something is already running")
        self.error = ""

        def go():
            try:
                fn()
            except Exception as e:  # shown in the console
                self.error = str(e)
            finally:
                self.planning, self.live = False, None
                self.job.release()
        threading.Thread(target=go, daemon=True).start()

    def add(self, plan):
        self.note = plan["note"]
        known = {e["name"] for e in self.experiments}
        self.experiments += [{**e, "source": "suggested"} for e in plan["experiments"] if e["name"] not in known]

    def plan(self):
        # Set inside the job, so a request refused as busy cannot leave it on.
        def go():
            self.planning = True
            plan = self.planner.propose(self.engine.history, 3)
            self.add(plan)
            if not plan["experiments"]:
                self.error = "\n".join(["No new experiments to suggest.", *plan["rejected"]])
        self.background(go)

    def run(self, name):
        if self.cfg.protected:
            raise ValueError("protected environments run from the terminal only: faultpilot run <name>")
        exp = next((e for e in self.experiments if e["name"] == name), None)
        if not exp:
            raise ValueError("no such experiment")
        exp = {k: v for k, v in exp.items() if k != "source"}
        self.background(lambda: add_explanation(self.engine, self.planner, self.engine.run(exp)))

    def auto(self, budget):
        if self.cfg.protected:
            raise ValueError("autopilot is off in protected environments")
        if not isinstance(budget, int) or not 1 <= budget <= 20:
            raise ValueError("budget must be from 1 to 20")
        self.engine.stop_event.clear()
        self.background(lambda: autopilot(
            self.engine, self.planner, budget, lambda es: unattended(self.cfg, es),
            lambda kind, data: self.add(data) if kind == "plan" else None))


def make_server(console, host, port, allow_hosts=()):
    page = (WEB / "console.html").read_text()
    for key, val in (("/*STYLE*/", (WEB / "style.css").read_text()), ("/*CHART*/", (WEB / "chart.js").read_text()),
                     ("/*TOKEN*/", console.token)):
        page = page.replace(key, val)
    hosts = LOCAL | set(allow_hosts)

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(data)

        def host_ok(self):
            # Blocks DNS rebinding: a web page cannot reach us under its own name.
            if urlsplit(f"//{self.headers.get('Host', '')}").hostname in hosts:
                return True
            self.reply(403, {"error": "unknown Host header; start the console with --allow-host to permit it"})
            return False

        def do_GET(self):
            if not self.host_ok():
                return
            u = urlsplit(self.path)
            if u.path == "/":
                self.reply(200, page, "text/html")
            elif u.path == "/api/state":
                self.reply(200, console.state())
            elif u.path == "/api/result":
                rid = parse_qs(u.query).get("id", [""])[0]
                r = next((h for h in console.engine.history if h["id"] == rid), None)
                self.reply(200 if r else 404, r or {"error": "no such result"})
            else:
                self.reply(404, {"error": "not found"})

        def do_POST(self):
            if not self.host_ok():
                return
            if not hmac.compare_digest(self.headers.get("X-Faultpilot", ""), console.token):
                return self.reply(403, {"error": "reload the page: this console was restarted"})
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 10000)) or "{}")
                action = {"/api/plan": console.plan, "/api/run": lambda: console.run(body.get("name")),
                          "/api/auto": lambda: console.auto(body.get("budget")), "/api/stop": console.engine.stop}.get(self.path)
                if not action:
                    return self.reply(404, {"error": "not found"})
                action()
                self.reply(200, {"ok": True})
            except (ValueError, AttributeError) as e:
                self.reply(400, {"error": str(e)})

        def log_message(self, *a):
            pass

    class Server(ThreadingHTTPServer):
        daemon_threads = True
    return Server((host, port), Handler)
