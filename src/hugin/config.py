"""Declarative config loader for Hugin (~/.config/hugin/ with repo config/defaults/ fallback)."""

from __future__ import annotations

import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

SESSION_BACKEND_CHOICES = ("auto", "subprocess")
REVIEW_MODES = ("off", "on_demand", "auto")
DECISION_API_STYLES = ("openai", "single_token")


@dataclass(slots=True)
class ReviewSettings:
    """The `[review]` table of hugin.toml.

    Review runs as an independent read-only Review child card using explicit `--model` values
    from `models` (decoupled from write-code presets). Adding a second model in `models` reserves
    multi-model adversarial debate (up to `max_debate_rounds` before human escalation).
    """

    check_cmd: str = ""
    mode: str = "on_demand"  # "off" | "on_demand" | "auto"
    models: list[str] = field(default_factory=lambda: ["github-copilot/gpt-6.2-sol-1m"])
    playbook: str = "prompts/review.md"
    max_debate_rounds: int = 3
    auto_min_diff_lines: int = 120
    auto_min_diff_files: int = 4

    def __post_init__(self) -> None:
        if self.mode not in REVIEW_MODES:
            raise ValueError(f"review.mode must be one of {REVIEW_MODES}, got {self.mode!r}")
        if self.max_debate_rounds < 1:
            raise ValueError(f"review.max_debate_rounds must be >= 1, got {self.max_debate_rounds}")

    @property
    def primary_model(self) -> str:
        return self.models[0] if self.models else ""


@dataclass(slots=True)
class DecisionSettings:
    """The `[decision]` table of hugin.toml for pluggable lifecycle decision models."""

    enabled: bool = False
    base_url: str = ""
    api_key_cmd: str = ""
    model: str = ""
    api_style: str = "openai"  # "openai" | "single_token"
    timeout_seconds: float = 5.0
    confidence_threshold: float = 0.65

    def __post_init__(self) -> None:
        if self.api_style not in DECISION_API_STYLES:
            raise ValueError(
                f"decision.api_style must be one of {DECISION_API_STYLES}, got {self.api_style!r}"
            )


@dataclass(slots=True)
class RuntimeSettings:
    """All operational parameters loaded from hugin.toml (zero magic numbers in code)."""

    done_archive_after_hours: float = 72.0
    blocked_dim_after_hours: float = 48.0
    scheduler_poll_seconds: float = 1.0
    maintenance_interval_seconds: float = 300.0
    graceful_stop_seconds: float = 5.0
    summary_preview_chars: int = 240
    stderr_tail_lines: int = 40
    human_notes_context_limit: int = 5
    session_backend: str = "auto"
    session_poll_seconds: float = 1.0
    tern_unreachable_grace_seconds: float = 30.0
    worker_timeout_seconds: float = 3600.0
    notify_cmd: str = ""
    preset_escalation: list[str] = field(default_factory=lambda: ["cheap", "standard", "deep"])
    max_children_per_parent: int = 8
    max_concurrent_workers: int = 4
    review: ReviewSettings = field(default_factory=ReviewSettings)
    decision: DecisionSettings = field(default_factory=DecisionSettings)

    def __post_init__(self) -> None:
        if self.session_backend not in SESSION_BACKEND_CHOICES:
            raise ValueError(
                f"session_backend must be one of {SESSION_BACKEND_CHOICES}, got {self.session_backend!r}"
            )
        for name in ("max_children_per_parent", "max_concurrent_workers"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be >= 1, got {getattr(self, name)}")


@dataclass(slots=True)
class PresetSpec:
    name: str
    label: str
    harness: str
    default_model: str
    smol_model: str
    slow_model: str
    plan_model: str


@dataclass(slots=True)
class WorkspaceProviderSpec:
    name: str
    kind: str  # "ovnfs" | "git_worktree" | "direct"
    binary: str = ""
    label: str = ""


@dataclass(slots=True)
class WorkspacesConfig:
    fallback_order: list[str]
    providers: dict[str, WorkspaceProviderSpec]


def default_config_dir() -> Path:
    return Path.home() / ".config" / "hugin"


def repo_defaults_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "defaults"


def init_user_config(config_dir: Path | None = None, *, overwrite: bool = False) -> list[Path]:
    """Copy default config files and prompts into ~/.config/hugin/."""
    dst = config_dir or default_config_dir()
    src = repo_defaults_dir()
    dst.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    for path in sorted(src.rglob("*")):
        if path.is_dir():
            continue
        rel = path.relative_to(src)
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if overwrite or not target.exists():
            shutil.copy2(path, target)
            copied.append(target)
    return copied


def resolve_config_file(rel_path: str, config_dir: Path | None) -> Path | None:
    if config_dir is not None:
        candidate = config_dir / rel_path
        if candidate.exists():
            return candidate
    user_candidate = default_config_dir() / rel_path
    if user_candidate.exists():
        return user_candidate
    repo_candidate = repo_defaults_dir() / rel_path
    if repo_candidate.exists():
        return repo_candidate
    return None


def load_settings(config_dir: Path | None = None) -> RuntimeSettings:
    defaults = RuntimeSettings()
    path = resolve_config_file("hugin.toml", config_dir)
    if path is None:
        return defaults
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    review = raw.get("review", {})
    base_rev = defaults.review
    decision = raw.get("decision", {})
    base_dec = defaults.decision
    return RuntimeSettings(
        review=ReviewSettings(
            check_cmd=str(review.get("check_cmd", base_rev.check_cmd)),
            mode=str(review.get("mode", review.get("tier2_mode", base_rev.mode))),
            models=[str(x) for x in review.get("models", base_rev.models)],
            playbook=str(review.get("playbook", base_rev.playbook)),
            max_debate_rounds=int(review.get("max_debate_rounds", base_rev.max_debate_rounds)),
            auto_min_diff_lines=int(review.get("auto_min_diff_lines", base_rev.auto_min_diff_lines)),
            auto_min_diff_files=int(review.get("auto_min_diff_files", base_rev.auto_min_diff_files)),
        ),
        decision=DecisionSettings(
            enabled=bool(decision.get("enabled", base_dec.enabled)),
            base_url=str(decision.get("base_url", base_dec.base_url)),
            api_key_cmd=str(decision.get("api_key_cmd", base_dec.api_key_cmd)),
            model=str(decision.get("model", base_dec.model)),
            api_style=str(decision.get("api_style", base_dec.api_style)),
            timeout_seconds=float(decision.get("timeout_seconds", base_dec.timeout_seconds)),
            confidence_threshold=float(decision.get("confidence_threshold", base_dec.confidence_threshold)),
        ),
        done_archive_after_hours=float(raw.get("done_archive_after_hours", defaults.done_archive_after_hours)),
        blocked_dim_after_hours=float(raw.get("blocked_dim_after_hours", defaults.blocked_dim_after_hours)),
        scheduler_poll_seconds=float(raw.get("scheduler_poll_seconds", defaults.scheduler_poll_seconds)),
        maintenance_interval_seconds=float(
            raw.get("maintenance_interval_seconds", defaults.maintenance_interval_seconds)
        ),
        graceful_stop_seconds=float(raw.get("graceful_stop_seconds", defaults.graceful_stop_seconds)),
        summary_preview_chars=int(raw.get("summary_preview_chars", defaults.summary_preview_chars)),
        stderr_tail_lines=int(raw.get("stderr_tail_lines", defaults.stderr_tail_lines)),
        human_notes_context_limit=int(raw.get("human_notes_context_limit", defaults.human_notes_context_limit)),
        session_backend=str(raw.get("session_backend", defaults.session_backend)),
        session_poll_seconds=float(raw.get("session_poll_seconds", defaults.session_poll_seconds)),
        tern_unreachable_grace_seconds=float(
            raw.get("tern_unreachable_grace_seconds", defaults.tern_unreachable_grace_seconds)
        ),
        worker_timeout_seconds=float(raw.get("worker_timeout_seconds", defaults.worker_timeout_seconds)),
        notify_cmd=str(raw.get("notify_cmd", defaults.notify_cmd)),
        preset_escalation=[str(x) for x in raw.get("preset_escalation", defaults.preset_escalation)],
        max_children_per_parent=int(raw.get("max_children_per_parent", defaults.max_children_per_parent)),
        max_concurrent_workers=int(raw.get("max_concurrent_workers", defaults.max_concurrent_workers)),
    )


def load_workspaces_config(config_dir: Path | None = None) -> WorkspacesConfig:
    path = resolve_config_file("workspaces.toml", config_dir)
    if path is None:
        return WorkspacesConfig(
            fallback_order=["ovnfs", "git_worktree", "direct"],
            providers={
                "ovnfs": WorkspaceProviderSpec(name="ovnfs", kind="ovnfs", binary="ovnfs", label="ovnfs (CoW)"),
                "git_worktree": WorkspaceProviderSpec(
                    name="git_worktree", kind="git_worktree", binary="git", label="git worktree"
                ),
                "direct": WorkspaceProviderSpec(name="direct", kind="direct", binary="", label="direct (no CoW)"),
            },
        )
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    order = [str(x) for x in raw.get("fallback_order", ["ovnfs", "git_worktree", "direct"])]
    providers: dict[str, WorkspaceProviderSpec] = {}
    for name, body in raw.get("providers", {}).items():
        providers[str(name)] = WorkspaceProviderSpec(
            name=str(name),
            kind=str(body.get("kind", name)),
            binary=str(body.get("binary", "")),
            label=str(body.get("label", name)),
        )
    if "direct" not in providers:
        providers["direct"] = WorkspaceProviderSpec(name="direct", kind="direct", label="direct (no CoW)")
    return WorkspacesConfig(fallback_order=order, providers=providers)


def load_presets(config_dir: Path | None = None) -> dict[str, PresetSpec]:
    path = resolve_config_file("presets.toml", config_dir)
    if path is None:
        return {
            "cheap": PresetSpec(
                name="cheap",
                label="cheap (mai-2-flash)",
                harness="omp",
                default_model="github-copilot/mai-code-2-flash",
                smol_model="github-copilot/mai-code-2-flash",
                slow_model="github-copilot/claude-sonnet-5.6-1m",
                plan_model="github-copilot/gemini-helium",
            ),
            "standard": PresetSpec(
                name="standard",
                label="standard (sonnet-5.6-1m)",
                harness="omp",
                default_model="github-copilot/claude-sonnet-5.6-1m",
                smol_model="github-copilot/mai-code-2-flash",
                slow_model="github-copilot/gemini-4-neon-1m",
                plan_model="github-copilot/gemini-4-neon-1m",
            ),
            "deep": PresetSpec(
                name="deep",
                label="deep (neon-1m + opus-5.6)",
                harness="omp",
                default_model="github-copilot/gemini-4-neon-1m",
                smol_model="github-copilot/mai-code-2-flash",
                slow_model="github-copilot/claude-opus-5.6-1m",
                plan_model="github-copilot/gemini-4-neon-1m",
            ),
        }
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    out: dict[str, PresetSpec] = {}
    for name, body in raw.get("presets", {}).items():
        out[str(name)] = PresetSpec(
            name=str(name),
            label=str(body.get("label", name)),
            harness=str(body.get("harness", "omp")),
            default_model=str(body.get("default_model", "@default")),
            smol_model=str(body.get("smol_model", "@smol")),
            slow_model=str(body.get("slow_model", "@slow")),
            plan_model=str(body.get("plan_model", "@plan")),
        )
    return out


def load_prompt_text(prompt_rel_path: str, config_dir: Path | None = None) -> str:
    path = resolve_config_file(prompt_rel_path, config_dir)
    if path is None:
        return ""
    return path.read_text(encoding="utf-8").strip()
