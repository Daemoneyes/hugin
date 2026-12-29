from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from hugin.config import RuntimeSettings, load_settings
from hugin.models import Card, CardStatus
from hugin.notifications import notify_human, reset_notify_dedup


def card(status: CardStatus = CardStatus.NEEDS_REVIEW) -> Card:
    return cast(Card, SimpleNamespace(id="HUGIN-25", title="Add notification hook", status=status))


def test_notify_cmd_receives_card_env(tmp_path: Path) -> None:
    reset_notify_dedup()
    with patch("hugin.notifications.subprocess.Popen") as popen:
        notify_human("python -c 'pass'", card())
    popen.assert_called_once()
    kwargs = popen.call_args.kwargs
    assert kwargs["env"]["HUGIN_CARD_ID"] == "HUGIN-25"
    assert kwargs["env"]["HUGIN_CARD_TITLE"] == "Add notification hook"
    assert kwargs["env"]["HUGIN_CARD_STATUS"] == "needs_review"


def test_notify_cmd_deduplicates_card_status() -> None:
    reset_notify_dedup()
    with patch("hugin.notifications.subprocess.Popen") as popen:
        notify_human("notify", card())
        notify_human("notify", card())
    popen.assert_called_once()


def test_notify_cmd_error_is_isolated() -> None:
    reset_notify_dedup()
    with patch("hugin.notifications.subprocess.Popen", side_effect=OSError("missing")):
        notify_human("missing-command", card(CardStatus.BLOCKED))


def test_notify_settings_default_and_load(tmp_path: Path) -> None:
    assert RuntimeSettings().notify_cmd == ""
    (tmp_path / "hugin.toml").write_text('notify_cmd = "notify --human"\n', encoding="utf-8")
    assert load_settings(tmp_path).notify_cmd == "notify --human"
