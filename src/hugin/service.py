"""Cross-platform user background service manager for Hugin (macOS launchd, Linux systemd --user, Windows schtasks)."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any

MACOS_LABEL = "com.daemoneye.hugin"
LINUX_UNIT_NAME = "hugin.service"
WINDOWS_TASK_NAME = "HuginServer"
SERVICE_CMD_TIMEOUT_SECONDS = 15.0


def default_log_dir() -> Path:
    return Path.home() / ".local" / "share" / "hugin"


def build_serve_argv(
    *,
    python_exe: str,
    host: str,
    port: int,
    workspace: Path,
    db_path: Path,
    live: bool = True,
) -> list[str]:
    argv = [
        python_exe,
        "-m",
        "hugin.cli",
        "serve",
        "--host",
        host,
        "--port",
        str(port),
        "--workspace",
        str(workspace),
        "--db",
        str(db_path),
    ]
    if live:
        argv.append("--live")
    return argv


def render_macos_plist(
    *,
    argv: list[str],
    env_path: str,
    home_dir: str,
    log_dir: Path,
) -> bytes:
    payload: dict[str, Any] = {
        "Label": MACOS_LABEL,
        "ProgramArguments": argv,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_dir / "server.out.log"),
        "StandardErrorPath": str(log_dir / "server.err.log"),
        "EnvironmentVariables": {
            "PATH": env_path,
            "HOME": home_dir,
        },
    }
    return plistlib.dumps(payload)


def render_linux_systemd_unit(*, argv: list[str], env_path: str) -> str:
    exec_start = " ".join(f'"{a}"' if " " in a else a for a in argv)
    return (
        "[Unit]\n"
        "Description=Hugin Multi-Agent Task Orchestration Server\n"
        "After=network.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"Environment=\"PATH={env_path}\"\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=3\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def render_windows_cmd(*, argv: list[str]) -> str:
    quoted = " ".join(f'"{a}"' for a in argv)
    return f"@echo off\r\n{quoted}\r\n"


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        text=True,
        capture_output=True,
        timeout=SERVICE_CMD_TIMEOUT_SECONDS,
        check=False,
    )


def install_service(
    *,
    host: str,
    port: int,
    workspace: Path,
    db_path: Path,
    live: bool = True,
) -> dict[str, Any]:
    log_dir = default_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    argv = build_serve_argv(
        python_exe=sys.executable,
        host=host,
        port=port,
        workspace=workspace,
        db_path=db_path,
        live=live,
    )
    env_path = os.environ.get("PATH", "")

    if sys.platform == "darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist"
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_bytes(
            render_macos_plist(argv=argv, env_path=env_path, home_dir=str(Path.home()), log_dir=log_dir)
        )
        domain = f"gui/{os.getuid()}"
        _run(["launchctl", "bootout", f"{domain}/{MACOS_LABEL}"])
        boot = _run(["launchctl", "bootstrap", domain, str(plist_path)])
        if boot.returncode != 0:
            raise RuntimeError(f"launchctl bootstrap failed: {(boot.stderr or boot.stdout).strip()}")
        return {
            "platform": "darwin",
            "manager": "launchd",
            "config_path": str(plist_path),
            "log_out": str(log_dir / "server.out.log"),
            "log_err": str(log_dir / "server.err.log"),
            "url": f"http://{host}:{port}",
        }

    if sys.platform.startswith("linux"):
        unit_path = Path.home() / ".config" / "systemd" / "user" / LINUX_UNIT_NAME
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(render_linux_systemd_unit(argv=argv, env_path=env_path), encoding="utf-8")
        _run(["systemctl", "--user", "daemon-reload"])
        en = _run(["systemctl", "--user", "enable", "--now", LINUX_UNIT_NAME])
        if en.returncode != 0:
            raise RuntimeError(f"systemctl enable --now failed: {(en.stderr or en.stdout).strip()}")
        return {
            "platform": "linux",
            "manager": "systemd --user",
            "config_path": str(unit_path),
            "url": f"http://{host}:{port}",
        }

    if sys.platform == "win32":
        cmd_path = log_dir / "hugin-serve.cmd"
        cmd_path.write_text(render_windows_cmd(argv=argv), encoding="utf-8")
        cr = _run(
            [
                "schtasks",
                "/Create",
                "/TN",
                WINDOWS_TASK_NAME,
                "/SC",
                "ONLOGON",
                "/RL",
                "LIMITED",
                "/F",
                "/TR",
                str(cmd_path),
            ]
        )
        if cr.returncode != 0:
            raise RuntimeError(f"schtasks /Create failed: {(cr.stderr or cr.stdout).strip()}")
        _run(["schtasks", "/Run", "/TN", WINDOWS_TASK_NAME])
        return {
            "platform": "win32",
            "manager": "schtasks",
            "config_path": str(cmd_path),
            "url": f"http://{host}:{port}",
        }

    raise RuntimeError(f"Unsupported platform: {sys.platform}")


def service_action(action: str) -> dict[str, Any]:
    """Run status | stop | restart | uninstall on the current OS user service."""
    if sys.platform == "darwin":
        domain = f"gui/{os.getuid()}"
        target = f"{domain}/{MACOS_LABEL}"
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist"
        if action == "status":
            proc = _run(["launchctl", "print", target])
            return {"running": proc.returncode == 0, "detail": (proc.stdout or proc.stderr).splitlines()[:8]}
        if action == "stop":
            proc = _run(["launchctl", "bootout", target])
            return {"ok": proc.returncode == 0, "detail": (proc.stderr or proc.stdout).strip()}
        if action == "restart":
            _run(["launchctl", "kickstart", "-k", target])
            return {"ok": True, "detail": f"restarted {target}"}
        if action == "uninstall":
            _run(["launchctl", "bootout", target])
            if plist_path.exists():
                plist_path.unlink()
            return {"ok": True, "removed": str(plist_path)}

    elif sys.platform.startswith("linux"):
        unit_path = Path.home() / ".config" / "systemd" / "user" / LINUX_UNIT_NAME
        if action == "status":
            proc = _run(["systemctl", "--user", "is-active", LINUX_UNIT_NAME])
            return {"running": proc.returncode == 0, "detail": proc.stdout.strip()}
        if action == "stop":
            proc = _run(["systemctl", "--user", "stop", LINUX_UNIT_NAME])
            return {"ok": proc.returncode == 0, "detail": proc.stderr.strip()}
        if action == "restart":
            proc = _run(["systemctl", "--user", "restart", LINUX_UNIT_NAME])
            return {"ok": proc.returncode == 0, "detail": proc.stderr.strip()}
        if action == "uninstall":
            _run(["systemctl", "--user", "disable", "--now", LINUX_UNIT_NAME])
            if unit_path.exists():
                unit_path.unlink()
            _run(["systemctl", "--user", "daemon-reload"])
            return {"ok": True, "removed": str(unit_path)}

    elif sys.platform == "win32":
        if action == "status":
            proc = _run(["schtasks", "/Query", "/TN", WINDOWS_TASK_NAME])
            return {"running": proc.returncode == 0, "detail": proc.stdout.strip()}
        if action == "stop":
            proc = _run(["schtasks", "/End", "/TN", WINDOWS_TASK_NAME])
            return {"ok": proc.returncode == 0, "detail": proc.stderr.strip()}
        if action == "restart":
            _run(["schtasks", "/End", "/TN", WINDOWS_TASK_NAME])
            proc = _run(["schtasks", "/Run", "/TN", WINDOWS_TASK_NAME])
            return {"ok": proc.returncode == 0, "detail": proc.stderr.strip()}
        if action == "uninstall":
            proc = _run(["schtasks", "/Delete", "/TN", WINDOWS_TASK_NAME, "/F"])
            return {"ok": proc.returncode == 0, "detail": proc.stderr.strip()}

    raise ValueError(f"Unsupported action '{action}' on platform '{sys.platform}'")
