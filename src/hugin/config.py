"""Declarative config loader for Hugin (~/.config/hugin/ with repo config/defaults/ fallback)."""

from __future__ import annotations

import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from hugin.router import RoutesConfig, load_routes_toml

SESSION_BACKEND_CHOICES = ("auto", "subprocess")
TIER2_MODES = ("off", "on_demand", "auto")
# Ordered from worst to mildest; unproven findings are downgraded to the last one.
REVIEW_SEVERITIES = ("critical", "high", "medium", "low")


@dataclass(slots=True)
class ReviewSettings:
    """The `[review]` table of hugin.toml; the defaults run no automatic gate."""

    tier1_skill: str = ""
    tier2_mode: str = "on_demand"
    tier2_preset: str = "deep"
    tier2_lenses: list[str] = field(default_factory=list)
    check_cmd: str = ""
    rounds: int = 2
    must_fix: list[str] = field(default_factory=lambda: ["critical", "high"])

    def __post_init__(self) -> None:
        if self.tier2_mode not in TIER2_MODES:
            raise ValueError(f"review.tier2_mode must be one of {TIER2_MODES}, got {self.tier2_mode!r}")
        if self.rounds < 0:
            raise ValueError(f"review.rounds must not be negative, got {self.rounds}")
        if unknown := set(self.must_fix) - set(REVIEW_SEVERITIES):
            raise ValueError(f"review.must_fix has unknown severities: {sorted(unknown)}")

    @property
    def active(self) -> bool:
        """Whether anything runs automatically after a worker turn."""
        return bool(self.check_cmd or self.tier1_skill) or self.tier2_mode == "auto"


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
    review: ReviewSettings = field(default_factory=ReviewSettings)

    def __post_init__(self) -> None:
        if self.session_backend not in SESSION_BACKEND_CHOICES:
            raise ValueError(
                f"session_backend must be one of {SESSION_BACKEND_CHOICES}, got {self.session_backend!r}"
            )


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
    kind: str  # "ovnfs" | "git_worktree" | "direct" | "command"
    binary: str = ""
    label: str = ""
    create_cmd: list[str] = field(default_factory=list)
    diff_cmd: list[str] = field(default_factory=list)
    remove_cmd: list[str] = field(default_factory=list)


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


def _resolve_file(rel_path: str, config_dir: Path | None) -> Path | None:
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
    path = _resolve_file("hugin.toml", config_dir)
    if path is None:
        return defaults
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    review = raw.get("review", {})
    base = defaults.review
    return RuntimeSettings(
        review=ReviewSettings(
            tier1_skill=str(review.get("tier1_skill", base.tier1_skill)),
            tier2_mode=str(review.get("tier2_mode", base.tier2_mode)),
            tier2_preset=str(review.get("tier2_preset", base.tier2_preset)),
            tier2_lenses=[str(x) for x in review.get("tier2_lenses", base.tier2_lenses)],
            check_cmd=str(review.get("check_cmd", base.check_cmd)),
            rounds=int(review.get("rounds", base.rounds)),
            must_fix=[str(x).lower() for x in review.get("must_fix", base.must_fix)],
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
        worker_timeout_seconds=float(
            raw.get("worker_timeout_seconds", defaults.worker_timeout_seconds)
        ),
        notify_cmd=str(raw.get("notify_cmd", defaults.notify_cmd)),
        preset_escalation=[str(x) for x in raw.get("preset_escalation", defaults.preset_escalation)],
    )


def load_workspaces_config(config_dir: Path | None = None) -> WorkspacesConfig:
    path = _resolve_file("workspaces.toml", config_dir)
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
            create_cmd=[str(x) for x in body.get("create_cmd", [])],
            diff_cmd=[str(x) for x in body.get("diff_cmd", [])],
            remove_cmd=[str(x) for x in body.get("remove_cmd", [])],
        )
    if "direct" not in providers:
        providers["direct"] = WorkspaceProviderSpec(name="direct", kind="direct", label="direct (no CoW)")
    return WorkspacesConfig(fallback_order=order, providers=providers)


def load_presets(config_dir: Path | None = None) -> dict[str, PresetSpec]:
    path = _resolve_file("presets.toml", config_dir)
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
    path = _resolve_file(prompt_rel_path, config_dir)
    if path is None:
        return ""
    return path.read_text(encoding="utf-8").strip()


def load_routes(config_dir: Path | None = None) -> RoutesConfig:
    path = _resolve_file("routes.toml", config_dir)
    if path is None:
        return load_routes_toml(repo_defaults_dir() / "routes.toml")
    return load_routes_toml(path)
