"""An explicit, frozen profile, created without discovering a Hermes home.

config.yaml uses the JSON subset of YAML. This adapter owns its interpretation;
it does not invoke Hermes or assume Hermes enforces these settings.
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
from pathlib import Path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def plain_path(path):
    path = Path(os.path.abspath(path))
    for component in (path, *path.parents):
        if component.is_symlink():
            raise ValueError("symlink in profile path")
    return path


class Profile:
    def __init__(self, root):
        self.root = plain_path(root)
        lock = json.loads(plain_path(self.root / "frozen.json").read_text())
        if lock.get("schema") != 1 or set(lock) != {"schema", "files", "skills"}:
            raise ValueError("invalid frozen profile manifest")
        expected = {"config.yaml", "SOUL.md", "skills/playground-safety/SKILL.md"}
        if set(lock["files"]) != expected:
            raise ValueError("unexpected profile inputs")
        if lock["skills"] != [
            {
                "name": "playground-safety",
                "path": "skills/playground-safety/SKILL.md",
                "sha256": lock["files"]["skills/playground-safety/SKILL.md"],
            }
        ]:
            raise ValueError("invalid skill freeze")
        self.lock = lock
        self.hash = digest(
            json.dumps(lock, sort_keys=True, separators=(",", ":")).encode()
        )
        self.verify()
        self.config = json.loads((self.root / "config.yaml").read_text())
        if (
            self.config["stage"] != "mock-only"
            or self.config["daytime_inference"] is not False
            or self.config["toolsets"]
            or self.config["mcp_servers"]
            or self.config["fallback_providers"]
            or self.config["memory"]
            != {"memory_enabled": False, "user_profile_enabled": False}
            or self.config["tool_gib"] not in (1, 2, 3)
        ):
            raise ValueError("unsafe staged profile")

    def verify(self):
        actual = set()
        for path in self.root.rglob("*"):
            plain_path(path)
            if path.is_file():
                actual.add(path.relative_to(self.root).as_posix())
        if actual != set(self.lock["files"]) | {"frozen.json"}:
            raise ValueError("profile contains unapproved state")
        current_lock = json.loads((self.root / "frozen.json").read_text())
        if current_lock != self.lock:
            raise ValueError("profile freeze changed")
        for relative, expected in self.lock["files"].items():
            if digest((self.root / relative).read_bytes()) != expected:
                raise ValueError("frozen profile drift")

    def stage(self, destination):
        """Create a new profile only. Never clone, merge or reuse an existing home."""
        self.verify()
        destination = plain_path(destination)
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        forbidden = (real_home / ".hermes", Path(__file__).resolve().parents[2])
        if any(destination == p or p in destination.parents for p in forbidden):
            raise ValueError(
                "profile must be staged outside the repository and live Hermes home"
            )
        destination.mkdir(mode=0o700)  # Parent is explicit; existing destinations fail.
        try:
            for relative in (*self.lock["files"], "frozen.json"):
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with target.open("xb") as output:
                    output.write((self.root / relative).read_bytes())
                target.chmod(0o400)
            staged = Profile(destination)
            for folder in sorted(destination.rglob("*"), reverse=True):
                if folder.is_dir():
                    folder.chmod(0o500)
            destination.chmod(0o500)
            return staged
        except BaseException:
            # Leave a failed private staging directory for explicit operator cleanup.
            # Never recursively delete a caller-supplied location.
            raise

    def request(self, prompt, cap):
        self.verify()
        if not isinstance(prompt, str) or len(prompt.encode()) > 65536:
            raise ValueError("request exceeds bounded prompt size")
        if type(cap) is not int or not 0 < cap <= self.config["model"]["reply_tokens"]:
            raise ValueError("invalid reply cap")
        soul = (self.root / "SOUL.md").read_text()
        skill = (self.root / "skills/playground-safety/SKILL.md").read_text()
        return {
            "model": self.config["model"]["default"],
            "messages": [
                {"role": "system", "content": soul + "\n" + skill},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": cap,
            "stream": False,
            "options": {"num_ctx": self.config["model"]["context_length"]},
            "think": self.config["model"]["thinking"],
        }
