"""Deduplicated non-blocking human notification hook."""

from __future__ import annotations

import os
import subprocess
import threading

from hugin.models import Card, CardStatus

_NOTIFY_STATUSES = {
    CardStatus.NEEDS_REVIEW,
    CardStatus.BLOCKED,
    CardStatus.FAILED,
    CardStatus.RESOLVING_CONFLICT,
}
_notified: set[tuple[str, str]] = set()
_notified_lock = threading.Lock()


def reset_notify_dedup() -> None:
    """Test helper; clears the process-local deduplication cache."""
    with _notified_lock:
        _notified.clear()


def notify_human(notify_cmd: str, card: Card) -> None:
    """Execute an opted-in human notification once per (card, status), never blocking card transitions."""
    if not notify_cmd or card.status not in _NOTIFY_STATUSES:
        return
    key = (card.id, card.status.value)
    with _notified_lock:
        if key in _notified:
            return
        _notified.add(key)
    env = os.environ.copy()
    env.update(
        HUGIN_CARD_ID=card.id,
        HUGIN_CARD_TITLE=card.title,
        HUGIN_CARD_STATUS=card.status.value,
    )
    try:
        subprocess.Popen(
            notify_cmd,
            shell=True,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError):
        # Notification failures must never affect card state or worker outcomes.
        return
