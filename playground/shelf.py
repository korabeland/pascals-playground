"""The approved immutable page resources and compact instruction shelf."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .pascal.profile import plain_path

ROOT = Path(__file__).with_name("shelf")
MANIFEST_SHA256 = "8418c0097fa43cda1d3497b81708442a9eccaae8b594ad266196813553092887"
SKILLS = (
    "threejs",
    "agent-browser",
    "writing-plans",
    "web-research",
    "grounded-citations",
    "last30days",
    "creative-ideation",
    "playground-safety",
)
THREE_HASHES = {
    "three/three.module.min.js": "e2b5ee6bccd38fd6d8a2428546b83c5f2426d84b152ef82be8055556e3b40eb6",
    "three/three.core.min.js": "61ba0df005b05991361d040d8ff670e1aadfd0ce7aeebd1fdb0725957a8957de",
}


class Shelf:
    def __init__(self, root=ROOT):
        self.root = plain_path(root)
        manifest = (self.root / "manifest.json").read_bytes()
        if hashlib.sha256(manifest).hexdigest() != MANIFEST_SHA256:
            raise ValueError("unapproved shelf manifest")
        self.lock = json.loads(manifest)
        if self.lock["schema"] != 1 or self.lock["three_version"] != "0.180.0":
            raise ValueError("unapproved shelf version")
        if set(self.lock["skills"]) != set(SKILLS):
            raise ValueError("unapproved skills")
        for name in SKILLS:
            if self.lock["skills"][name]["path"] != f"skills/{name}/SKILL.md":
                raise ValueError("unapproved skill path")
        if any(self.lock["files"].get(p) != h for p, h in THREE_HASHES.items()):
            raise ValueError("unapproved Three.js identity")
        self.verify()

    def verify(self):
        if json.loads((self.root / "manifest.json").read_text()) != self.lock:
            raise ValueError("shelf manifest drift")
        actual = set()
        for p in self.root.rglob("*"):
            plain_path(p)
            if p.is_file():
                actual.add(p.relative_to(self.root).as_posix())
        if actual != set(self.lock["files"]) | {"manifest.json"}:
            raise ValueError("unexpected shelf file")
        for name, expected in self.lock["files"].items():
            p = plain_path(self.root / name)
            if not p.is_relative_to(self.root) or hashlib.sha256(p.read_bytes()).hexdigest() != expected:
                raise ValueError("frozen shelf drift")

    def instructions(self):
        self.verify()
        return "\n\n".join((self.root / f"skills/{n}/SKILL.md").read_text() for n in SKILLS)

    def hashes(self):
        self.verify()
        return tuple((n, self.lock["files"][f"skills/{n}/SKILL.md"]) for n in SKILLS)
