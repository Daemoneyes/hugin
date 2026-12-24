"""Smoke benchmark test covering WaitBench-inspired B1-B6 invariants."""

from __future__ import annotations

from hugin.bench import run_smoke_suite


def test_b1_to_b6_smoke_benchmark_passes() -> None:
    report = run_smoke_suite()
    assert report["all_passed"] is True
    for key in ("B1", "B2", "B3", "B4", "B5", "B6"):
        assert report["suites"][key]["passed"] is True
