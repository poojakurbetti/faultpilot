import copy
import json
import os
import sys
from pathlib import Path

import pytest

from faultpilot.config import Config

BASE = {
    "name": "t", "load": {"base_url": "http://127.0.0.1:1", "requests": [{"path": "/"}]},
    "targets": {"db": {"kind": "proxy", "listen": "127.0.0.1:0", "upstream": "127.0.0.1:1"}},
}


@pytest.fixture
def raw():
    return copy.deepcopy(BASE)


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.delenv("FAULTPILOT_ENV", raising=False)
    return lambda raw, env=None: Config(raw, tmp_path, env)


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    """Put stateful stand-ins for docker, kubectl, az, gcloud and aws first on PATH."""
    bin_dir, state = tmp_path / "bin", tmp_path / "state.json"
    bin_dir.mkdir()
    for tool in ("docker", "kubectl", "az", "gcloud", "aws"):
        f = bin_dir / tool
        f.write_text(f"#!{sys.executable}\nimport runpy\n"
                     f"runpy.run_path({str(Path(__file__).with_name('fakecli.py'))!r}, "
                     f"init_globals={{'TOOL': {tool!r}}}, run_name='__main__')\n")
        f.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_STATE", str(state))

    class State:
        def read(self):
            return json.loads(state.read_text())

        def write(self, **kw):
            state.write_text(json.dumps({"calls": [], "fail": None, **kw}))
    s = State()
    s.write()
    return s
