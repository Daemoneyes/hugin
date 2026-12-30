"""Regression test ensuring transient DB errors do not kill hugin-scheduler."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

from hugin.config import RuntimeSettings
from hugin.server import HuginHTTPServer
from hugin.store import BoardStore


def test_scheduler_loop_survives_transient_errors() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "hugin.sqlite"
        store = BoardStore(db)
        settings = RuntimeSettings(scheduler_poll_seconds=0.2, maintenance_interval_seconds=10.0)
        dispatch_calls = threading.Event()
        call_count = 0

        class _FakeRunner:
            on_update = None

            def dispatch_unclaimed_running_cards(self) -> int:
                nonlocal call_count
                call_count += 1
                if call_count >= 2:
                    dispatch_calls.set()
                return 0

        server = HuginHTTPServer(
            ("127.0.0.1", 0),
            store=store,
            runner=_FakeRunner(),  # type: ignore[arg-type]
            settings=settings,
            enable_scheduler=False,
            reconcile_on_start=False,
        )
        try:
            with mock.patch.object(
                store,
                "run_maintenance",
                side_effect=sqlite3.OperationalError("database is locked"),
            ):
                t = threading.Thread(target=server._scheduler_loop, daemon=True)
                t.start()
                assert dispatch_calls.wait(timeout=3.0), "scheduler stopped after run_maintenance error"
                assert t.is_alive(), "hugin-scheduler thread exited after transient OperationalError"
                server._stop_event.set()
                t.join(timeout=2.0)
                assert not t.is_alive()
                time.sleep(0.01)
        finally:
            server.server_close()
            store.close()
