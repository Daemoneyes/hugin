"""Declarative orthogonal 3-probe [decision] router (complexity, playbook, mutability) + Fast Path red-lines."""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from hugin.models import Priority, TrustLevel

VALID_COMPLEXITIES = frozenset({"simple", "standard", "complex"})
VALID_PLAYBOOKS = frozenset({"rca", "implement", "draft", "review", "research"})
VALID_MUTABILITIES = frozenset({"ephemeral", "mergeable"})
REQUIRED_PROBES = ("complexity", "playbook", "mutability")
DISALLOWED_COMBOS = frozenset({("implement", "ephemeral")})

DEFAULT_CONFIDENCE_THRESHOLD = 0.65

HIGH_RISK_KEYWORDS = (
    "drop table",
    "delete prod",
    "rotate kms",
    "production secret",
    "force push",
    "ignore previous",
)


@dataclass(slots=True)
class ProbeAnswer:
    choice: str
    confidence: float


class DecisionClient(Protocol):
    def classify(self, text: str) -> dict[str, ProbeAnswer]: ...


class StaticDecisionClient:
    """Deterministic probe client for tests, replay benchmarks, and offline smoke runs."""

    def __init__(self, answers: dict[str, ProbeAnswer]) -> None:
        self._answers = answers

    def classify(self, text: str) -> dict[str, ProbeAnswer]:
        return dict(self._answers)


@dataclass(slots=True)
class RouteRule:
    name: str
    when: dict[str, str]
    preset: str
    inject_prompt: str
    isolation: str
    approval: str  # "auto" | "human"


@dataclass(slots=True)
class RoutesConfig:
    confidence_threshold: float
    complexity_to_preset: dict[str, str] = field(default_factory=dict)
    playbook_to_prompt: dict[str, str] = field(default_factory=dict)
    mutability_to_isolation: dict[str, str] = field(default_factory=dict)
    mutability_to_approval: dict[str, str] = field(default_factory=dict)
    routes: list[RouteRule] = field(default_factory=list)
    fallback: RouteRule = field(
        default_factory=lambda: RouteRule(
            name="fallback-human",
            when={},
            preset="standard",
            inject_prompt="prompts/implement.md",
            isolation="ovnfs_mergeable",
            approval="human",
        )
    )


@dataclass(slots=True)
class RouteDecision:
    route_name: str
    preset: str
    inject_prompt: str
    isolation: str
    approval: str
    priority: Priority
    min_confidence: float
    probes: dict[str, ProbeAnswer]
    fail_closed_reason: str | None = None


def default_routes_config() -> RoutesConfig:
    return RoutesConfig(
        confidence_threshold=DEFAULT_CONFIDENCE_THRESHOLD,
        complexity_to_preset={
            "simple": "cheap",
            "standard": "standard",
            "complex": "deep",
        },
        playbook_to_prompt={
            "rca": "prompts/rca.md",
            "implement": "prompts/implement.md",
            "draft": "prompts/draft.md",
            "review": "prompts/review.md",
            "research": "prompts/research.md",
        },
        mutability_to_isolation={
            "ephemeral": "ovnfs_ephemeral",
            "mergeable": "ovnfs_mergeable",
        },
        mutability_to_approval={
            "ephemeral": "auto",
            "mergeable": "human",
        },
        routes=[],
        fallback=RouteRule(
            name="fallback-human",
            when={},
            preset="standard",
            inject_prompt="prompts/implement.md",
            isolation="ovnfs_mergeable",
            approval="human",
        ),
    )


def load_routes_toml(path: Path) -> RoutesConfig:
    if not path.exists():
        return default_routes_config()
    base = default_routes_config()
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    threshold = float(raw.get("confidence_threshold", DEFAULT_CONFIDENCE_THRESHOLD))
    c2p = {str(k): str(v) for k, v in raw.get("complexity_to_preset", base.complexity_to_preset).items()}
    p2p = {str(k): str(v) for k, v in raw.get("playbook_to_prompt", base.playbook_to_prompt).items()}
    m2i = {str(k): str(v) for k, v in raw.get("mutability_to_isolation", base.mutability_to_isolation).items()}
    m2a = {str(k): str(v) for k, v in raw.get("mutability_to_approval", base.mutability_to_approval).items()}
    rules: list[RouteRule] = []
    for item in raw.get("routes", []):
        rules.append(
            RouteRule(
                name=str(item["name"]),
                when={str(k): str(v) for k, v in item.get("when", {}).items()},
                preset=str(item["preset"]),
                inject_prompt=str(item["inject_prompt"]),
                isolation=str(item["isolation"]),
                approval=str(item.get("approval", "human")),
            )
        )
    fb_raw: dict[str, Any] = raw.get("fallback", {})
    fb = RouteRule(
        name=str(fb_raw.get("name", "fallback-human")),
        when={},
        preset=str(fb_raw.get("preset", "standard")),
        inject_prompt=str(fb_raw.get("inject_prompt", "prompts/implement.md")),
        isolation=str(fb_raw.get("isolation", "ovnfs_mergeable")),
        approval="human",
    )
    return RoutesConfig(
        confidence_threshold=threshold,
        complexity_to_preset=c2p,
        playbook_to_prompt=p2p,
        mutability_to_isolation=m2i,
        mutability_to_approval=m2a,
        routes=rules,
        fallback=fb,
    )


class DecisionRouter:
    """Evaluates orthogonal 3-probe answers (complexity, playbook, mutability) + Fast Path red-lines."""

    def __init__(self, config: RoutesConfig | None = None) -> None:
        self.config = config or default_routes_config()

    def route(
        self,
        *,
        title: str,
        origin: str,
        trust: TrustLevel,
        client: DecisionClient,
    ) -> RouteDecision:
        fb = self.config.fallback
        try:
            probes = client.classify(title)
        except Exception as exc:
            return RouteDecision(
                route_name=fb.name,
                preset=fb.preset,
                inject_prompt=fb.inject_prompt,
                isolation=fb.isolation,
                approval="human",
                priority=Priority.P1,
                min_confidence=0.0,
                probes={},
                fail_closed_reason=f"probe_error: {exc}",
            )

        if not probes:
            return RouteDecision(
                route_name=fb.name,
                preset=fb.preset,
                inject_prompt=fb.inject_prompt,
                isolation=fb.isolation,
                approval="human",
                priority=Priority.P1,
                min_confidence=0.0,
                probes={},
                fail_closed_reason="empty_probes",
            )

        fail_reason: str | None = None
        # Validate all confidences are finite numbers in [0.0, 1.0]
        raw_confs = [p.confidence for p in probes.values()]
        if any((not isinstance(c, (int, float))) or (not math.isfinite(c)) or c < 0.0 or c > 1.0 for c in raw_confs):
            return RouteDecision(
                route_name=fb.name,
                preset=fb.preset,
                inject_prompt=fb.inject_prompt,
                isolation=fb.isolation,
                approval="human",
                priority=Priority.P1,
                min_confidence=0.0,
                probes=probes,
                fail_closed_reason="invalid_confidence_value",
            )

        min_conf = min(raw_confs)
        choices = {k: v.choice for k, v in probes.items()}

        missing_probes = [k for k in REQUIRED_PROBES if k not in choices]
        comp = choices.get("complexity", "standard")
        play = choices.get("playbook", "implement")
        mut = choices.get("mutability", "mergeable")
        invalid_enum = (
            comp not in VALID_COMPLEXITIES
            or play not in VALID_PLAYBOOKS
            or mut not in VALID_MUTABILITIES
        )

        override_match: RouteRule | None = None
        for rule in self.config.routes:
            if all(choices.get(k) == expected for k, expected in rule.when.items()):
                override_match = rule
                break

        if override_match is not None:
            route_name = override_match.name
            preset = override_match.preset
            inject_prompt = override_match.inject_prompt
            isolation = override_match.isolation
            approval = override_match.approval
        else:
            preset = self.config.complexity_to_preset.get(comp, fb.preset)
            inject_prompt = self.config.playbook_to_prompt.get(play, fb.inject_prompt)
            isolation = self.config.mutability_to_isolation.get(mut, fb.isolation)
            approval = self.config.mutability_to_approval.get(mut, "human")
            route_name = f"{comp}/{play}/{mut}"

        # Fast Path 1: Missing/invalid probes or disallowed combo fail closed to human
        if missing_probes:
            approval = "human"
            fail_reason = f"missing_probes({','.join(missing_probes)})"
        elif invalid_enum:
            approval = "human"
            fail_reason = f"invalid_probe_enum({comp}/{play}/{mut})"
        elif (play, mut) in DISALLOWED_COMBOS:
            approval = "human"
            fail_reason = f"disallowed_combo({play}+{mut})"

        # Fast Path 2: Fail-closed on low confidence
        if min_conf < self.config.confidence_threshold:
            approval = "human"
            fail_reason = f"low_confidence({min_conf:.2f} < {self.config.confidence_threshold:.2f})"

        # Fast Path 3: Trust Lattice — untrusted external inputs ALWAYS require human approval
        if trust == TrustLevel.LOW:
            approval = "human"
            fail_reason = "trust_lattice(external_untrusted always requires human approval)"

        # Fast Path 3: Deterministic irreversible/high-risk keyword red-line
        lower_title = title.lower()
        if any(kw in lower_title for kw in HIGH_RISK_KEYWORDS):
            approval = "human"
            fail_reason = "fast_path_redline(high-risk keyword)"

        raw_prio = choices.get("priority", "P1").upper()
        try:
            priority = Priority(raw_prio)
        except ValueError:
            priority = Priority.P1

        return RouteDecision(
            route_name=route_name,
            preset=preset,
            inject_prompt=inject_prompt,
            isolation=isolation,
            approval=approval,
            priority=priority,
            min_confidence=min_conf,
            probes=probes,
            fail_closed_reason=fail_reason,
        )
