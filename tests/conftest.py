"""Shared test doubles: a stateful fake `tern` CLI and harness workers that never touch host state."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from hugin.adapters import InteractiveHarnessAdapter, MockAdapter, WorkerRunResult
from hugin.models import Card
from hugin.store import BoardStore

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


_FAKE_TERN = '''#!{python}
import json, sys
from pathlib import Path

root = Path({root!r})
state_path = root / "state.json"
args = sys.argv[1:]
with (root / "calls.jsonl").open("a") as log:
    log.write(json.dumps(args) + "\\n")
state = json.loads(state_path.read_text())
if state["down"]:
    sys.exit("tern ls: no Tern is running")


def save():
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(state_path)


# Like the real CLI, listings and commands see one window (default: the first, keyed "").
window = ""
if "--window" in args and "--" not in args:
    at = args.index("--window")
    window = args[at + 1]
    del args[at : at + 2]
shown = {{n: b for n, b in state["sessions"].items() if b["window"] == window}}


def owner(block_id):
    for name, b in shown.items():
        if str(b["id"]) == block_id:
            return name
        if any(str(tab["id"]) == block_id for tab in b.get("tab_blocks", [])):
            return name
    return None


if args[0] == "inspect":
    sessions = []
    panes = []
    for n, b in shown.items():
        sessions.append({{"name": n, "tabs": [{{"blocks": [b] + b.get("tab_blocks", [])}}], "parked": []}})
    for b in state["sessions"].values():
        panes.extend({{"pane": tab["id"], "exited": tab["exited"]}} for tab in [b] + b.get("tab_blocks", []))
    clients = [{{"window": w}} for w in sorted({{b["window"] for b in state["sessions"].values()}} | {{""}})]
    print(json.dumps({{"sessions": sessions, "panes": panes, "clients": clients}}))
elif args[:2] == ["new", "session"]:
    name = args[2]
    if name in shown:
        sys.exit("tern new: a session is already called " + name)
    split = args.index("--")
    state["next_id"] += 1
    state["sessions"][name] = {{
        "id": state["next_id"],
        "window": window,
        "exited": None,
        "argv": args[split + 1:],
        "options": args[3:split],
        "tab_blocks": [],
    }}
    save()
    print(json.dumps({{"block": state["next_id"]}}))
elif args[:2] == ["new", "tab"]:
    name = args[2]
    if name not in shown:
        sys.exit("tern new tab: no session is called " + name)
    split = args.index("--")
    state["next_id"] += 1
    block = {{
        "id": state["next_id"],
        "window": window,
        "exited": None,
        "argv": args[split + 1:],
        "options": args[3:split],
    }}
    state["sessions"][name]["tab_blocks"].append(block)
    save()
    print(json.dumps({{"block": state["next_id"]}}))
elif args[0] == "focus":
    if owner(args[1]) is None:
        sys.exit("tern focus: no block is called " + args[1])
elif args[0] == "close":
    name = owner(args[1])
    if name is None:
        sys.exit("tern close: no block is called " + args[1])
    session = state["sessions"][name]
    if str(session["id"]) == args[1]:
        del state["sessions"][name]
    else:
        session["tab_blocks"] = [b for b in session.get("tab_blocks", []) if str(b["id"]) != args[1]]
    save()
elif args[:2] == ["kill", "session"]:
    if args[2] not in shown:
        sys.exit("tern kill: no session is called " + args[2])
    del state["sessions"][args[2]]
    save()
else:
    sys.exit("fake tern: unsupported " + " ".join(args))
'''


@pytest.fixture(autouse=True)
def outside_worker_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests run inside a Hugin worker too; its card identity must not leak into MCP calls."""
    monkeypatch.delenv("HUGIN_CARD_ID", raising=False)
    monkeypatch.delenv("HUGIN_TAKEOVER", raising=False)


@pytest.fixture(autouse=True)
def reset_tern_inspect_cache() -> Iterator[None]:
    from hugin.sessions import _reset_tern_inspect_cache

    _reset_tern_inspect_cache()
    yield
    _reset_tern_inspect_cache()


class FakeTern:
    """Controls the fake CLI's state the way a human and the daemon would."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir(parents=True)
        self._state_path = root / "state.json"
        self._write({"down": False, "next_id": 100, "sessions": {}})
        (root / "calls.jsonl").write_text("", encoding="utf-8")
        script = self.bin_dir / "tern"
        script.write_text(_FAKE_TERN.format(python=sys.executable, root=str(root)), encoding="utf-8")
        script.chmod(0o755)

    def _read(self) -> dict[str, Any]:
        state: dict[str, Any] = json.loads(self._state_path.read_text(encoding="utf-8"))
        return state

    def _write(self, state: dict[str, Any]) -> None:
        tmp = self._state_path.with_suffix(".tmp-test")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(self._state_path)

    def set_down(self) -> None:
        state = self._read()
        state["down"] = True
        self._write(state)
        from hugin.sessions import _reset_tern_inspect_cache

        _reset_tern_inspect_cache()

    def session(self, name: str) -> dict[str, Any] | None:
        found: dict[str, Any] | None = self._read()["sessions"].get(name)
        return found

    def close_session(self, name: str) -> None:
        state = self._read()
        del state["sessions"][name]
        self._write(state)
        from hugin.sessions import _reset_tern_inspect_cache

        _reset_tern_inspect_cache()

    def move_to_window(self, name: str, window: str) -> None:
        state = self._read()
        state["sessions"][name]["window"] = window
        self._write(state)
        from hugin.sessions import _reset_tern_inspect_cache

        _reset_tern_inspect_cache()

    def exit_process(self, name: str, status: int) -> None:
        state = self._read()
        state["sessions"][name]["exited"] = status
        self._write(state)
        from hugin.sessions import _reset_tern_inspect_cache

        _reset_tern_inspect_cache()

    def finish_turn(self, name: str, *, text: str = "", stop_reason: str = "stop", error: str = "") -> None:
        """Do what the harness's turn-report hook does when a turn ends."""
        found = self.session(name)
        assert found is not None, f"no session {name}"
        flag = "--hugin-turn-report="
        report = Path(next(a for a in found["argv"] if a.startswith(flag)).removeprefix(flag))
        tmp = report.with_suffix(".tmp")
        tmp.write_text(json.dumps({"stop_reason": stop_reason, "text": text, "error": error}), encoding="utf-8")
        tmp.replace(report)

    def calls(self) -> list[list[str]]:
        lines = (self.root / "calls.jsonl").read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]


class FakeInteractiveAdapter(InteractiveHarnessAdapter):
    """Harness double with both a headless turn and an interactive session form."""

    name = "fake"

    def __init__(self, *, headless_argv: list[str] | None = None) -> None:
        self._headless_argv = headless_argv
        self.spawned: list[subprocess.Popen[str]] = []

    @property
    def live(self) -> bool:
        return True

    def build_command(self, card: Card, *, cwd: str, prompt: str, resume: bool = False) -> list[str]:
        return ["fake-agent", "-p", prompt]

    def build_takeover_command(self, card: Card) -> list[str]:
        return ["fake-agent", f"--resume={card.session_id}"]

    def session_command(self, card: Card, *, prompt: str, resume: bool, report_path: Path) -> list[str]:
        mode = "--resume" if resume else "--session-id"
        return ["fake-agent", f"{mode}={card.session_id}", f"--hugin-turn-report={report_path}", prompt]

    def turn_result(self, *, cwd: str, exit_code: int, stdout: str, stderr: str) -> WorkerRunResult:
        return WorkerRunResult(
            exit_code=exit_code,
            commit_sha="fake001",
            test_cmd="fake-session",
            summary=stdout or stderr,
            stderr_tail=stderr,
            full_stdout=stdout,
            full_stderr=stderr,
        )

    def run_card(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool = False,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        if self._headless_argv is None:
            return self.turn_result(cwd=cwd, exit_code=0, stdout="headless report", stderr="")
        proc = subprocess.Popen(self._headless_argv, text=True, start_new_session=True)
        self.spawned.append(proc)
        if on_spawn is not None:
            on_spawn(proc)
        proc.wait()
        return self.turn_result(cwd=cwd, exit_code=proc.returncode, stdout="", stderr="")


_FAKE_OVNFS = '''#!{python}
import json, shutil, sys, time
from pathlib import Path

root = Path({root!r})
state_path = root / "state.json"
args = sys.argv[1:]
state = json.loads(state_path.read_text())
MARK = "<<<<<<<"


def log(event):
    with (root / "events.log").open("a") as handle:
        handle.write(event + "\\n")


def save():
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(state_path)


def tree(base):
    files = (p for p in Path(base).rglob("*") if p.is_file() and ".git" not in p.relative_to(base).parts)
    return {{p.relative_to(base).as_posix(): p.read_text() for p in files}}


verb = args[0]
if verb == "ls":
    print(json.dumps({{"checkouts": [{{"name": n, "path": c["path"]}} for n, c in state["checkouts"].items()]}}))
elif verb == "new":
    name, source = args[args.index("--name") + 1], args[1]
    path = root / "checkouts" / name
    shutil.copytree(source, path)
    state["checkouts"][name] = {{"path": str(path), "source": source, "base": tree(source), "pending": []}}
    save()
    print(path)
elif verb == "rm":
    found = state["checkouts"].pop(args[1], None)
    if found is None:
        sys.exit("not_found")
    shutil.rmtree(found["path"])
    save()
elif verb == "diff":
    checkout = state["checkouts"][args[1]]
    ours, base = tree(checkout["path"]), checkout["base"]
    changed = sorted(rel for rel in set(ours) | set(base) if ours.get(rel) != base.get(rel))
    if "--name-only" in args:
        print("\\n".join(changed))
    elif "-p" in args:
        print("\\n".join(f"--- a/{{rel}}\\n+++ b/{{rel}}\\n+{{ours.get(rel, '')}}" for rel in changed))
elif verb in ("apply", "pull"):
    if state["broken"]:
        sys.exit("daemon unavailable")
    name, dry = args[1], "--dry-run" in args
    checkout = state["checkouts"][name]
    path, source = Path(checkout["path"]), Path(checkout["source"])
    ours, theirs, base = tree(path), tree(source), checkout["base"]
    conflicts, applied = [], []
    if verb == "apply":
        log("apply-start " + name)
        time.sleep(state["apply_delay"])
    for rel in sorted(set(ours) | set(theirs)):
        mine, other = ours.get(rel), theirs.get(rel)
        pending = rel in checkout["pending"] and MARK in (mine or "")
        if pending:
            conflicts.append({{"path": rel, "reason": "conflict markers are not resolved", "markers": True}})
        elif verb == "apply" and mine != base.get(rel) and mine != other:
            if other == base.get(rel):
                applied.append(rel)
            else:
                conflicts.append({{"path": rel, "reason": "changed on both sides", "markers": True}})
        elif verb == "pull" and other != base.get(rel):
            if mine != base.get(rel) and mine != other:
                conflicts.append({{"path": rel, "reason": "changed on both sides", "markers": True}})
                if not dry:
                    (path / rel).write_text(f"<<<<<<< checkout\\n{{mine}}=======\\n{{other}}>>>>>>> folder\\n")
                    checkout["pending"].append(rel)
            elif not dry and mine == base.get(rel):
                (path / rel).write_text(other)
            if not dry:
                base[rel] = other
    if verb == "apply" and not conflicts:
        for rel in applied:
            (source / rel).write_text(ours[rel])
            base[rel] = ours[rel]
    save()
    if verb == "apply":
        log("apply-end " + name)
    print(json.dumps({{
        "applied": [{{"path": rel}} for rel in applied], "merged": [], "conflicts": conflicts,
    }}))
    sys.exit(1 if conflicts else 0)
else:
    sys.exit("fake ovnfs: unsupported " + " ".join(args))
'''


class FakeOvnfs:
    """A text-only `ovnfs` double: copy checkouts, atomic apply, and marker-writing pull."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir(parents=True)
        self._write({"checkouts": {}, "broken": False, "apply_delay": 0})
        script = self.bin_dir / "ovnfs"
        script.write_text(_FAKE_OVNFS.format(python=sys.executable, root=str(root)), encoding="utf-8")
        script.chmod(0o755)

    def _write(self, state: dict[str, Any]) -> None:
        (self.root / "state.json").write_text(json.dumps(state), encoding="utf-8")

    def configure(self, **values: Any) -> None:
        state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        state.update(values)
        self._write(state)

    def events(self) -> list[str]:
        log = self.root / "events.log"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


@pytest.fixture
def fake_ovnfs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeOvnfs:
    ovnfs = FakeOvnfs(tmp_path / "fake-ovnfs")
    monkeypatch.setenv("PATH", f"{ovnfs.bin_dir}{os.pathsep}{os.environ['PATH']}")
    return ovnfs


class ConflictWorkerAdapter(MockAdapter):
    """Scripted worker for conflict-resolution turns: resolve, fail, skip-gates, ask, or hold."""

    name = "scripted"

    def __init__(self, store: BoardStore, *, script: list[str], resolved_text: str) -> None:
        super().__init__()
        self.store = store
        self.script = script
        self.resolved_text = resolved_text
        self.prompts: list[str] = []
        self.presets: list[str] = []
        self.cwds: list[str] = []
        self.busy = threading.Event()
        self.release = threading.Event()

    def run_card(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool = False,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        action = self.script[len(self.prompts)]
        self.prompts.append(prompt)
        self.presets.append(card.preset)
        self.cwds.append(cwd)
        if action == "hold":
            self.busy.set()
            self.release.wait(timeout=WAIT_SECONDS)
        if action == "ask":
            self.store.request_feedback(card.id, "Should the cache be kept (A) or removed (B)?")
        if action in ("resolve", "skip-gates"):
            for conflict in card.merge_conflicts:
                (Path(cwd) / conflict.path).write_text(self.resolved_text, encoding="utf-8")
        if action == "resolve":
            self.store.submit_evidence(
                card_id=card.id, commit_sha="non-git", test_cmd="gates", exit_code=0, summary="gates green"
            )
        return super().run_card(card, cwd=cwd, prompt=prompt, resume=resume)


def wait_until(predicate: Callable[[], bool], *, timeout: float = WAIT_SECONDS) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached in time"
        threading.Event().wait(0.01)


@dataclass
class SessionDoubles:
    tern: FakeTern
    adapter_type: type[FakeInteractiveAdapter]
    wait_until: Callable[..., None]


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
    """Put the fake `tern` first on PATH so no test reaches a real Tern daemon."""
    tern = FakeTern(tmp_path / "fake-tern")
    monkeypatch.setenv("PATH", f"{tern.bin_dir}{os.pathsep}{os.environ['PATH']}")
    return tern


@pytest.fixture
def doubles(fake_tern: FakeTern) -> SessionDoubles:
    return SessionDoubles(tern=fake_tern, adapter_type=FakeInteractiveAdapter, wait_until=wait_until)
