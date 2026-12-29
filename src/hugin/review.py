"""Post-turn review gate: repo check command, read-only reviewer passes and a deterministic severity gate."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

from hugin.adapters import HarnessAdapter
from hugin.config import REVIEW_SEVERITIES, RuntimeSettings, load_prompt_text
from hugin.models import CARD_ID_ENV, Card
from hugin.sessions import SubprocessBackend

REVIEW_PLAYBOOK = "prompts/review.md"
GIT_DIFF_TIMEOUT_SECONDS = 30.0
_JSON_BLOCK = re.compile(r"```json\s*\n(.*?)```", re.DOTALL)
_OUTPUT_CONTRACT = """# Required Output Contract
After your report, end with exactly one fenced json block listing every finding (an empty list when none):
```json
{"findings": [{"severity": "critical|high|medium|low", "preexisting": false, "location": "file:line", "title": "...", "proof": "..."}]}
```
`preexisting` is true when the defect exists without this change. `proof` is the trigger path and source
evidence; leave it empty if you have none."""


@dataclass(frozen=True, slots=True)
class Finding:
    severity: str
    preexisting: bool
    location: str
    title: str
    proof: str

    def line(self) -> str:
        text = f"- [{self.severity}] {self.location} {self.title}".rstrip()
        return f"{text}\n  proof: {self.proof}" if self.proof else text


@dataclass(frozen=True, slots=True)
class GateResult:
    """`verdict` is passed, failed (worth a fix round) or inconclusive (only the human can judge)."""

    verdict: str
    report: str
    check_exit: int = 0


def parse_findings(text: str) -> list[Finding] | None:
    """Findings from the last fenced json block; None when the reviewer broke the output contract."""
    blocks = _JSON_BLOCK.findall(text)
    if not blocks:
        return None
    try:
        findings = [
            Finding(
                severity=str(item["severity"]).strip().lower(),
                preexisting=item.get("preexisting") is True,
                location=str(item.get("location") or "").strip(),
                title=str(item.get("title") or "").strip(),
                proof=str(item.get("proof") or "").strip(),
            )
            for item in json.loads(blocks[-1])["findings"]
        ]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if any(f.severity not in REVIEW_SEVERITIES for f in findings):
        return None
    return findings


def judge(findings: list[Finding], must_fix: list[str]) -> tuple[list[Finding], list[Finding], int]:
    """Split into blocking and advisory findings plus the count of pre-existing ones left out.

    A finding without proof is downgraded to the lowest severity.
    """
    blocking: list[Finding] = []
    advisory: list[Finding] = []
    preexisting = 0
    for finding in findings:
        if finding.preexisting:
            preexisting += 1
            continue
        if not finding.proof:
            finding = replace(finding, severity=REVIEW_SEVERITIES[-1])
        (blocking if finding.severity in must_fix else advisory).append(finding)
    return blocking, advisory, preexisting


def fix_prompt(card: Card, report: str, rounds: int) -> str:
    return (
        f"# Review Gate Findings ({card.id}, fix round {card.review_round} of {rounds})\n"
        "The post-turn gate rejected your last turn. Fix the items below in your checkout, rerun the "
        f"verification and call card_submit_evidence for {card.id} again. Findings are reviewer-reported "
        "(trust=medium): if one is wrong, say why in your final answer instead of changing code.\n\n"
        f"{report}"
    )


def git_patch(cwd: Path, base_dir: Path) -> str:
    """Patch of a git checkout against its fork point from `base_dir`; "" outside a git repository."""

    def git(where: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(where), *args],
            text=True,
            errors="replace",
            capture_output=True,
            timeout=GIT_DIFF_TIMEOUT_SECONDS,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""

    base_head = git(base_dir, "rev-parse", "HEAD")
    if not base_head:
        return ""
    fork = git(cwd, "merge-base", "HEAD", base_head) or "HEAD"
    patch = git(cwd, "diff", fork)
    untracked = git(cwd, "ls-files", "--others", "--exclude-standard")
    if untracked:
        patch += f"\n\n# Untracked files (read them in the checkout)\n{untracked}"
    return patch


class ReviewGate:
    """Runs the configured checks on a finished worker turn; reviewer passes never touch the board."""

    def __init__(self, adapter: HarnessAdapter, settings: RuntimeSettings, config_dir: Path | None) -> None:
        self.settings = settings
        self.config_dir = config_dir
        # Stoppable like worker sessions, so a human hold also ends the reviewer processes.
        self.backend = SubprocessBackend(adapter, settings, review=True)

    def evaluate(
        self,
        card: Card,
        *,
        cwd: Path,
        patch: Callable[[], str],
        log_prefix: Path,
        cancel: threading.Event,
    ) -> GateResult:
        review = self.settings.review
        passed: list[str] = []
        if review.check_cmd:
            exit_code, output = self._run_check(card, cwd=cwd, cancel=cancel)
            log_path = Path(f"{log_prefix}.check.log")
            log_path.write_text(output, encoding="utf-8")
            if exit_code != 0:
                tail = "\n".join(output.strip().splitlines()[-self.settings.stderr_tail_lines :])
                return GateResult(
                    "failed",
                    f"Review gate FAILED: check `{review.check_cmd}` exited {exit_code} (log: {log_path})\n"
                    f"```\n{tail}\n```",
                    check_exit=exit_code,
                )
            passed.append(f"check `{review.check_cmd}` passed")
        if review.tier2_mode != "auto":
            return GateResult("passed", f"Review gate passed: {'; '.join(passed) or 'nothing to verify'}.")

        patch_path = self._write_patch(patch, log_prefix)
        if patch_path is None:
            return GateResult("inconclusive", "Review gate inconclusive: the checkout has no diff to review.")
        prompts = [REVIEW_PLAYBOOK, *review.tier2_lenses]

        def run_pass(index: int) -> tuple[list[Finding] | None, str]:
            playbook = load_prompt_text(prompts[index], self.config_dir)
            if not playbook:
                return None, f"review prompt not found: {prompts[index]}"
            log_path = Path(f"{log_prefix}.review-{index}.md")
            exit_code, output = self._run_reviewer(
                card,
                preset=review.tier2_preset,
                prompt=f"{playbook}\n\n{self._target(card, cwd, patch_path)}\n\n{_OUTPUT_CONTRACT}",
                cwd=cwd,
                cancel=cancel,
                log_path=log_path,
            )
            findings = parse_findings(output) if exit_code == 0 else None
            return findings, f"{prompts[index]} exit={exit_code} (log: {log_path})"

        with ThreadPoolExecutor(max_workers=len(prompts)) as pool:
            results = list(pool.map(run_pass, range(len(prompts))))
        blocking, advisory, preexisting = judge(
            [f for findings, _ in results for f in findings or []], review.must_fix
        )
        broken = [detail for findings, detail in results if findings is None]
        verdict = "failed" if blocking else "inconclusive" if broken else "passed"
        lines = [f"Review gate {verdict.upper() if verdict == 'failed' else verdict}:"]
        lines += passed
        lines.append(f"{len(blocking)} blocking, {len(advisory)} advisory, {preexisting} pre-existing excluded")
        lines += [f.line() for f in (*blocking, *advisory)]
        lines += [f"No usable reviewer output: {detail}" for detail in broken]
        return GateResult(verdict, "\n".join(lines))

    def summarize(
        self,
        card: Card,
        *,
        cwd: Path,
        patch: Callable[[], str],
        log_prefix: Path,
        cancel: threading.Event,
    ) -> str:
        """Optional Tier-1 summary of the change for the human; "" when not configured."""
        skill = self.settings.review.tier1_skill
        if not skill:
            return ""
        playbook = load_prompt_text(skill, self.config_dir)
        patch_path = self._write_patch(patch, log_prefix)
        if not playbook or patch_path is None:
            return f"Summary skipped: {'no diff' if playbook else f'prompt not found: {skill}'}."
        ladder = self.settings.preset_escalation
        log_path = Path(f"{log_prefix}.summary.md")
        exit_code, output = self._run_reviewer(
            card,
            preset=ladder[0] if ladder else card.preset,
            prompt=f"{playbook}\n\n{self._target(card, cwd, patch_path)}",
            cwd=cwd,
            cancel=cancel,
            log_path=log_path,
        )
        if exit_code != 0:
            return f"Summary pass failed (exit={exit_code}, log: {log_path})."
        return f"Summary:\n{output.strip()}"

    def _target(self, card: Card, cwd: Path, patch_path: Path) -> str:
        return (
            f"# Review Target ({card.id})\nTask: {card.title}\n{card.description.strip()}\n\n"
            f"- Checkout (read-only): {cwd}\n- Patch of the change under review: {patch_path}"
        )

    def _write_patch(self, patch: Callable[[], str], log_prefix: Path) -> Path | None:
        path = Path(f"{log_prefix}.diff")
        if not path.exists():
            text = patch()
            if not text.strip():
                return None
            path.write_text(text, encoding="utf-8")
        return path

    def _run_reviewer(
        self,
        card: Card,
        *,
        preset: str,
        prompt: str,
        cwd: Path,
        cancel: threading.Event,
        log_path: Path,
    ) -> tuple[int, str]:
        try:
            res = self.backend.start(
                replace(card, session_id=str(uuid.uuid4()), preset=preset),
                cwd=str(cwd),
                prompt=prompt,
                resume=False,
                report_path=log_path,
                cancel=cancel,
                on_pid=lambda _pid: None,
            )
        except Exception as exc:
            return 1, str(exc)
        log_path.write_text(res.full_stdout, encoding="utf-8")
        return res.exit_code, res.full_stdout

    def _run_check(self, card: Card, *, cwd: Path, cancel: threading.Event) -> tuple[int, str]:
        proc = subprocess.Popen(
            self.settings.review.check_cmd,
            shell=True,
            cwd=cwd,
            text=True,
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env={**os.environ, CARD_ID_ENV: card.id},
        )
        while True:
            try:
                output, _ = proc.communicate(timeout=self.settings.session_poll_seconds)
                return proc.returncode, output
            except subprocess.TimeoutExpired:
                if cancel.is_set():
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
