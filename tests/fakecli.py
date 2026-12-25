"""A stand-in for vendor CLIs: one resource with a status and a size."""

import json
import os
import re
import sys

path = os.environ["FAKE_STATE"]
state = json.load(open(path))
argv = [TOOL, *sys.argv[1:]]  # noqa: F821 (set by the wrapper in conftest.py)
line = " ".join(argv)
state["calls"].append(argv)
out, err = {}, None


def up():
    return state.get("up", True)


if state.get("fail") and re.search(state["fail"], line):
    err = "simulated failure"
elif "docker inspect" in line:
    out = [{"State": {"Status": "running" if up() else "exited"}, "HostConfig": {}}]
elif "docker ps" in line:
    print("abc123")
    out = None
elif re.search(r"docker (pause|stop|kill)|az vm stop|instances stop|fis start-experiment|/start\?", line):
    state["up"] = False
    out = {"experiment": {"id": "EXP42"}}
elif re.search(r"docker (unpause|start)|az vm start|instances start|fis stop-experiment|/cancel\?", line):
    state["up"] = True
elif "get-caller-identity" in line:
    out = {"Account": state.get("account", "111122223333")}
elif "vm get-instance-view" in line:
    out = {"instanceView": {"statuses": [{"code": "PowerState/running" if up() else "PowerState/stopped"}]}}
elif "instances describe" in line:
    out = {"status": "RUNNING" if up() else "TERMINATED"}
elif "vmss show" in line:
    out = {"sku": {"capacity": state["size"]}}
elif "managed describe" in line:
    out = {"targetSize": state["size"]}
elif "get deployment/" in line:
    out = {"spec": {"replicas": state["size"]}}
elif "get pods" in line:
    out = {"items": state["pods"]}
elif m := re.search(r"(?:--new-capacity |--size |--replicas=)(\d+)", line):
    state["size"] = int(m[1])

json.dump(state, open(path, "w"))
if err:
    sys.exit(err)
if out is not None:
    print(json.dumps(out))
