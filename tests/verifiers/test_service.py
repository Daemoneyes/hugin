"""Deterministic cross-platform service artifact generation tests (macOS, Linux, Windows)."""

from __future__ import annotations

import json
import plistlib
from pathlib import Path

import pytest

from hugin import cli
from hugin.service import (
    MACOS_LABEL,
    build_serve_argv,
    render_linux_systemd_unit,
    render_macos_plist,
    render_windows_cmd,
)


def test_dashboard_is_english() -> None:
    from hugin.server import DASHBOARD_HTML, DEFAULT_ISOLATIONS, prompt_options

    assert '<html lang="en"' in DASHBOARD_HTML
    assert not any("\u3400" <= char <= "\u9fff" for char in DASHBOARD_HTML)
    assert all(not any("\u3400" <= char <= "\u9fff" for char in label) for _, label in prompt_options())
    assert all(not any("\u3400" <= char <= "\u9fff" for char in label) for _, label in DEFAULT_ISOLATIONS)


def test_done_status_pill_uses_green_pill() -> None:
    from hugin.server import DASHBOARD_HTML

    assert "if(c.status==='done')return '<span class=\"pill pill-ok\">done</span>';" in DASHBOARD_HTML


def test_dashboard_live_refresh_priority_badges_and_no_new_task_ui() -> None:
    from hugin.server import DASHBOARD_HTML

    assert "setInterval" in DASHBOARD_HTML
    assert "priorityBadge" in DASHBOARD_HTML
    assert "pill-p3" in DASHBOARD_HTML
    assert "+ New Task" not in DASHBOARD_HTML
    assert "toggleNewForm" not in DASHBOARD_HTML
    assert "newCardForm" not in DASHBOARD_HTML


def test_focus_renders_subcards_and_parent_link() -> None:
    from hugin.server import DASHBOARD_HTML

    assert "STATE.cards.filter(ch=>ch.parent_id===c.id&&!bubbledIds.has(ch.id))" in DASHBOARD_HTML
    assert "SELECTED_ID='${esc(ch.id)}';renderAll()" in DASHBOARD_HTML
    assert "Parent: ${esc(c.parent_id)}" in DASHBOARD_HTML
    assert "Sub-cards (${children.length})" in DASHBOARD_HTML


def test_install_omp_integration_exposes_skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    result = cli._install_omp_integration(tmp_path / "hugin.sqlite")

    mcp_config = json.loads((tmp_path / ".omp" / "agent" / "mcp.json").read_text(encoding="utf-8"))
    assert mcp_config["mcpServers"]["hugin"]["args"][-2:] == ["--db", str(tmp_path / "hugin.sqlite")]
    assert mcp_config["mcpServers"]["hugin"]["env"] == {
        "HUGIN_CARD_ID": "${HUGIN_CARD_ID:-}",
        "HUGIN_TAKEOVER": "${HUGIN_TAKEOVER:-}",
    }

    skill_link = tmp_path / ".omp" / "agent" / "skills" / "hugin-orchestrator"
    assert skill_link.is_symlink()
    assert skill_link.resolve() == Path(result["skill_target"])
    assert (skill_link / "SKILL.md").is_file()


def test_cross_platform_service_renderers(tmp_path: Path) -> None:
    argv = build_serve_argv(
        python_exe="/usr/bin/python3",
        host="127.0.0.1",
        port=18765,
        workspace=tmp_path / "ws",
        db_path=tmp_path / "hugin.sqlite",
        live=True,
    )
    assert "--live" in argv

    plist_bytes = render_macos_plist(
        argv=argv,
        env_path="/opt/homebrew/bin:/usr/bin",
        home_dir=str(tmp_path),
        log_dir=tmp_path / "logs",
    )
    parsed = plistlib.loads(plist_bytes)
    assert parsed["Label"] == MACOS_LABEL
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] is True
    assert parsed["EnvironmentVariables"]["PATH"] == "/opt/homebrew/bin:/usr/bin"

    unit = render_linux_systemd_unit(argv=argv, env_path="/usr/local/bin:/usr/bin")
    assert "ExecStart=" in unit
    assert "Restart=on-failure" in unit
    assert 'Environment="PATH=/usr/local/bin:/usr/bin"' in unit

    win_cmd = render_windows_cmd(argv=argv)
    assert win_cmd.startswith("@echo off")
    assert "--live" in win_cmd
