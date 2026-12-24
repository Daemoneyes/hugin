"""Pluggable CoW workspace isolation providers (ovnfs, git_worktree, direct, or custom command templates)."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from hugin.config import WorkspaceProviderSpec, WorkspacesConfig, load_workspaces_config

WORKSPACE_HASH_LEN = 6
PROVIDER_CMD_TIMEOUT_SECONDS = 30.0
DEFAULT_WORKTREE_ROOT = Path.home() / ".local" / "share" / "hugin" / "worktrees"


@dataclass(slots=True)
class ResolvedWorkspace:
    path: Path
    provider: str
    fallback_note: str = ""


class OvnfsManager:
    """Thin wrapper around the `ovnfs` CLI using daemon JSON state to avoid NFSv3 readdir cache staleness."""

    def __init__(self, *, binary: str = "ovnfs") -> None:
        self.binary = binary

    def is_available(self) -> bool:
        return bool(self.binary) and shutil.which(self.binary) is not None

    def checkout_name(self, card_id: str, base_dir: Path | None = None) -> str:
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in card_id.lower())
        if base_dir is not None:
            ws_hash = hashlib.sha256(str(base_dir.resolve()).encode("utf-8")).hexdigest()[:WORKSPACE_HASH_LEN]
            return f"hugin-{ws_hash}-{safe}"
        return f"hugin-{safe}"

    def _matching_checkouts(self, card_id: str, base_dir: Path | None = None) -> list[Path]:
        base = self.checkout_name(card_id, base_dir)
        legacy_base = self.checkout_name(card_id, None)
        proc = subprocess.run(
            [self.binary, "ls", "--json"],
            text=True,
            capture_output=True,
            timeout=PROVIDER_CMD_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return []
        root = Path.home() / "checkouts"
        matches: list[Path] = []
        prefixes = {base, legacy_base}
        for item in data.get("checkouts", []):
            name = str(item.get("name", ""))
            if any(name == p or name.startswith(f"{p}-r") for p in prefixes):
                raw_path = item.get("path") or item.get("mount_path")
                matches.append(Path(str(raw_path)) if raw_path else (root / name))
        return sorted(matches, key=lambda p: p.name)

    def ensure_checkout(self, base_dir: Path, card_id: str, *, reset: bool = False) -> Path:
        name = self.checkout_name(card_id, base_dir)
        if reset:
            self.remove_checkout(card_id, base_dir)
            name = f"{name}-r{int(time.time() * 1000)}"
        else:
            existing = self.find_checkout_path(card_id, base_dir)
            if existing is not None:
                return existing
        proc = subprocess.run(
            [self.binary, "new", str(base_dir), "--name", name],
            text=True,
            capture_output=True,
            timeout=PROVIDER_CMD_TIMEOUT_SECONDS,
            check=True,
        )
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        if not lines:
            raise RuntimeError(f"ovnfs new returned empty stdout: {proc.stderr}")
        return Path(lines[-1])

    def find_checkout_path(self, card_id: str, base_dir: Path | None = None) -> Path | None:
        matches = self._matching_checkouts(card_id, base_dir)
        return matches[-1] if matches else None

    def diff_stat(self, card_id: str, base_dir: Path | None = None) -> str:
        existing = self.find_checkout_path(card_id, base_dir)
        name = existing.name if existing is not None else self.checkout_name(card_id, base_dir)
        proc = subprocess.run(
            [self.binary, "diff", name, "--stat"],
            text=True,
            capture_output=True,
            timeout=PROVIDER_CMD_TIMEOUT_SECONDS,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def remove_checkout(self, card_id: str, base_dir: Path | None = None) -> None:
        names = [p.name for p in self._matching_checkouts(card_id, base_dir)]
        if not names:
            names = [self.checkout_name(card_id, base_dir)]
        for name in names:
            subprocess.run(
                [self.binary, "rm", name, "--force"],
                text=True,
                capture_output=True,
                timeout=PROVIDER_CMD_TIMEOUT_SECONDS,
                check=False,
            )


class WorkspaceManager:
    """Resolves isolated workspaces via workspaces.toml (ovnfs, git_worktree, custom CoW, or direct)."""

    def __init__(
        self,
        *,
        config: WorkspacesConfig | None = None,
        config_dir: Path | None = None,
        ovnfs: OvnfsManager | None = None,
        worktree_root: Path | None = None,
    ) -> None:
        self.config = config or load_workspaces_config(config_dir)
        self.ovnfs = ovnfs or OvnfsManager()
        self.worktree_root = worktree_root or DEFAULT_WORKTREE_ROOT

    def _is_git_repo(self, path: Path) -> bool:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"],
            text=True,
            capture_output=True,
            timeout=PROVIDER_CMD_TIMEOUT_SECONDS,
            check=False,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "true"

    def _worktree_path(self, base_dir: Path, card_id: str) -> Path:
        name = self.ovnfs.checkout_name(card_id, base_dir)
        return self.worktree_root / name

    def _ensure_git_worktree(self, base_dir: Path, card_id: str, *, reset: bool) -> Path:
        wt_path = self._worktree_path(base_dir, card_id)
        if reset and wt_path.exists():
            subprocess.run(
                ["git", "-C", str(base_dir), "worktree", "remove", "--force", str(wt_path)],
                text=True,
                capture_output=True,
                timeout=PROVIDER_CMD_TIMEOUT_SECONDS,
                check=False,
            )
        if wt_path.exists():
            return wt_path
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", str(base_dir), "worktree", "add", "--detach", str(wt_path), "HEAD"],
            text=True,
            capture_output=True,
            timeout=PROVIDER_CMD_TIMEOUT_SECONDS,
            check=True,
        )
        return wt_path

    def _run_custom_cmd(self, template: list[str], *, base_dir: Path, name: str) -> subprocess.CompletedProcess[str]:
        argv = [arg.format(base_dir=str(base_dir), name=name) for arg in template]
        return subprocess.run(
            argv,
            text=True,
            capture_output=True,
            timeout=PROVIDER_CMD_TIMEOUT_SECONDS,
            check=False,
        )

    def ensure_workspace(
        self,
        *,
        base_dir: Path,
        card_id: str,
        isolation: str,
        reset: bool = False,
    ) -> ResolvedWorkspace:
        if isolation == "host_direct":
            return ResolvedWorkspace(path=base_dir, provider="direct")

        fallback_reasons: list[str] = []
        for pname in self.config.fallback_order:
            spec: WorkspaceProviderSpec | None = self.config.providers.get(pname)
            if spec is None:
                continue
            if spec.kind == "ovnfs":
                mgr = self.ovnfs if spec.binary == self.ovnfs.binary else OvnfsManager(binary=spec.binary)
                if not mgr.is_available():
                    fallback_reasons.append(f"{pname} unavailable")
                    continue
                try:
                    path = mgr.ensure_checkout(base_dir, card_id, reset=reset)
                    return ResolvedWorkspace(
                        path=path,
                        provider=pname,
                        fallback_note="; ".join(fallback_reasons),
                    )
                except Exception as exc:
                    fallback_reasons.append(f"{pname} failed: {exc}")
                    continue

            if spec.kind == "git_worktree":
                if not shutil.which(spec.binary or "git") or not self._is_git_repo(base_dir):
                    fallback_reasons.append(f"{pname} unavailable (not a git repo)")
                    continue
                try:
                    path = self._ensure_git_worktree(base_dir, card_id, reset=reset)
                    return ResolvedWorkspace(
                        path=path,
                        provider=pname,
                        fallback_note="; ".join(fallback_reasons),
                    )
                except Exception as exc:
                    fallback_reasons.append(f"{pname} failed: {exc}")
                    continue

            if spec.kind == "command" and spec.create_cmd:
                if spec.binary and not shutil.which(spec.binary):
                    fallback_reasons.append(f"{pname} binary missing")
                    continue
                name = self.ovnfs.checkout_name(card_id, base_dir)
                if reset and spec.remove_cmd:
                    self._run_custom_cmd(spec.remove_cmd, base_dir=base_dir, name=name)
                proc = self._run_custom_cmd(spec.create_cmd, base_dir=base_dir, name=name)
                lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
                if proc.returncode == 0 and lines:
                    return ResolvedWorkspace(
                        path=Path(lines[-1]),
                        provider=pname,
                        fallback_note="; ".join(fallback_reasons),
                    )
                fallback_reasons.append(f"{pname} failed (rc={proc.returncode})")
                continue

            if spec.kind == "direct":
                return ResolvedWorkspace(
                    path=base_dir,
                    provider="direct",
                    fallback_note="; ".join(fallback_reasons) or "configured direct",
                )

        return ResolvedWorkspace(
            path=base_dir,
            provider="direct",
            fallback_note="; ".join(fallback_reasons) or "no CoW provider configured",
        )

    def diff_stat(self, *, base_dir: Path, card_id: str, provider: str) -> str:
        spec = self.config.providers.get(provider)
        if spec is None:
            return ""
        if spec.kind == "ovnfs":
            return self.ovnfs.diff_stat(card_id, base_dir)
        if spec.kind == "git_worktree":
            wt = self._worktree_path(base_dir, card_id)
            if not wt.exists():
                return ""
            proc = subprocess.run(
                ["git", "-C", str(wt), "diff", "--stat"],
                text=True,
                capture_output=True,
                timeout=PROVIDER_CMD_TIMEOUT_SECONDS,
                check=False,
            )
            return proc.stdout.strip() if proc.returncode == 0 else ""
        if spec.kind == "command" and spec.diff_cmd:
            name = self.ovnfs.checkout_name(card_id, base_dir)
            proc = self._run_custom_cmd(spec.diff_cmd, base_dir=base_dir, name=name)
            return proc.stdout.strip() if proc.returncode == 0 else ""
        return ""

    def remove_workspace(self, *, base_dir: Path, card_id: str, provider: str) -> None:
        spec = self.config.providers.get(provider)
        if spec is None or spec.kind == "direct":
            return
        if spec.kind == "ovnfs":
            self.ovnfs.remove_checkout(card_id, base_dir)
        elif spec.kind == "git_worktree":
            wt = self._worktree_path(base_dir, card_id)
            if wt.exists():
                subprocess.run(
                    ["git", "-C", str(base_dir), "worktree", "remove", "--force", str(wt)],
                    text=True,
                    capture_output=True,
                    timeout=PROVIDER_CMD_TIMEOUT_SECONDS,
                    check=False,
                )
        elif spec.kind == "command" and spec.remove_cmd:
            name = self.ovnfs.checkout_name(card_id, base_dir)
            self._run_custom_cmd(spec.remove_cmd, base_dir=base_dir, name=name)
