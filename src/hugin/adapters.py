"""Thin HarnessAdapter boundary (Mock, live/dry-run OMP, ACP) + Attempt Handoff Brief builder."""

from __future__ import annotations

import os
import shutil
import subprocess
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from hugin.config import PresetSpec, RuntimeSettings, load_presets, load_settings
from hugin.models import CARD_ID_ENV, AttemptHandoff, Card, TrustLevel
from hugin.report import summary_line
from hugin.store import BoardStore

GIT_PROBE_TIMEOUT_SECONDS = 5.0
OMP_TURN_REPORT_EXTENSION = Path(__file__).resolve().parents[2] / "integrations" / "omp" / "hugin-turn-report.ts"


@dataclass(frozen=True, slots=True)
class ProviderErrorInfo:
    kind: str = "unknown"
    code: str = ""
    retryable: bool = False


def classify_provider_error(text: str) -> ProviderErrorInfo:
    """Normalize common provider failures into transient or permanent classes."""
    lowered = text.lower()

    permanent_markers = (
        "unauthorized",
        "forbidden",
        "authentication",
        "login",
        "unknown model",
        "model not found",
        "quota exhausted",
        "quota has been exhausted",
        "billing",
        "invalid api key",
        "401",
        "403",
    )
    if any(marker in lowered for marker in permanent_markers):
        code = "quota_exhausted" if "quota" in lowered or "billing" in lowered else "auth"
        if "unknown model" in lowered or "model not found" in lowered:
            code = "unknown_model"
        return ProviderErrorInfo(kind="permanent", code=code, retryable=False)

    transient_markers = (
        ("429", "rate_limit"),
        ("too many requests", "rate_limit"),
        ("rate limit", "rate_limit"),
        ("502", "bad_gateway"),
        ("503", "unavailable"),
        ("504", "gateway_timeout"),
        ("overloaded", "overloaded"),
        ("capacity", "capacity"),
        ("retry budget exhausted", "retry_budget_exhausted"),
        ("dropped socket", "dropped_socket"),
        ("stream closed before finish_reason", "stream_closed"),
        ("provider returned error", "provider_error"),
    )
    for marker, code in transient_markers:
        if marker in lowered:
            return ProviderErrorInfo(kind="transient", code=code, retryable=True)

    return ProviderErrorInfo(kind="unknown", code="", retryable=False)


@dataclass(slots=True)
class WorkerRunResult:
    exit_code: int
    commit_sha: str
    test_cmd: str
    summary: str
    diff_stat: str = ""
    stderr_tail: str = ""
    full_stdout: str = ""
    full_stderr: str = ""
    provider_error: ProviderErrorInfo = ProviderErrorInfo()


class HarnessAdapter(ABC):
    """Thin harness-agnostic execution boundary (OMP, ACP, OpenCode, Mock)."""

    name: str

    @abstractmethod
    def build_command(self, card: Card, *, cwd: str, prompt: str, resume: bool = False) -> list[str]:
        """Construct the headless invocation argv for this harness."""

    @abstractmethod
    def build_takeover_command(self, card: Card) -> list[str]:
        """Construct the interactive argv that resumes the card's session for a human."""

    @abstractmethod
    def run_card(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool = False,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        """Execute one headless turn for a card and return full output + objective exit evidence."""

    def run_review(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        """One headless read-only pass in a fresh session; harnesses that cannot enforce that refuse."""
        raise NotImplementedError(f"the {self.name} harness has no read-only review mode")


class InteractiveHarnessAdapter(HarnessAdapter):
    """A harness with a terminal UI that a session backend can host and a human can join."""

    @property
    @abstractmethod
    def live(self) -> bool:
        """Whether workers really execute (False for dry runs)."""

    @abstractmethod
    def session_command(self, card: Card, *, prompt: str, resume: bool, report_path: Path) -> list[str]:
        """Argv for an interactive worker that writes a turn report to `report_path` after each turn."""

    @abstractmethod
    def turn_result(self, *, cwd: str, exit_code: int, stdout: str, stderr: str) -> WorkerRunResult:
        """Turn the reported output of an interactive turn into objective exit evidence."""


class MockAdapter(HarnessAdapter):
    name = "mock"

    def __init__(self, *, exit_code: int = 0, commit_sha: str = "mock001", summary: str = "mock ok") -> None:
        self._exit_code = exit_code
        self._commit_sha = commit_sha
        self._summary = summary

    def build_command(self, card: Card, *, cwd: str, prompt: str, resume: bool = False) -> list[str]:
        cmd = ["mock-harness", "--card", card.id, "--preset", card.preset, "--cwd", cwd]
        if resume:
            cmd.append("--resume")
        return cmd

    def build_takeover_command(self, card: Card) -> list[str]:
        return ["mock-harness", "--card", card.id, "--preset", card.preset, "--resume"]

    def run_card(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool = False,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        stderr = "" if self._exit_code == 0 else "mock failure"
        return WorkerRunResult(
            exit_code=self._exit_code,
            commit_sha=self._commit_sha,
            test_cmd="mock-test",
            summary=self._summary,
            diff_stat="1 file changed",
            stderr_tail="" if self._exit_code == 0 else stderr,
            full_stdout=f"# Mock Report ({card.id})\n{self._summary}\n",
            full_stderr="" if self._exit_code == 0 else f"{stderr}\n",
            provider_error=classify_provider_error(f"{self._summary}\n{stderr}"),
        )

    def run_review(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        return self.run_card(card, cwd=cwd, prompt=prompt, on_spawn=on_spawn)


def _git_head_sha(cwd: str) -> str:
    proc = subprocess.run(
        ["git", "-C", cwd, "rev-parse", "--short", "HEAD"],
        text=True,
        capture_output=True,
        timeout=GIT_PROBE_TIMEOUT_SECONDS,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else "non-git"


def _git_diff_stat(cwd: str) -> str:
    proc = subprocess.run(
        ["git", "-C", cwd, "diff", "--stat"],
        text=True,
        capture_output=True,
        timeout=GIT_PROBE_TIMEOUT_SECONDS,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


class OmpAdapter(InteractiveHarnessAdapter):
    name = "omp"

    def __init__(
        self,
        *,
        live: bool = False,
        config_dir: Path | None = None,
        dry_run_result: WorkerRunResult | None = None,
        extra_args: list[str] | None = None,
        timeout_seconds: float | None = None,
        settings: RuntimeSettings | None = None,
    ) -> None:
        self._live = live
        self._config_dir = config_dir
        self._dry_run_result = dry_run_result
        self._extra_args = extra_args or []
        self._timeout_seconds = timeout_seconds
        self._settings = settings or load_settings(config_dir)

    @property
    def live(self) -> bool:
        return self._live and self._dry_run_result is None

    def _resolve_preset(self, preset_name: str) -> PresetSpec | None:
        presets = load_presets(self._config_dir)
        return presets.get(preset_name)

    def _model_flags(self, preset_name: str) -> list[str]:
        spec = self._resolve_preset(preset_name)
        if spec is None:
            return []
        return [
            f"--model={spec.default_model}",
            f"--smol={spec.smol_model}",
            f"--slow={spec.slow_model}",
            f"--plan={spec.plan_model}",
        ]

    def _session_flag(self, card: Card, resume: bool) -> str:
        return f"--resume={card.session_id}" if resume else f"--session-id={card.session_id}"

    def build_command(self, card: Card, *, cwd: str, prompt: str, resume: bool = False) -> list[str]:
        cmd = ["omp", "-p", "--wait-async", self._session_flag(card, resume)]
        cmd.extend(self._model_flags(card.preset))
        cmd.extend(self._extra_args)
        cmd.append(prompt)
        return cmd

    def build_takeover_command(self, card: Card) -> list[str]:
        return ["omp", f"--resume={card.session_id}", *self._model_flags(card.preset)]

    def session_command(self, card: Card, *, prompt: str, resume: bool, report_path: Path) -> list[str]:
        return [
            # A Tern block inherits the daemon's environment, not this process's.
            "env",
            f"{CARD_ID_ENV}={card.id}",
            # A terminal daemon has its own PATH, so resolve the binary the server would run.
            shutil.which("omp") or "omp",
            self._session_flag(card, resume),
            *self._model_flags(card.preset),
            f"--extension={OMP_TURN_REPORT_EXTENSION}",
            f"--hugin-turn-report={report_path}",
            *self._extra_args,
            prompt,
        ]

    def turn_result(
        self, *, cwd: str, exit_code: int, stdout: str, stderr: str, test_cmd: str = "omp (interactive session)"
    ) -> WorkerRunResult:
        non_empty = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
        preview_limit = self._settings.summary_preview_chars
        first_line = summary_line(stdout) or (non_empty[0] if non_empty else "")
        summary = first_line[:preview_limit] if first_line else f"omp exited {exit_code}"
        stderr_lines = stderr.strip().splitlines()
        return WorkerRunResult(
            exit_code=exit_code,
            commit_sha=_git_head_sha(cwd),
            test_cmd=test_cmd,
            summary=summary,
            diff_stat=_git_diff_stat(cwd),
            stderr_tail="\n".join(stderr_lines[-self._settings.stderr_tail_lines :]),
            full_stdout=stdout,
            full_stderr=stderr,
            provider_error=classify_provider_error(f"{summary}\n{stdout}\n{stderr}"),
        )

    def run_review(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        if self._dry_run_result is not None or not self._live:
            return self.run_card(card, cwd=cwd, prompt=prompt, on_spawn=on_spawn)
        # --no-tools keeps only the listed readers: no shell, no edits, no MCP (so no board writes).
        cmd = ["omp", "-p", "--no-session", "--no-tools", "--tools=read,grep,glob"]
        cmd.extend(self._model_flags(card.preset))
        cmd.append(prompt)
        return self._run_process(card, cmd, cwd=cwd, on_spawn=on_spawn)

    def run_card(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool = False,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        if self._dry_run_result is not None:
            return self._dry_run_result
        if not self._live:
            return WorkerRunResult(
                exit_code=0,
                commit_sha="dryrun",
                test_cmd="omp-dry-run",
                summary=f"Dry-run via {' '.join(self.build_command(card, cwd=cwd, prompt=prompt, resume=resume)[:4])}",
                diff_stat="",
                full_stdout=f"# Dry-Run Output ({card.id})\nNo live worker executed.\n",
            )
        cmd = self.build_command(card, cwd=cwd, prompt=prompt, resume=resume)
        return self._run_process(card, cmd, cwd=cwd, on_spawn=on_spawn)

    def _run_process(
        self,
        card: Card,
        cmd: list[str],
        *,
        cwd: str,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None,
    ) -> WorkerRunResult:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env={**os.environ, CARD_ID_ENV: card.id},
        )
        if on_spawn is not None:
            on_spawn(proc)
        try:
            full_stdout, full_stderr = proc.communicate(timeout=self._timeout_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            full_stdout, full_stderr = proc.communicate()

        return self.turn_result(
            cwd=cwd,
            exit_code=int(proc.returncode or 0),
            stdout=full_stdout or "",
            stderr=full_stderr or "",
            test_cmd="omp -p --wait-async",
        )


class AcpAdapter(HarnessAdapter):
    name = "acp"

    def __init__(self, *, dry_run_result: WorkerRunResult | None = None) -> None:
        self._dry_run_result = dry_run_result

    def build_command(self, card: Card, *, cwd: str, prompt: str, resume: bool = False) -> list[str]:
        cmd = ["acp-client", "--session", card.session_id, "--cwd", cwd, "--prompt", prompt]
        if resume:
            cmd.append("--resume")
        return cmd

    def build_takeover_command(self, card: Card) -> list[str]:
        return ["acp-client", "--session", card.session_id, "--resume"]

    def run_card(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool = False,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        if self._dry_run_result is not None:
            return self._dry_run_result
        return WorkerRunResult(
            exit_code=0,
            commit_sha="acp0001",
            test_cmd="acp-headless",
            summary="Executed via ACP adapter",
            diff_stat="1 file changed",
            full_stdout=f"# ACP Output ({card.id})\nExecuted via ACP adapter\n",
        )


def build_attempt_handoff(
    store: BoardStore,
    *,
    card_id: str,
    new_preset: str | None = None,
    reset_ovnfs: bool = False,
    human_note: str = "",
) -> AttemptHandoff:
    """Assemble a bounded deterministic Attempt Handoff Brief for Respawn."""
    card = store.get_card(card_id)
    if card is None:
        raise ValueError(f"card {card_id} not found")
    human_notes = [
        e.text
        for e in store.list_timeline(card_id)
        if e.trust == TrustLevel.HIGH and e.kind == "human"
    ]
    return AttemptHandoff(
        card_id=card.id,
        old_preset=card.preset,
        new_preset=new_preset or card.preset,
        preserve_ovnfs=not reset_ovnfs,
        last_exit_code=card.last_exit_code,
        stderr_tail=card.last_stderr_tail,
        diff_stat=card.last_diff_stat,
        human_notes=human_notes,
        extra_note=human_note.strip(),
        prev_commit_sha=card.evidence.commit_sha if card.evidence is not None else "",
    )
