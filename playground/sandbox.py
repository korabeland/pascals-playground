"""A deliberately small build tool surface, confined by macOS Seatbelt.

No shell, arbitrary executable, package installer, research fetcher or evaluator
is exposed. A frozen optional shelf permits reads only; browser execution is checker-owned.
"""

from __future__ import annotations

import json
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .contracts import Tool

MAX_BYTES = 65536
MAX_OUTPUT_BYTES = 6 * MAX_BYTES + 1024
HELPER = r"""
import json, pathlib, resource, sys
resource.setrlimit(resource.RLIMIT_FSIZE, (1048576, 1048576))
resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
operation, name, content = json.load(sys.stdin)
p = pathlib.Path(name)
if operation == 'write':
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    print(json.dumps({'written_bytes': len(content.encode())}))
elif operation == 'read':
    with p.open('rb') as f:
        data = f.read(65537)
    if len(data) > 65536:
        raise ValueError('read exceeds tool byte cap')
    print(json.dumps({'content': data.decode()}))
elif operation == 'list':
    print(json.dumps({'names': sorted(x.name for x in p.iterdir())[:256]}))
else:
    raise ValueError('unsupported operation')
"""


def runtime_executable() -> Path:
    # Framework installations expose a launcher that re-execs this binary.
    # Use the actual runtime so the sandbox needs no launcher/fork exception.
    framework = Path(sys.base_prefix).resolve() / "Resources/Python.app/Contents/MacOS/Python"
    return framework if framework.is_file() else Path(sys.executable).resolve()


def policy(workspace: Path, executable: Path, shelf: Path | None = None) -> str:
    workspace, executable = workspace.resolve(), executable.resolve()
    # No user home, configuration directory, records or repository is readable.
    runtime = {
        Path("/System"),
        Path("/usr/lib"),
        Path("/usr/share"),
        Path(sys.base_prefix).resolve() / "lib",
        Path(sys.base_prefix).resolve() / "Python",
    }  # Framework builds' shared runtime.
    reads = " ".join(f"(subpath {json.dumps(str(p))})" for p in sorted(runtime))
    shelf_read = f"(subpath {json.dumps(str(shelf))})" if shelf else ""
    return f"""(version 1)
(deny default)
(allow process-exec (literal {json.dumps(str(executable))}))
(allow sysctl-read)
(allow file-read* {reads} (literal "/") (literal {json.dumps(str(executable))})
    (subpath {json.dumps(str(workspace))}) {shelf_read} (literal "/dev/null") (literal "/dev/urandom"))
(allow file-write* (subpath {json.dumps(str(workspace))}) (literal "/dev/null"))
(deny network*)
"""


class FileTools:
    """Only data file operations run in the sandbox. Calls are polled by the guard."""

    def __init__(self, workspace: Path, shelf=None):
        workspace = Path(workspace)
        if workspace.is_symlink():
            raise ValueError("workspace itself must not be a symlink")
        self.workspace = Path(workspace).resolve()
        repository = Path(__file__).resolve().parents[1]
        if self.workspace.is_relative_to(repository):
            raise ValueError("tool workspace must be outside the repository")
        if self.workspace.exists() and any(self.workspace.iterdir()):
            raise ValueError("each attempt requires a new, empty tool workspace")
        self.workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.shelf = shelf
        if shelf is not None:
            shelf.verify()
            if shelf.root.is_relative_to(self.workspace):
                raise ValueError("shelf must be outside writable attempts")
        self.process = None
        self.output = None
        self._ready = False
        self._executable = runtime_executable()
        self._policy = policy(self.workspace, self._executable, shelf.root if shelf else None)

    def setup(self):
        if self._ready:
            return True
        if sys.platform != "darwin" or shutil.which("sandbox-exec") != "/usr/bin/sandbox-exec":
            return False
        try:
            result = subprocess.run(
                self._command("print('sandbox-ready')"),
                cwd=self.workspace,
                env=self._environment(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
            )
            self._ready = result.returncode == 0 and result.stdout == b"sandbox-ready\n"
        except (OSError, subprocess.TimeoutExpired):
            return False
        return self._ready

    def _command(self, source):
        return [
            "/usr/bin/sandbox-exec",
            "-p",
            self._policy,
            str(self._executable),
            "-I",
            "-S",
            "-c",
            source,
        ]

    def _environment(self):
        return {
            "HOME": str(self.workspace),
            "TMPDIR": str(self.workspace),
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
        }

    def begin(self, tool: Tool):
        if not self.setup():
            raise RuntimeError("macOS sandbox-exec unavailable; refusing unsandboxed tools")
        if self.process is not None and self.process.poll() is None:
            raise RuntimeError("one owned tool at a time")
        if tool.operation not in ("read", "write", "list"):
            raise ValueError("only isolated file tools are available in P1")
        if Path(tool.path).is_absolute():
            raise ValueError("tool paths must be relative to the attempt workspace")
        if self.shelf is not None:
            self.shelf.verify()
        parts = Path(tool.path).parts
        shelf_access = bool(parts and parts[0] == ".shelf")
        if shelf_access:
            if self.shelf is None or tool.operation not in ("read", "list"):
                raise ValueError("shelf is read-only")
            base = self.shelf.root
            path = base.joinpath(*parts[1:]).resolve()
        else:
            base = self.workspace
            path = (base / tool.path).resolve()
        if not path.is_relative_to(base):
            raise ValueError("tool path escapes workspace")
        if len(tool.content.encode()) > MAX_BYTES:
            raise ValueError("tool content exceeds byte cap")
        self.workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.output = tempfile.TemporaryFile()
        # Never inherit credentials, proxies, plugin configuration or Python paths.
        self.process = subprocess.Popen(
            self._command(HELPER),
            cwd=self.workspace,
            env=self._environment(),
            stdin=subprocess.PIPE,
            stdout=self.output,
            stderr=self.output,
        )
        payload = json.dumps([tool.operation, str(path), tool.content]).encode()
        self.process.stdin.write(payload)
        self.process.stdin.close()
        return {
            "owned_pid": self.process.pid,
            "policy": "macos-seatbelt-deny-network",
            "policy_hash": hashlib.sha256(self._policy.encode()).hexdigest(),
        }

    def poll(self):
        if self.process.poll() is None:
            return None
        self.output.seek(0)
        output = self.output.read(MAX_OUTPUT_BYTES + 1)
        self.output.close()
        if self.process.returncode or len(output) > MAX_OUTPUT_BYTES:
            raise RuntimeError("sandboxed tool failed: " + output[:512].decode(errors="replace"))
        return json.loads(output)

    def cancel(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=1)
        if self.output is not None and not self.output.closed:
            self.output.close()
        return True
