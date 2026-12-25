"""Cloud adapters against the vendors' real CLIs and local mock APIs.

AWS: real `aws` against moto. GCP: real `gcloud` against a mock Compute API.
Azure: the real `az` parser only, as there is no local mock for Resource Manager.
Each part is skipped when its CLI is not installed. Nothing here can reach a
real account: credentials are fake and endpoints are on 127.0.0.1.
"""

import json
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from faultpilot import clouds
from faultpilot.faults import Injector, query

boto3 = pytest.importorskip("boto3") if shutil.which("aws") else None
AWS = {"kind": "aws", "account_id": "123456789012", "region": "us-east-1"}


def cycle(tmp_path, target, fault):
    """prepare, inject, then hand back control before undo."""
    inj = Injector({"t": target}, None, tmp_path)
    fault = {"target": "t", **fault}
    inj.inject(fault, inj.prepare(fault))
    return inj


@pytest.fixture
def aws(monkeypatch):
    if not shutil.which("aws"):
        pytest.skip("aws CLI not installed")
    server = pytest.importorskip("moto.server")
    s = server.ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    s.start()
    url = "http://%s:%d" % s.get_host_and_port()
    for k, v in {"AWS_ENDPOINT_URL": url, "AWS_ACCESS_KEY_ID": "fake", "AWS_SECRET_ACCESS_KEY": "fake",
                 "AWS_CONFIG_FILE": "/dev/null", "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
                 "NO_PROXY": "127.0.0.1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    yield lambda svc: boto3.client(svc, region_name="us-east-1", endpoint_url=url)
    s.stop()


def test_aws_ec2_stop_and_start(aws, tmp_path):
    ec2 = aws("ec2")
    ami = ec2.describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
    i = ec2.run_instances(ImageId=ami, MinCount=1, MaxCount=1)["Instances"][0]["InstanceId"]

    def state():
        return ec2.describe_instances(InstanceIds=[i])["Reservations"][0]["Instances"][0]["State"]["Name"]
    inj = cycle(tmp_path, {**AWS, "resource": "ec2", "instance_id": i}, {"type": "stop"})
    assert state() in ("stopping", "stopped")
    inj.undo()
    assert state() == "running"


def test_aws_ecs_scale(aws, tmp_path):
    ecs = aws("ecs")
    ecs.create_cluster(clusterName="c")
    ecs.register_task_definition(family="f", containerDefinitions=[{"name": "n", "image": "i", "memory": 64}])
    ecs.create_service(cluster="c", serviceName="s", taskDefinition="f", desiredCount=3)

    def count():
        return ecs.describe_services(cluster="c", services=["s"])["services"][0]["desiredCount"]
    inj = cycle(tmp_path, {**AWS, "resource": "ecs", "cluster": "c", "service": "s"}, {"type": "scale", "size": 1})
    assert count() == 1
    inj.undo()
    assert count() == 3


def test_aws_asg_scale_respects_bounds(aws, tmp_path):
    asg, ec2 = aws("autoscaling"), aws("ec2")
    ami = ec2.describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
    asg.create_launch_configuration(LaunchConfigurationName="lc", ImageId=ami, InstanceType="t3.micro")
    asg.create_auto_scaling_group(AutoScalingGroupName="g", LaunchConfigurationName="lc", MinSize=1, MaxSize=4,
                                  DesiredCapacity=3, AvailabilityZones=["us-east-1a"])
    t = {**AWS, "resource": "asg", "group": "g"}

    def size():
        return asg.describe_auto_scaling_groups()["AutoScalingGroups"][0]["DesiredCapacity"]
    with pytest.raises(RuntimeError, match="outside the group's 1-4 range"):
        cycle(tmp_path, t, {"type": "scale", "size": 0})
    inj = cycle(tmp_path, t, {"type": "scale", "size": 1})
    assert size() == 1
    inj.undo()
    assert size() == 3


def test_aws_wrong_account(aws, tmp_path):
    with pytest.raises(RuntimeError, match="logged in to account 123456789012"):
        cycle(tmp_path, {**AWS, "account_id": "000000000001", "resource": "ec2", "instance_id": "i-1"}, {"type": "stop"})


def test_aws_fis_arguments(aws):
    # moto has no FIS, so only check that the CLI accepts the arguments and sends the request.
    t = {**AWS, "resource": "fis", "template_id": "EXT1"}
    p = clouds.plan(t, {"type": "run-template"}, query)
    for s in p["do"] + p["undo"]:
        r = subprocess.run([*s["argv"], "--debug"], capture_output=True, text=True)
        assert "Making request for OperationModel" in r.stderr, r.stderr[-500:]


@pytest.fixture
def gcp(monkeypatch, tmp_path):
    if not shutil.which("gcloud"):
        pytest.skip("gcloud not installed")
    vm, mig, calls = {"status": "RUNNING"}, {"targetSize": 4}, []

    class H(BaseHTTPRequestHandler):
        def go(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            calls.append((self.command, self.path))
            base = f"http://127.0.0.1:{self.server.server_address[1]}/compute/v1/projects/p-123456"
            where = f"{base}/zones/us-central1-a"
            if self.command == "GET" and "/operations/" not in self.path:
                out = ({"kind": "compute#instance", "name": "vm1", "zone": where, "selfLink": f"{where}/instances/vm1",
                        "networkInterfaces": [{"networkIP": "10.0.0.2"}], **vm}
                       if "/instances/" in self.path else
                       {"kind": "compute#instanceGroupManager", "name": "g", "zone": where,
                        "selfLink": f"{where}/instanceGroupManagers/g", **mig})
            else:
                if self.path.split("?")[0].endswith("/stop"):
                    vm["status"] = "TERMINATED"
                if self.path.split("?")[0].endswith("/start"):
                    vm["status"] = "RUNNING"
                if m := re.search(r"[?&]size=(\d+)", self.path):
                    mig["targetSize"] = int(m[1])
                link = f"{where}/instanceGroupManagers/g" if "GroupManagers" in self.path else f"{where}/instances/vm1"
                out = {"kind": "compute#operation", "name": "op", "status": "DONE", "progress": 100, "zone": where,
                       "selfLink": f"{where}/operations/op", "targetLink": link, "operationType": "x"}
            data = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        do_GET = do_POST = go

        def log_message(self, *a):
            pass
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    for k in ("CLOUDSDK_PROXY_TYPE", "CLOUDSDK_PROXY_ADDRESS", "CLOUDSDK_PROXY_PORT", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path / "gcloud"))
    monkeypatch.setenv("CLOUDSDK_AUTH_ACCESS_TOKEN", "fake")
    monkeypatch.setenv("CLOUDSDK_CORE_DISABLE_USAGE_REPORTING", "true")
    monkeypatch.setenv("CLOUDSDK_API_ENDPOINT_OVERRIDES_COMPUTE", f"http://127.0.0.1:{s.server_address[1]}/compute/v1/")
    yield vm, mig, calls
    s.shutdown()


GCP = {"kind": "gcp", "project": "p-123456", "zone": "us-central1-a"}


def test_gcp_vm_stop_and_start(gcp, tmp_path):
    vm, _, calls = gcp
    inj = cycle(tmp_path / "w", {**GCP, "resource": "vm", "name": "vm1"}, {"type": "stop"})
    assert vm["status"] == "TERMINATED"
    inj.undo()
    assert vm["status"] == "RUNNING"
    assert all("/projects/p-123456/" in path for _, path in calls)


def test_gcp_group_scale(gcp, tmp_path):
    _, mig, _ = gcp
    inj = cycle(tmp_path / "w", {**GCP, "resource": "mig", "name": "g"}, {"type": "scale", "size": 1})
    assert mig["targetSize"] == 1
    inj.undo()
    assert mig["targetSize"] == 4


@pytest.mark.parametrize("resource, fault", [
    ("vm", {"type": "stop"}), ("vm", {"type": "restart"}), ("vmss", {"type": "scale", "size": 1}),
    ("chaos-studio", {"type": "run-experiment"})])
def test_azure_arguments(monkeypatch, tmp_path, resource, fault):
    """Logged out on purpose: az checks arguments first, then asks for a login."""
    if not shutil.which("az"):
        pytest.skip("az not installed")
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AZURE_CORE_COLLECT_TELEMETRY", "no")
    seen = []

    def fake_query(argv):
        seen.append(argv)
        return {"instanceView": {"statuses": [{"code": "PowerState/running"}]}, "sku": {"capacity": 3}}
    sub = "00000000-0000-0000-0000-000000000000"
    p = clouds.plan({"kind": "azure", "subscription": sub, "resource_group": "rg", "name": "n", "resource": resource},
                    fault, fake_query)
    for argv in seen + [s["argv"] for s in p["do"] + p["undo"]]:
        r = subprocess.run(argv, capture_output=True, text=True)
        assert "az login" in r.stderr, r.stderr
