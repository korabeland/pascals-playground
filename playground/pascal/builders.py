"""Frozen builder choices for the Playground Hermes route."""

from copy import deepcopy
from dataclasses import dataclass

from ..contracts import digest


@dataclass(frozen=True)
class BuilderIdentity:
    key: str
    model: str
    provider: str
    thinking: bool


BUILDER_IDENTITIES = {
    "pascal-35b": BuilderIdentity("pascal-35b", "qwen3.6-35b-a3b", "custom", True),
    "dflash2-27b": BuilderIdentity(
        "dflash2-27b", "qwen3.8:27b-dflash2-nvfp4-64k", "custom", True
    ),
}


class SelectedBuilderProfile:
    """A verified Playground profile view with one approved builder model."""

    def __init__(self, profile, identity):
        model_config = profile.config["model"]
        if (
            identity.provider != model_config["provider"]
            or identity.thinking != model_config["thinking"]
            or (identity.key == "pascal-35b" and identity.model != model_config["default"])
        ):
            raise ValueError("builder identity differs from the frozen Playground profile")
        self.profile = profile
        self.identity = identity
        self.root = profile.root
        self.config = deepcopy(profile.config)
        self.config["model"]["default"] = identity.model
        self.hash = (
            profile.hash
            if identity.key == "pascal-35b"
            else digest({"profile": profile.hash, "builder": identity.__dict__})
        )
        self._expected_config = deepcopy(self.config)
        self._expected_hash = self.hash

    def verify(self):
        self.profile.verify()
        if self.config != self._expected_config or self.hash != self._expected_hash:
            raise ValueError("selected builder identity changed")


def select_builder_profile(profile, builder):
    """Select a frozen builder identity without modifying the profile on disk."""
    try:
        identity = BUILDER_IDENTITIES[builder]
    except (KeyError, TypeError) as exc:
        raise ValueError("unsupported Playground builder identity") from exc
    profile.verify()
    return SelectedBuilderProfile(profile, identity)
