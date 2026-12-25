"""Every Docker and Kubernetes fault, applied to the real thing and undone.

Opt in with FAULTPILOT_REAL=docker or FAULTPILOT_REAL=kubernetes. CI does both.
Kubernetes uses the context in FAULTPILOT_CONTEXT (default kind-kind).
"""

import json
import os
import subprocess
import time

import pytest

from faultpilot.faults import Injector

REAL = os.environ.get("FAULTPILOT_REAL", "")
APP = "faultpilot-test-app"
NET = "faultpilot-test-net"
CONTEXT = os.environ.get("FAULTPILOT_CONTEXT", "kind-kind")


def sh(*argv, check=True):
    r = subprocess.run(argv, capture_output=True, text=True)
    assert not check or r.returncode == 0, f"{argv}: {r.stderr}"
    return r.stdout.strip()


def eventually(fn, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.5)
    return False


docker_only = pytest.mark.skipif(REAL != "docker", reason="set FAULTPILOT_REAL=docker")
k8s_only = pytest.mark.skipif(REAL != "kubernetes", reason="set FAULTPILOT_REAL=kubernetes")


@pytest.fixture(params=["plain", "limited"])
def app(request):
    sh("docker", "rm", "-f", APP, check=False)
    sh("docker", "network", "create", NET, check=False)
    limits = ["--cpus", "0.5", "--memory", "256m"] if request.param == "limited" else []
    sh("docker", "run", "-d", "--name", APP, "--network", NET, "--network-alias", "shop", *limits,
       "python:3.13-alpine", "python", "-u", "-m", "http.server", "8000")
    assert eventually(reachable)
    yield {"kind": "docker", "container": APP}
    sh("docker", "rm", "-f", APP, check=False)
    sh("docker", "network", "rm", NET, check=False)


def reachable():
    """Another container on the same network can call the app by its alias."""
    r = subprocess.run(["docker", "run", "--rm", "--network", NET, "python:3.13-alpine", "wget", "-qO-", "-T", "2",
                        "http://shop:8000/"], capture_output=True, text=True)
    return "Directory listing" in r.stdout


def inspect(path):
    d = json.loads(sh("docker", "inspect", APP))[0]
    for k in path.split("."):
        d = d[k]
    return d


def resolves():
    return subprocess.run(["docker", "exec", APP, "timeout", "4", "python", "-c",
                           "import socket; socket.gethostbyname('shop')"], capture_output=True).returncode == 0


def cgroup(name):
    return sh("docker", "exec", APP, "cat", f"/sys/fs/cgroup/{name}")


def inject(tmp_path, target, **fault):
    inj = Injector({"t": target}, None, tmp_path)
    fault = {"target": "t", **fault}
    inj.inject(fault, inj.prepare(fault))
    return inj


@docker_only
@pytest.mark.parametrize("kind, during", [("stop", "exited"), ("kill", "exited"), ("pause", "paused")])
def test_docker_lifecycle(app, tmp_path, kind, during):
    inj = inject(tmp_path, app, type=kind)
    assert inspect("State.Status") == during
    inj.undo()
    assert inspect("State.Status") == "running" and eventually(reachable)


@docker_only
def test_docker_cpu(app, tmp_path):
    before = cgroup("cpu.max").split()
    inj = inject(tmp_path, app, type="cpu-limit", percent=10)
    quota, period = map(int, cgroup("cpu.max").split())
    assert quota / period == pytest.approx(0.1)
    inj.undo()
    assert cgroup("cpu.max").split()[0] == before[0]


@docker_only
def test_docker_memory(app, tmp_path):
    before = cgroup("memory.max")
    inj = inject(tmp_path, app, type="memory-limit", mb=64)
    assert int(cgroup("memory.max")) == 64 * 1024 * 1024
    inj.undo()
    after = int(cgroup("memory.max"))
    assert after == int(before) if before != "max" else after > 1024 ** 3
    assert inspect("State.Status") == "running"


@docker_only
def test_docker_disconnect(app, tmp_path):
    inj = inject(tmp_path, app, type="disconnect")
    assert not reachable()
    inj.undo()
    assert eventually(reachable)


@docker_only
def test_docker_packet_loss(app, tmp_path):
    inj = inject(tmp_path, app, type="packet-loss", percent=100)
    assert not reachable()
    inj.undo()
    assert eventually(reachable)


@docker_only
def test_docker_dns(app, tmp_path):
    assert resolves()
    inj = inject(tmp_path, app, type="dns-down")
    assert not resolves() and reachable()
    inj.undo()
    assert eventually(resolves)


@docker_only
def test_docker_log_evidence(app, tmp_path):
    from faultpilot.evidence import Watcher
    w = Watcher({"app": {"docker": APP}}, tmp_path)
    t0 = time.time()
    time.sleep(2)
    t1 = time.time()
    for _ in range(4):
        subprocess.run(["docker", "exec", APP, "wget", "-qO-", "http://127.0.0.1:8000/missing"], capture_output=True)
    time.sleep(1)
    changes = w.compare(t0, t1, time.time())["app"]["changes"]
    assert any("missing" in c["text"] for c in changes), changes


K8S = {"kind": "kubernetes", "context": CONTEXT, "namespace": "default", "deployment": "web", "selector": "app=web"}


def kubectl(*argv, check=True):
    return sh("kubectl", "--context", CONTEXT, *argv, check=check)


@pytest.fixture
def web():
    kubectl("create", "deployment", "web", "--image=registry.k8s.io/pause:3.10", "--replicas=2")
    kubectl("rollout", "status", "deployment/web", "--timeout=120s")
    yield
    kubectl("delete", "deployment", "web", "--now")


def ready():
    return kubectl("get", "deployment", "web", "-o", "jsonpath={.status.readyReplicas}")


@k8s_only
def test_kubernetes_faults(web, tmp_path):
    pods = set(kubectl("get", "pods", "-l", "app=web", "-o", "name").split())
    inject(tmp_path, K8S, type="pod-kill", count=1).undo()
    assert eventually(lambda: ready() == "2")
    assert set(kubectl("get", "pods", "-l", "app=web", "-o", "name").split()) != pods
    inj = inject(tmp_path, K8S, type="scale", replicas=0)
    assert eventually(lambda: ready() == "")
    inj.undo()
    assert eventually(lambda: ready() == "2")
