"""AWS, Azure and Google Cloud faults, driven through each vendor's own CLI.

Using the CLI means faultpilot never handles cloud credentials: whatever login,
role or workload identity the CLI already has is what gets used.

`plan()` reads current state and returns the commands to inject AND undo a
fault before anything is changed, so the undo can be journaled first.
"""

from __future__ import annotations

KINDS = ("aws", "azure", "gcp")

_SCALE = {"scale": {"size": (0, 0, 1000)}}
RESOURCES = {
    "aws": {
        "ec2": (["instance_id"], {"stop": {}, "reboot": {}}),
        "ecs": (["cluster", "service"], {"stop-task": {}, **_SCALE}),
        "asg": (["group"], _SCALE),
        "fis": (["template_id"], {"run-template": {}}),
    },
    "azure": {
        "vm": (["resource_group", "name"], {"stop": {}, "restart": {}}),
        "vmss": (["resource_group", "name"], _SCALE),
        "chaos-studio": (["resource_group", "name"], {"run-experiment": {}}),
    },
    "gcp": {
        "vm": (["name", "zone"], {"stop": {}, "reset": {}}),
        "mig": (["name"], _SCALE),
    },
}
# The account boundary is mandatory, so a stale login cannot hit another account.
SCOPE = {"aws": ["account_id", "region"], "azure": ["subscription"], "gcp": ["project"]}
CHAOS_STUDIO_API = "2024-01-01"
# An undo can arrive while the cloud is still applying the fault; wait it out.
BUSY = "(?i)in ?progress|conflict|not ready|notready|stopping|preempted|OperationNotAllowed"


def errors(t: dict) -> list[str]:
    table = RESOURCES[t["kind"]]
    res = t.get("resource")
    if res not in table:
        return [f"resource must be one of: {', '.join(table)}"]
    errs = [f"{k} is required" for k in SCOPE[t["kind"]] + table[res][0] if not t.get(k)]
    if t["kind"] == "aws" and t.get("account_id") and not isinstance(t["account_id"], str):
        errs.append("account_id must be quoted, or YAML may drop its leading zeros")
    if t["kind"] == "gcp" and res == "mig" and bool(t.get("zone")) == bool(t.get("region")):
        errs.append("set either zone or region")
    # Values become CLI arguments; one that looks like a flag would change the command.
    errs += [f"{k} must not start with '-'" for k, v in t.items() if isinstance(v, str) and v.startswith("-")]
    return errs


def faults_for(t: dict) -> dict:
    return RESOURCES[t["kind"]].get(t.get("resource"), (None, {}))[1]


def step(*argv, ok_if=None, retry_if=None):
    s = {"argv": [str(a) for a in argv]}
    if retry_if:
        s["retry_if"] = retry_if
    if ok_if:
        s["ok_if"] = ok_if
    return s


def plan(t: dict, fault: dict, query) -> dict:
    """query(argv) runs a read-only command and returns parsed JSON."""
    return {"aws": _aws, "azure": _azure, "gcp": _gcp}[t["kind"]](t, fault, query)


def _need(ok, message):
    if not ok:
        raise RuntimeError(message)


def _aws(t, fault, query):
    base = ["aws", "--region", t["region"], "--output", "json"]
    if t.get("profile"):
        base += ["--profile", t["profile"]]
    who = query([*base, "sts", "get-caller-identity"])
    _need(str(who.get("Account")) == str(t["account_id"]),
          f"the AWS CLI is logged in to account {who.get('Account')}, but this target is in {t['account_id']}")
    res, kind = t["resource"], fault["type"]
    if res == "ec2":
        i = t["instance_id"]
        got = query([*base, "ec2", "describe-instances", "--instance-ids", i])
        state = got["Reservations"][0]["Instances"][0]["State"]["Name"]
        _need(state == "running", f"instance {i} is {state}, not running")
        if kind == "reboot":
            return {"do": [step(*base, "ec2", "reboot-instances", "--instance-ids", i)], "undo": []}
        return {"do": [step(*base, "ec2", "stop-instances", "--instance-ids", i)],
                # An instance cannot be started until it has finished stopping.
                "undo": [step(*base, "ec2", "start-instances", "--instance-ids", i, retry_if="IncorrectInstanceState"),
                         step(*base, "ec2", "wait", "instance-running", "--instance-ids", i)]}
    if res == "ecs":
        where = ["--cluster", t["cluster"], "--service", t["service"]]
        if kind == "stop-task":
            arns = query([*base, "ecs", "list-tasks", "--cluster", t["cluster"], "--service-name", t["service"],
                          "--desired-status", "RUNNING"])["taskArns"]
            _need(arns, f"service {t['service']} has no running tasks")
            return {"do": [step(*base, "ecs", "stop-task", "--cluster", t["cluster"], "--task", arns[0],
                                "--reason", "faultpilot")], "undo": []}
        found = query([*base, "ecs", "describe-services", "--cluster", t["cluster"], "--services", t["service"]])["services"]
        _need(found, f"service {t['service']} not found")
        return {"do": [step(*base, "ecs", "update-service", *where, "--desired-count", fault["size"])],
                "undo": [step(*base, "ecs", "update-service", *where, "--desired-count", found[0]["desiredCount"])]}
    if res == "asg":
        found = query([*base, "autoscaling", "describe-auto-scaling-groups", "--auto-scaling-group-names", t["group"]])["AutoScalingGroups"]
        _need(found, f"auto scaling group {t['group']} not found")
        g = found[0]
        _need(g["MinSize"] <= fault["size"] <= g["MaxSize"],
              f"size {fault['size']} is outside the group's {g['MinSize']}-{g['MaxSize']} range")
        cmd = [*base, "autoscaling", "set-desired-capacity", "--auto-scaling-group-name", t["group"], "--desired-capacity"]
        return {"do": [step(*cmd, fault["size"])], "undo": [step(*cmd, g["DesiredCapacity"])]}
    return {"do": [step(*base, "fis", "start-experiment", "--experiment-template-id", t["template_id"])],
            "capture": {"path": ["experiment", "id"], "as": "{captured}"},
            "undo": [step(*base, "fis", "stop-experiment", "--id", "{captured}",
                          ok_if="not running|cannot be stopped|already|completed|stopped")]}


def _azure(t, fault, query):
    sub = ["--subscription", t["subscription"], "--output", "json"]
    who = ["--resource-group", t["resource_group"], "--name", t["name"]]
    res, kind = t["resource"], fault["type"]
    if res == "vm":
        got = query(["az", "vm", "get-instance-view", *who, *sub])
        states = [s["code"] for s in got["instanceView"]["statuses"]]
        _need("PowerState/running" in states, f"VM {t['name']} is not running ({', '.join(states)})")
        if kind == "restart":
            return {"do": [step("az", "vm", "restart", *who, *sub)], "undo": []}
        return {"do": [step("az", "vm", "stop", *who, *sub)], "undo": [step("az", "vm", "start", *who, *sub, retry_if=BUSY)]}
    if res == "vmss":
        size = query(["az", "vmss", "show", *who, *sub])["sku"]["capacity"]
        cmd = ["az", "vmss", "scale", *who, *sub, "--new-capacity"]
        return {"do": [step(*cmd, fault["size"])], "undo": [step(*cmd, size, retry_if=BUSY)]}
    url = (f"https://management.azure.com/subscriptions/{t['subscription']}/resourceGroups/{t['resource_group']}"
           f"/providers/Microsoft.Chaos/experiments/{t['name']}")
    query(["az", "rest", "--method", "get", "--url", f"{url}?api-version={CHAOS_STUDIO_API}", *sub])

    def post(action, **kw):
        return step("az", "rest", "--method", "post", "--url", f"{url}/{action}?api-version={CHAOS_STUDIO_API}", *sub, **kw)
    return {"do": [post("start")], "undo": [post("cancel", ok_if="not running|no running|already|completed|terminal")]}


def _gcp(t, fault, query):
    common = ["--project", t["project"], "--quiet", "--format=json"]
    kind = fault["type"]
    if t["resource"] == "vm":
        where = [t["name"], "--zone", t["zone"], *common]
        cmd = ["gcloud", "compute", "instances"]
        state = query([*cmd, "describe", *where])["status"]
        _need(state == "RUNNING", f"VM {t['name']} is {state}, not RUNNING")
        if kind == "reset":
            return {"do": [step(*cmd, "reset", *where)], "undo": []}
        return {"do": [step(*cmd, "stop", *where)], "undo": [step(*cmd, "start", *where, retry_if=BUSY)]}
    where = [t["name"], *(["--zone", t["zone"]] if t.get("zone") else ["--region", t["region"]]), *common]
    cmd = ["gcloud", "compute", "instance-groups", "managed"]
    size = query([*cmd, "describe", *where])["targetSize"]
    return {"do": [step(*cmd, "resize", *where, "--size", fault["size"])],
            "undo": [step(*cmd, "resize", *where, "--size", size)]}
