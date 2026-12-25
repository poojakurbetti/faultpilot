"""Inject and undo on every infrastructure target, against stand-in CLIs."""

import json

import pytest

from faultpilot.faults import Injector

AWS = {"kind": "aws", "account_id": "111122223333", "region": "ap-south-1"}
AZ = {"kind": "azure", "subscription": "sub-1", "resource_group": "rg", "name": "n"}
GCP = {"kind": "gcp", "project": "proj-1", "name": "n"}
K8S = {"kind": "kubernetes", "context": "staging", "namespace": "shop", "deployment": "api", "selector": "app=api"}


def inject(tmp_path, target, fault):
    inj = Injector({"t": target}, None, tmp_path / "w")
    fault = {"target": "t", **fault}
    inj.inject(fault, inj.prepare(fault))
    return inj


@pytest.mark.parametrize("target, fault", [
    ({"kind": "docker", "container": "c"}, {"type": "stop"}),
    ({"kind": "docker", "compose_service": "c"}, {"type": "pause"}),
    ({**AZ, "resource": "vm"}, {"type": "stop"}),
    ({**AZ, "resource": "chaos-studio"}, {"type": "run-experiment"}),
    ({**GCP, "resource": "vm", "zone": "z"}, {"type": "stop"}),
    ({**AWS, "resource": "fis", "template_id": "EXT1"}, {"type": "run-template"}),
])
def test_stop_and_undo(fake_cli, tmp_path, target, fault):
    inj = inject(tmp_path, target, fault)
    assert fake_cli.read()["up"] is False and inj.journal.exists()
    inj.undo()
    assert fake_cli.read()["up"] is True and not inj.journal.exists()


@pytest.mark.parametrize("target, fault", [
    ({**AZ, "resource": "vmss"}, {"type": "scale", "size": 1}),
    ({**GCP, "resource": "mig", "region": "r"}, {"type": "scale", "size": 1}),
    (K8S, {"type": "scale", "replicas": 1}),
])
def test_scale_restores_the_original_size(fake_cli, tmp_path, target, fault):
    fake_cli.write(size=7)
    inj = inject(tmp_path, target, fault)
    assert fake_cli.read()["size"] == 1
    inj.undo()
    assert fake_cli.read()["size"] == 7


def test_fis_undo_uses_the_returned_id(fake_cli, tmp_path):
    inject(tmp_path, {**AWS, "resource": "fis", "template_id": "EXT1"}, {"type": "run-template"}).undo()
    assert fake_cli.read()["calls"][-1][-2:] == ["--id", "EXP42"]


def test_wrong_aws_account_changes_nothing(fake_cli, tmp_path):
    fake_cli.write(account="999999999999")
    with pytest.raises(RuntimeError, match="logged in to account 999999999999"):
        inject(tmp_path, {**AWS, "resource": "ec2", "instance_id": "i-1"}, {"type": "stop"})
    assert len(fake_cli.read()["calls"]) == 1


def test_scope_is_on_every_command(fake_cli, tmp_path):
    for target, flag in (({**AZ, "resource": "vm"}, ["--subscription", "sub-1"]),
                         ({**GCP, "resource": "vm", "zone": "z"}, ["--project", "proj-1"])):
        fake_cli.write()
        inject(tmp_path, target, {"type": "stop"}).undo()
        calls = fake_cli.read()["calls"]
        assert len(calls) == 3
        assert all(c[c.index(flag[0]) + 1] == flag[1] for c in calls)


def test_crash_then_heal(fake_cli, tmp_path):
    inject(tmp_path, {"kind": "docker", "container": "c"}, {"type": "stop"})
    after = Injector({"t": {"kind": "docker", "container": "c"}}, None, tmp_path / "w")
    with pytest.raises(RuntimeError, match="faultpilot heal"):
        after.prepare({"target": "t", "type": "stop"})
    assert [f["type"] for f in after.heal()] == ["stop"]
    assert fake_cli.read()["up"] is True and after.heal() == []


def test_failed_undo_is_loud_and_keeps_the_journal(fake_cli, tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    inj = inject(tmp_path, {"kind": "docker", "container": "c"}, {"type": "stop"})
    state = fake_cli.read()
    fake_cli.write(**{**state, "fail": "docker start"})
    with pytest.raises(RuntimeError, match="COULD NOT UNDO"):
        inj.undo()
    assert json.loads(inj.journal.read_text())[0]["undo"]


def test_pod_kill_needs_a_controller(fake_cli, tmp_path):
    pod = {"metadata": {"name": "api-1", "ownerReferences": [{}]}, "status": {"phase": "Running"}}
    fake_cli.write(pods=[pod])
    inject(tmp_path, K8S, {"type": "pod-kill", "count": 1}).undo()
    assert "api-1" in fake_cli.read()["calls"][-1]
    fake_cli.write(pods=[{**pod, "metadata": {"name": "bare"}}])
    with pytest.raises(RuntimeError, match="no controller"):
        inject(tmp_path, K8S, {"type": "pod-kill", "count": 1})


def test_one_failed_undo_does_not_stop_the_other(fake_cli, tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    fake_cli.write(size=5)
    inj = Injector({"c": {"kind": "docker", "container": "c"}, "k": K8S}, None, tmp_path / "w")
    faults = [{"target": "k", "type": "scale", "replicas": 0}, {"target": "c", "type": "stop"}]
    for f, p in [(f, inj.prepare(f)) for f in faults]:
        inj.inject(f, p)
    fake_cli.write(**{**fake_cli.read(), "fail": "docker start"})
    with pytest.raises(RuntimeError, match="COULD NOT UNDO"):
        inj.undo()
    assert fake_cli.read()["size"] == 5
    assert [e["fault"]["target"] for e in json.loads(inj.journal.read_text())] == ["c"]
    fake_cli.write(**{**fake_cli.read(), "fail": None})
    assert len(inj.heal()) == 1 and fake_cli.read()["up"] and not inj.journal.exists()


def docker_info(monkeypatch, **host):
    info = {"Id": "abc", "State": {"Status": "running"}, "HostConfig": host,
            "NetworkSettings": {"Networks": {"a": {}, "b": {}}}}
    monkeypatch.setattr("faultpilot.faults.query", lambda argv: [info] if "inspect" in argv else 8 * 1024 ** 3)


@pytest.mark.parametrize("host, kind, message", [
    ({"NetworkMode": "host"}, "dns-down", "more than the container"),
    ({"NetworkMode": "container:x"}, "packet-loss", "more than the container"),
    ({"AutoRemove": True}, "stop", "--rm"),
])
def test_dangerous_containers_are_refused(monkeypatch, tmp_path, host, kind, message):
    docker_info(monkeypatch, **host)
    with pytest.raises(RuntimeError, match=message):
        Injector({"c": {"kind": "docker", "container": "c"}}, None, tmp_path).prepare({"target": "c", "type": kind, "percent": 5})


def test_a_container_killed_by_its_fault_is_started_again(monkeypatch, tmp_path):
    docker_info(monkeypatch)
    plan = Injector({"c": {"kind": "docker", "container": "c"}}, None, tmp_path).prepare({"target": "c", "type": "memory-limit", "mb": 64})
    assert plan["undo"][0]["argv"] == ["docker", "start", "c"]


def test_every_undo_step_and_fault_is_tried(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    calls = []

    class Hub:
        def set(self, name, fault):
            calls.append((name, fault))
    flag = tmp_path / "flag"
    broken = tmp_path / "not-executable"
    broken.write_text("")
    inj = Injector({}, Hub(), tmp_path / "w")
    inj.inject({"target": "p", "type": "down"}, None)
    inj.inject({"target": "x", "type": "y"}, {"do": [], "undo": [{"argv": [str(broken)]}, {"argv": ["touch", str(flag)]}]})
    with pytest.raises(RuntimeError, match="COULD NOT UNDO"):
        inj.undo()
    assert flag.exists() and calls[-1] == ("p", None)
    assert [e["fault"]["target"] for e in inj.active] == ["x"] and inj.journal.exists()


def test_heal_reads_the_old_journal(fake_cli, tmp_path):
    fake_cli.write(up=False)
    inj = Injector({}, None, tmp_path)
    inj.journal.write_text(json.dumps({"fault": {"target": "c", "type": "stop"}, "undo": [{"argv": ["docker", "start", "c"]}]}))
    assert len(inj.heal()) == 1 and fake_cli.read()["up"]
