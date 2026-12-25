import pytest

from faultpilot.config import ConfigError, merge, seconds

EXP = {"name": "slow-db", "fault": {"target": "db", "type": "latency", "latency_ms": 200}}


def errors(make, raw, env=None):
    with pytest.raises(ConfigError) as e:
        make(raw, env)
    return "\n".join(e.value.errors)


def test_durations():
    assert [seconds(x) for x in ("500ms", "10s", "2m", 3)] == [0.5, 10, 120, 3]
    with pytest.raises(ValueError):
        seconds("soon")


def test_experiment_gets_defaults(make, raw):
    raw["experiments"] = [EXP]
    e = make(raw).experiments[0]
    assert e["fault"] == {"target": "db", "type": "latency", "latency_ms": 200, "jitter_ms": 0, "percent": 100}
    assert e["phases"]["fault"] == 20 and e["expect"]["recover_within"] == 10


@pytest.mark.parametrize("change, message", [
    ({"fault": {"target": "nope", "type": "latency"}}, "must be one of: db"),
    ({"fault": {"target": "db", "type": "rm -rf"}}, "must be one of"),
    ({"fault": {"target": "db", "type": "latency", "latency_ms": 1e9}}, "from 1 to 30000"),
    ({"fault": {"target": "db", "type": "latency", "cmd": "x"}}, "unknown fault parameters: cmd"),
    ({"phases": {"fault": "1h"}}, "not a duration"),
    ({"phases": {"fault": "10m"}}, "max_fault_duration"),
    ({"rate": 5000}, "from 1 to 100"),
    ({"script": "evil.js"}, "unknown keys: script"),
    ({"name": "../../etc"}, "name must be"),
])
def test_unsafe_experiments_are_refused(make, raw, change, message):
    cfg = make(raw)
    with pytest.raises(ConfigError, match=message.replace("(", r"\(")):
        cfg.check_experiment({**EXP, **change})


def test_load_only_goes_to_allowed_hosts(make, raw):
    raw["load"]["base_url"] = "https://example.com"
    assert "allowed_hosts" in errors(make, raw)
    raw["guardrails"] = {"allowed_hosts": ["Example.com"]}  # AWS load balancer names have capitals
    make(raw)


def test_environments_overlay_the_base(make, raw):
    raw["environments"] = {
        "local": {},
        "aws-staging": {"load": {"rate": 50}, "targets": {"db": None, "web": {
            "kind": "aws", "resource": "ec2", "account_id": "012345678901", "region": "ap-south-1", "instance_id": "i-1"}}},
        "prod-eu": {},
        "azure-live": {"guardrails": {"allow_production": True}},
    }
    assert "choose an environment" in errors(make, raw)
    assert "unknown environment" in errors(make, raw, "moon")
    assert "looks like production" in errors(make, raw, "prod-eu")
    assert make(raw, "azure-live").protected
    assert list(make(raw, "local").targets) == ["db"]
    c = make(raw, "aws-staging")
    assert list(c.targets) == ["web"] and c.load["rate"] == 50 and not c.protected


def test_merge_leaves_base_alone():
    base = {"a": {"b": 1, "c": [1]}}
    assert merge(base, {"a": {"c": [2]}}) == {"a": {"b": 1, "c": [2]}}
    assert base == {"a": {"b": 1, "c": [1]}}


def test_environment_variables(make, raw, monkeypatch):
    raw["load"]["requests"][0]["headers"] = {"Authorization": "Bearer ${T_TOKEN}", "X": "${T_NONE:-dflt}"}
    assert "T_TOKEN is not set" in errors(make, raw)
    monkeypatch.setenv("T_TOKEN", "s3cret")
    assert make(raw).load["requests"][0]["headers"] == {"Authorization": "Bearer s3cret", "X": "dflt"}


@pytest.mark.parametrize("target, message", [
    ({"kind": "aws", "resource": "ec2", "region": "x", "instance_id": "i"}, "account_id is required"),
    ({"kind": "aws", "resource": "ec2", "account_id": 123, "region": "x", "instance_id": "i"}, "must be quoted"),
    ({"kind": "azure", "resource": "vm", "resource_group": "g", "name": "n"}, "subscription is required"),
    ({"kind": "gcp", "resource": "mig", "project": "p", "name": "n"}, "either zone or region"),
    ({"kind": "gcp", "resource": "vm", "project": "p", "zone": "z", "name": "--all"}, "must not start with"),
    ({"kind": "kubernetes", "namespace": "n", "selector": "a=b"}, "context is required"),
    ({"kind": "command", "faults": {"x": {"inject": "rm -rf /", "revert": ["true"]}}}, "list of arguments"),
    ({"kind": "mainframe"}, "unknown kind"),
])
def test_bad_targets(make, raw, target, message):
    raw["targets"] = {"x": target}
    assert message in errors(make, raw)


def test_combined_faults(make, raw):
    raw["targets"]["cache"] = {**raw["targets"]["db"], "listen": "127.0.0.1:2"}
    cfg = make(raw)
    down = {"target": "cache", "type": "down"}
    assert cfg.check_experiment({**EXP, "also": [down]})["also"] == [down]
    for bad in ([{"target": "db", "type": "down"}], [down] * 3, "x"):
        with pytest.raises(ConfigError):
            cfg.check_experiment({**EXP, "also": bad})


def test_production_is_stricter(make, raw):
    raw["targets"]["cache"] = {**raw["targets"]["db"], "listen": "127.0.0.1:2"}
    raw["protected"], raw["guardrails"] = True, {"allow_production": True, "abort_error_rate": 1}
    cfg = make(raw)
    assert cfg.guardrails["abort_error_rate"] == 0.05 and cfg.guardrails["max_fault_duration"] == 30
    assert cfg.check_experiment(EXP)["fault"]["percent"] == 10
    for bad in ({"fault": {**EXP["fault"], "percent": 50}}, {"fault": {"target": "db", "type": "down"}},
                {"phases": {"fault": "60s"}}, {"also": [{"target": "cache", "type": "latency"}]}):
        with pytest.raises(ConfigError):
            cfg.check_experiment({**EXP, **bad})


@pytest.mark.parametrize("source", [{}, {"file": "a", "docker": "b"}, {"prometheus": "http://x"}, {"docker": "--all"},
                                    {"kubernetes": {"context": "c"}}, "x"])
def test_bad_evidence(make, raw, source):
    raw["evidence"] = {"x": source}
    assert "evidence.x" in errors(make, raw)
