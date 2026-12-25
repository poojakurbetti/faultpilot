"""`faultpilot init`: write a starter config, reading what it can."""

import urllib.request
from pathlib import Path

import yaml

HEADER = """# faultpilot config. Reference: docs/configuration.md
# `${NAME}` and `${NAME:-default}` read environment variables, so keep secrets out of this file.
"""


def _spec(source):
    if source.startswith(("http://", "https://")):
        with urllib.request.urlopen(source, timeout=15) as r:
            return yaml.safe_load(r.read())
    return yaml.safe_load(Path(source).read_text())


def openapi_requests(source, limit=10):
    """Only GET operations with nothing required, so nothing is written or guessed."""
    spec = _spec(source)
    out = []
    for path, ops in (spec.get("paths") or {}).items():
        op = (ops or {}).get("get")
        if op is None or "{" in path:
            continue
        params = (ops.get("parameters") or []) + (op.get("parameters") or [])
        if any(not isinstance(p, dict) or "$ref" in p or p.get("required") for p in params):
            continue
        codes = [int(c) for c in op.get("responses") or {} if str(c).isdigit() and 200 <= int(c) < 400]
        out.append({"name": op.get("operationId") or path, "path": path, "expect_status": codes or [200]})
    return out[:limit]


def build(url, openapi=None, compose=None):
    from urllib.parse import urlsplit
    host = urlsplit(url).hostname
    reqs = openapi_requests(openapi) if openapi else [{"name": "home", "path": "/", "expect_status": [200]}]
    if not reqs:
        raise ValueError("the OpenAPI file has no GET operation without required parameters; add load.requests by hand")
    targets = {}
    if compose:
        project = yaml.safe_load(Path(compose).read_text())
        for name in project.get("services") or {}:
            targets[name] = {"kind": "docker", "compose_service": name}
    if not targets:
        targets["my-dependency"] = {"kind": "proxy", "listen": "127.0.0.1:19000", "upstream": "127.0.0.1:9000",
                                    "description": "Point your app at `listen` instead of the real address."}
    cfg = {"version": 1, "name": "my-system", "description": "What this system does and which dependencies are essential.",
           "load": {"base_url": url.rstrip("/"), "rate": 10, "timeout": "5s", "requests": reqs},
           "slo": {"max_error_rate": 0.01, "p95_ms": 1000}, "targets": targets}
    if host not in ("localhost", "127.0.0.1", "::1"):
        cfg["guardrails"] = {"allowed_hosts": [host]}
    return HEADER + yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)
