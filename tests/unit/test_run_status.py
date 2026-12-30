"""./run.sh status when nobody answers on the panel's port: one line that says what to do, not a traceback."""
import os
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not (shutil.which("docker") or shutil.which("podman")), reason="run.sh needs a container CLI")


def closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_status_says_what_to_do_when_the_control_plane_does_not_answer():
    port = closed_port()
    env = {**os.environ, "PANEL_PORT": str(port)}
    proc = subprocess.run([str(ROOT / "run.sh"), "status"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 1
    assert "Traceback" not in proc.stdout + proc.stderr
    assert f"The control plane does not answer at http://localhost:{port}." in proc.stderr
    assert "./run.sh up" in proc.stderr and "tools/after-sleep.sh" in proc.stderr
    assert proc.stdout == ""
