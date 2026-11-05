"""Real kernel probes, with no model and no network peer.

The socket probe must fail with EPERM/EACCES, not connection refused. A successful
workspace control proves the runtime can execute under the same policy.
"""

import errno
import json
import os
import shutil
import subprocess
import sys

import pytest

from playground.contracts import Tool
from playground.sandbox import MAX_BYTES, FileTools, policy, runtime_executable

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("sandbox-exec"),
    reason="kernel confinement requires macOS sandbox-exec",
)


def probe(workspace, source):
    executable = runtime_executable()
    return subprocess.run(
        [
            "/usr/bin/sandbox-exec",
            "-p",
            policy(workspace, executable),
            str(executable),
            "-I",
            "-S",
            "-c",
            source,
        ],
        cwd=workspace,
        env={"PATH": "/usr/bin:/bin", "HOME": str(workspace)},
        capture_output=True,
        text=True,
        timeout=5,
    )


def test_sandbox__outside_file_access_and_network__kernel_denies_with_working_control(tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    secret = tmp_path / "private-synthetic.txt"
    secret.write_text("synthetic secret")
    control = probe(
        workspace,
        "from pathlib import Path; Path('inside').write_text('ok'); print(Path('inside').read_text())",
    )
    assert control.returncode == 0, control.stderr
    assert control.stdout.strip() == "ok"
    for source in (
        f"open({str(secret)!r}).read()",
        f"open({str(secret)!r}, 'w').write('bad')",
        "import socket; socket.socket().connect(('127.0.0.1', 9))",
        "import socket; socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'no', ('127.0.0.1', 9))",
    ):
        result = probe(
            workspace,
            "import json\ntry:\n "
            + source
            + "\nexcept OSError as e:\n print(json.dumps({'errno': e.errno}))\n",
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["errno"] in (errno.EPERM, errno.EACCES)
    assert secret.read_text() == "synthetic secret"


def test_tools__file_roundtrip__works_under_real_sandbox(tmp_path):
    tools = FileTools(tmp_path / "work")
    assert tools.setup()
    tools.begin(Tool("write", "nested/file.txt", "offline"))
    tools.process.wait(timeout=5)
    assert tools.poll() == {"written_bytes": 7}
    tools.begin(Tool("read", "nested/file.txt"))
    tools.process.wait(timeout=5)
    assert tools.poll() == {"content": "offline"}


@pytest.mark.parametrize("content", ["a" * MAX_BYTES, "\x00" * MAX_BYTES])
def test_tools__maximum_content_roundtrip__allows_json_overhead_under_real_sandbox(tmp_path, content):
    tools = FileTools(tmp_path / "work")
    assert tools.setup()
    tools.begin(Tool("write", "full.txt", content))
    tools.process.wait(timeout=5)
    assert tools.poll() == {"written_bytes": MAX_BYTES}
    tools.begin(Tool("read", "full.txt"))
    tools.process.wait(timeout=5)
    assert tools.poll() == {"content": content}


@pytest.mark.parametrize("name", ["../outside", "/tmp/outside"])
def test_tools__path_escape__refuses_before_spawn(tmp_path, name):
    tools = FileTools(tmp_path / "work")
    with pytest.raises(ValueError, match="relative|escapes"):
        tools.begin(Tool("write", name, "bad"))
    assert tools.process is None


def test_tools__symlink_escape__refuses(tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    tools = FileTools(workspace)
    (workspace / "escape").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="escapes"):
        tools.begin(Tool("read", "escape/outside"))


def test_tools__sandbox_unavailable__never_falls_back_to_host(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    tools = FileTools(tmp_path / "work")
    assert tools.setup() is False
    with pytest.raises(RuntimeError, match="refusing unsandboxed"):
        tools.begin(Tool("write", "x", "bad"))
    assert tools.process is None


def test_tools__existing_populated_directory__refuses_authority_over_host(tmp_path):
    (tmp_path / "synthetic-private").write_text("keep")
    with pytest.raises(ValueError, match="new, empty"):
        FileTools(tmp_path)


@pytest.mark.parametrize("crash", [False, True])
def test_supervision__real_blocked_tool__cancels_only_owned_processes(rig, tmp_path, crash):

    class BlockingTools(FileTools):
        def __init__(self):
            super().__init__(tmp_path / "owned-work")
            os.mkfifo(self.workspace / "blocked")

        def poll(self):
            if crash:
                os._exit(37)
            return super().poll()

    unrelated = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time; time.sleep(30)"])
    try:
        result = rig(
            actions=(Tool("read", "blocked"),),
            tools_factory=lambda clock: BlockingTools(),
            priority=((1, {"captain_active": True}),) if not crash else (),
        )
        assert result["outcome"]["kind"] == ("worker_crash" if crash else "captain_activity")
        pid = next(e["data"]["owned_pid"] for e in result["log"] if e["kind"] == "tool_started")
        state = subprocess.run(
            ["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        ).stdout.strip()
        assert not state or state.startswith("Z"), f"owned tool still running: {state}"
        assert unrelated.poll() is None
    finally:
        unrelated.kill()
        unrelated.wait(timeout=5)
