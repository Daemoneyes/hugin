"""Shared test doubles: a process-backed headless worker and a recording `tern` CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from hugin.adapters import MockAdapter, WorkerRunResult
from hugin.models import Card

WAIT_SECONDS = 10.0
# Far longer than any wait in the tests, so a worker only exits early when the runner stops it.
WORKER_LIFETIME_SECONDS = 60


class HeldWorkerAdapter(MockAdapter):
    """Headless worker double backed by a real process group that runs until it is stopped."""

    def __init__(self) -> None:
        super().__init__()
        self.turns = 0
        self.turn_started = threading.Event()
        self.spawned = threading.Event()
        self.allow_spawn = threading.Event()
        self.allow_spawn.set()
        self.procs: list[subprocess.Popen[str]] = []
        self.after_exit: Callable[[Card], None] | None = None

    def run_card(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool = False,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        self.turns += 1
        self.turn_started.set()
        assert self.allow_spawn.wait(timeout=WAIT_SECONDS)
        proc = subprocess.Popen(
            [sys.executable, "-c", f"import time; time.sleep({WORKER_LIFETIME_SECONDS})"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        self.procs.append(proc)
        if on_spawn is not None:
            on_spawn(proc)
        self.spawned.set()
        out, err = proc.communicate()
        if self.after_exit is not None:
            self.after_exit(card)
        return WorkerRunResult(
            exit_code=proc.returncode,
            commit_sha="held001",
            test_cmd="held-worker",
            summary="held worker exited",
            full_stdout=out,
            full_stderr=err,
        )


@dataclass(slots=True)
class FakeTern:
    log: Path

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def held_worker() -> Iterator[HeldWorkerAdapter]:
    adapter = HeldWorkerAdapter()
    yield adapter
    adapter.allow_spawn.set()
    for proc in adapter.procs:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=WAIT_SECONDS)


@pytest.fixture
def fake_tern(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeTern:
    """Put a recording `tern` first on PATH so no test ever opens a real Tern session."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    log = tmp_path / "tern-calls.jsonl"
    script = bin_dir / "tern"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1] == 'ls':\n"
        "    print('[]')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return FakeTern(log)
