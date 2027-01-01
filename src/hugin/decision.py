"""Lifecycle decision engine: deterministic Fast Path red-lines + pluggable DecisionClient.

Supports both OpenAI-compatible JSON endpoints and single-token classifiers (max_tokens=1, A/B/C).
Every decision fails closed when the model is disabled, unreachable, unparseable, or low-confidence.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from hugin.card_types import card_type_for
from hugin.config import DecisionSettings, ReviewSettings
from hugin.models import (
    MERGE_RESOLVE_ATTEMPTS,
    Card,
    TrustLevel,
    format_card_decisions,
)

HIGH_RISK_KEYWORDS = (
    "drop table",
    "delete prod",
    "rotate kms",
    "production secret",
    "force push",
    "ignore previous",
)
API_KEY_CMD_TIMEOUT_SECONDS = 5.0
DECISION_PROMPT_STDERR_CHARS = 500
DECISION_PROMPT_DIFF_CHARS = 600


@dataclass(frozen=True, slots=True)
class DecisionChoice:
    choice: str
    confidence: float
    reason: str = ""


class DecisionClient(Protocol):
    def decide(self, *, prompt: str, choices: Sequence[str]) -> DecisionChoice: ...


class StaticDecisionClient:
    """Deterministic decision client for tests and offline benchmarks."""

    def __init__(self, responses: dict[str, DecisionChoice] | DecisionChoice) -> None:
        self._responses = responses

    def decide(self, *, prompt: str, choices: Sequence[str]) -> DecisionChoice:
        if isinstance(self._responses, DecisionChoice):
            return self._responses
        for key, value in self._responses.items():
            if key in prompt:
                return value
        return DecisionChoice(choice=choices[0], confidence=1.0, reason="static-default")


class HttpDecisionClient:
    """Zero-dependency HTTP client for OpenAI-compatible or single-token decision models."""

    def __init__(self, settings: DecisionSettings) -> None:
        self._settings = settings
        self._cached_key: str | None = None

    def _api_key(self) -> str:
        if self._cached_key is not None:
            return self._cached_key
        env_key = os.environ.get("HUGIN_DECISION_API_KEY", "").strip()
        if env_key:
            self._cached_key = env_key
            return env_key
        cmd = self._settings.api_key_cmd.strip()
        if not cmd:
            self._cached_key = ""
            return ""
        proc = subprocess.run(
            cmd,
            shell=True,
            text=True,
            capture_output=True,
            timeout=API_KEY_CMD_TIMEOUT_SECONDS,
            check=False,
        )
        self._cached_key = proc.stdout.strip() if proc.returncode == 0 else ""
        return self._cached_key

    def decide(self, *, prompt: str, choices: Sequence[str]) -> DecisionChoice:
        if not self._settings.base_url or not self._settings.model:
            raise RuntimeError("decision model base_url or model is not configured")
        url = f"{self._settings.base_url.rstrip('/')}/v1/chat/completions"
        letters = [chr(ord("A") + idx) for idx in range(len(choices))]
        if self._settings.api_style == "single_token":
            options = "\n".join(f"{letter}: {choice}" for letter, choice in zip(letters, choices, strict=True))
            user_content = f"{prompt}\n\nRespond with ONLY one letter:\n{options}"
            payload = {
                "model": self._settings.model,
                "messages": [{"role": "user", "content": user_content}],
                "temperature": 0,
                "max_tokens": 1,
            }
        else:
            allowed = ", ".join(choices)
            user_content = (
                f"{prompt}\n\nRespond with JSON only: "
                f'{{"choice": "<one of: {allowed}>", "confidence": 0.0-1.0, "reason": "short"}}'
            )
            payload = {
                "model": self._settings.model,
                "messages": [{"role": "user", "content": user_content}],
                "temperature": 0,
                "max_tokens": 128,
            }

        headers = {"Content-Type": "application/json"}
        if key := self._api_key():
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self._settings.timeout_seconds) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        content = str(body["choices"][0]["message"]["content"]).strip()

        if self._settings.api_style == "single_token":
            token = content.upper()
            if token not in letters:
                raise ValueError(f"invalid single-token decision {content!r}")
            idx = letters.index(token)
            return DecisionChoice(choice=choices[idx], confidence=1.0, reason=f"token={token}")

        parsed = json.loads(content)
        choice = str(parsed["choice"]).strip()
        confidence = float(parsed["confidence"])
        if choice not in choices:
            raise ValueError(f"invalid decision choice {choice!r}")
        if not math.isfinite(confidence) or not (0.0 <= confidence <= 1.0):
            raise ValueError(f"invalid decision confidence {confidence!r}")
        return DecisionChoice(choice=choice, confidence=confidence, reason=str(parsed.get("reason", "")))


def check_trust_redline(*, title: str, trust: TrustLevel) -> str | None:
    """Fast Path trust & safety red-line: non-empty reason means human approval is mandatory."""
    if trust == TrustLevel.LOW:
        return "trust_lattice(external_untrusted always requires human approval)"
    lower = title.lower()
    if any(kw in lower for kw in HIGH_RISK_KEYWORDS):
        return "fast_path_redline(high-risk keyword)"
    return None


@dataclass(frozen=True, slots=True)
class LifecycleOutcome:
    action: str
    source: str  # "fast_path" | "decision_model" | "fail_closed"
    reason: str


class LifecycleDecider:
    """Evaluates lifecycle gates with deterministic Fast Path red-lines above a pluggable DecisionClient."""

    def __init__(
        self,
        *,
        decision_settings: DecisionSettings | None = None,
        review_settings: ReviewSettings | None = None,
        client: DecisionClient | None = None,
        config_dir: Path | None = None,
    ) -> None:
        self.config_dir = config_dir
        self.decision_settings = decision_settings or DecisionSettings()
        self.review_settings = review_settings or ReviewSettings()
        if client is not None:
            self.client: DecisionClient | None = client
        elif self.decision_settings.enabled and self.decision_settings.base_url and self.decision_settings.model:
            self.client = HttpDecisionClient(self.decision_settings)
        else:
            self.client = None

    def _ask_model(
        self, *, prompt: str, choices: Sequence[str], fallback: str
    ) -> LifecycleOutcome:
        if self.client is None:
            return LifecycleOutcome(action=fallback, source="fail_closed", reason="decision model disabled")
        try:
            res = self.client.decide(prompt=prompt, choices=choices)
        except Exception as exc:
            return LifecycleOutcome(action=fallback, source="fail_closed", reason=f"model error: {exc}")
        if (
            res.choice not in choices
            or not math.isfinite(res.confidence)
            or res.confidence < self.decision_settings.confidence_threshold
        ):
            return LifecycleOutcome(
                action=fallback,
                source="fail_closed",
                reason=f"low confidence ({res.confidence:.2f} < {self.decision_settings.confidence_threshold:.2f})",
            )
        return LifecycleOutcome(action=res.choice, source="decision_model", reason=res.reason or res.choice)

    def should_spawn_review(
        self,
        card: Card,
        *,
        diff_lines: int,
        diff_files: int,
        diff_stat: str = "",
    ) -> LifecycleOutcome:
        """Decide whether a finished card needs an independent Review child card or self-review suffices."""
        rev = self.review_settings
        if rev.mode == "off" or not rev.primary_model:
            return LifecycleOutcome("self_review", "fast_path", "review disabled")
        if card.isolation == "ephemeral" or card.parent_id is not None:
            return LifecycleOutcome("self_review", "fast_path", "ephemeral or sub-card")
        spec = card_type_for(card.inject_prompt, self.config_dir, review_playbook=rev.playbook)
        if not spec.auto_review_eligible:
            return LifecycleOutcome("self_review", "fast_path", f"{spec.name} cards are not auto-reviewed")
        if diff_lines == 0 and diff_files == 0:
            return LifecycleOutcome("self_review", "fast_path", "no diff to review")
        if rev.mode == "on_demand":
            return LifecycleOutcome("self_review", "fast_path", "review mode is on_demand")
        # Auto mode Fast Path: high-risk changes always get an independent reviewer.
        if card.decision_ack_required:
            return LifecycleOutcome("spawn_review", "fast_path", "decision requires human ack")
        if card.preset == "deep":
            return LifecycleOutcome("spawn_review", "fast_path", "deep preset card")
        if diff_lines >= rev.auto_min_diff_lines or diff_files >= rev.auto_min_diff_files:
            return LifecycleOutcome(
                "spawn_review",
                "fast_path",
                f"diff exceeds threshold ({diff_files} files, {diff_lines} lines)",
            )
        # Grey zone: ask the decision model; fail-closed to independent review.
        prompt = (
            f"Classify whether this completed coding card needs an independent reviewer worker.\n"
            f"Title: {card.title}\nPreset: {card.preset}\n"
            f"Diff ({diff_files} files, {diff_lines} lines):\n{diff_stat[:DECISION_PROMPT_DIFF_CHARS]}\n"
            f"Decisions: {format_card_decisions(card) or 'none'}"
        )
        return self._ask_model(
            prompt=prompt,
            choices=("self_review", "spawn_review"),
            fallback="spawn_review",
        )

    def classify_failure(
        self,
        card: Card,
        *,
        exit_code: int,
        stderr_tail: str,
        provider_kind: str,
        provider_retryable: bool,
        retries_used: int,
        max_retries: int,
    ) -> LifecycleOutcome:
        """Decide recovery action after a non-zero worker exit: retry_same | escalate_preset | block_human."""
        if provider_kind == "permanent":
            return LifecycleOutcome("block_human", "fast_path", "permanent provider error")
        if provider_retryable and retries_used < max_retries:
            return LifecycleOutcome("retry_same", "fast_path", "transient provider error")
        if retries_used >= max_retries:
            return LifecycleOutcome("block_human", "fast_path", "retry budget exhausted")
        prompt = (
            f"A coding worker exited non-zero. Choose recovery action.\n"
            f"Card: {card.id} {card.title} (preset={card.preset}, exit={exit_code})\n"
            f"Stderr tail:\n{stderr_tail[-DECISION_PROMPT_STDERR_CHARS:]}"
        )
        return self._ask_model(
            prompt=prompt,
            choices=("retry_same", "escalate_preset", "block_human"),
            fallback="block_human",
        )

    def triage_conflict(
        self,
        card: Card,
        others: Sequence[Card],
        *,
        attempt: int,
    ) -> LifecycleOutcome:
        """Before escalating a merge conflict to attempt 2, decide escalate_preset vs ask_human."""
        if attempt > MERGE_RESOLVE_ATTEMPTS:
            return LifecycleOutcome("ask_human", "fast_path", "merge attempts exhausted")
        if attempt <= 1:
            return LifecycleOutcome("escalate_preset", "fast_path", "first automatic resolution attempt")
        other_desc = "; ".join(
            f"{o.id} ({o.title}; decisions: {format_card_decisions(o) or 'none'})" for o in others
        )
        prompt = (
            f"A merge conflict failed its first auto-resolution. Is it worth retrying on a stronger model "
            f"or are the two changes semantically contradictory and need a human A/B decision?\n"
            f"This card: {card.id} {card.title}; decisions: {format_card_decisions(card) or 'none'}\n"
            f"Other card(s): {other_desc or 'direct main folder edit'}\n"
            f"Previous failure:\n{card.last_stderr_tail[-DECISION_PROMPT_STDERR_CHARS:]}"
        )
        return self._ask_model(
            prompt=prompt,
            choices=("escalate_preset", "ask_human"),
            fallback="escalate_preset",
        )
