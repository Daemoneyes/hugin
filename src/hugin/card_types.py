"""Declarative card types: one spec per playbook, loaded from card_types.toml."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from hugin.config import resolve_config_file

# Type of any card whose playbook no spec names.
FALLBACK_CARD_TYPE = "FEAT"
_UNRESTRICTED_POLICY = "full"
_DEFAULT_PRESET = "standard"


@dataclass(frozen=True, slots=True)
class CardTypeSpec:
    name: str
    playbook: str
    label: str
    preset: str
    isolation: str
    tool_policy: str
    # Tool allow-list of the policy; empty means unrestricted.
    tools: tuple[str, ...]
    hold_in_review: bool
    allow_spawn_children: bool
    auto_review_eligible: bool
    ui_template: str


@cache
def _parse(path: Path) -> dict[str, CardTypeSpec]:
    """Specs keyed by playbook, in file order."""
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    policies = {name: tuple(str(t) for t in tools) for name, tools in raw["tool_policies"].items()}
    specs: dict[str, CardTypeSpec] = {}
    for name, body in raw["card_types"].items():
        policy = str(body["tool_policy"])
        if policy not in policies:
            raise ValueError(f"card type {name}: unknown tool_policy {policy!r}")
        # An empty allow-list on a restricted policy would silently grant every tool.
        if bool(policies[policy]) == (policy == _UNRESTRICTED_POLICY):
            raise ValueError(f"tool_policy {policy!r}: only {_UNRESTRICTED_POLICY!r} is unrestricted (empty)")
        flags = {k: body[k] for k in ("hold_in_review", "allow_spawn_children", "auto_review_eligible")}
        if not all(isinstance(v, bool) for v in flags.values()):
            raise ValueError(f"card type {name}: {', '.join(flags)} must be booleans")
        spec = CardTypeSpec(
            name=name,
            playbook=str(body["playbook"]),
            label=str(body["label"]),
            preset=str(body.get("preset", _DEFAULT_PRESET)),
            isolation=str(body["isolation"]),
            tool_policy=policy,
            tools=policies[policy],
            ui_template=str(body["ui_template"]),
            **flags,
        )
        if spec.playbook in specs:
            raise ValueError(f"card types {specs[spec.playbook].name} and {name} share {spec.playbook}")
        specs[spec.playbook] = spec
    if not any(s.name == FALLBACK_CARD_TYPE for s in specs.values()):
        raise ValueError(f"card_types.toml must define {FALLBACK_CARD_TYPE}")
    return specs


def load_card_types(config_dir: Path | None = None) -> dict[str, CardTypeSpec]:
    path = resolve_config_file("card_types.toml", config_dir)
    if path is None:
        raise FileNotFoundError("card_types.toml not found in the config directories")
    return _parse(path)


def card_type_for(
    playbook: str, config_dir: Path | None = None, *, review_playbook: str | None = None
) -> CardTypeSpec:
    """Spec of a playbook. A configured `[review].playbook` without its own spec is a REVIEW card."""
    specs = load_card_types(config_dir)
    spec = specs.get(playbook)
    if spec is not None:
        return spec
    wanted = "REVIEW" if playbook == review_playbook else FALLBACK_CARD_TYPE
    return next(s for s in specs.values() if s.name == wanted)
