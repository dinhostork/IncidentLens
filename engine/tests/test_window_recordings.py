"""The window queries against published recordings loaded into ClickHouse.

Run with make test-recordings after make check-recordings (CI does both).
"""

import json
import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from incidentlens import window as win
from incidentlens.cli import main
from incidentlens.clickhouse import ClickHouse
from incidentlens.recording.recording import database_name

pytestmark = pytest.mark.recordings

ROOT = Path(__file__).resolve().parents[2]

DEMO_EDGES = {
    ("gateway", "catalog"),
    ("gateway", "orders"),
    ("orders", "catalog"),
    ("orders", "payments"),
    ("orders", "postgresql@postgres"),
    ("payments", "postgresql@postgres"),
    ("catalog", "postgresql@postgres"),
    ("catalog", "redis@redis"),
}


def recording(scenario: str) -> dict[str, Any]:
    """recording.json of the published recording of a scenario."""
    lines = (ROOT / "bench" / "recordings.sha256").read_text().splitlines()
    (name,) = [f for _, f in (x.split() for x in lines if x) if f.startswith(f"{scenario}-2")]
    path = ROOT / "recordings" / name.removesuffix(".tar") / "recording.json"
    return json.loads(path.read_text())


def step(doc: dict[str, Any], name: str) -> datetime:
    (t,) = [s["time"] for s in doc["run"]["steps"] if s["step"] == name]
    return datetime.fromisoformat(t)


def read(doc: dict[str, Any]) -> tuple[dict[str, Any], float]:
    run_window = doc["run"]["window"]
    w = win.Window(
        datetime.fromisoformat(run_window["start"]), datetime.fromisoformat(run_window["end"])
    )
    started = time.monotonic()
    out = win.read(ClickHouse.from_env(), w, database=database_name(doc["id"]))
    return out, time.monotonic() - started


@pytest.fixture(scope="module")
def db_latency() -> tuple[dict[str, Any], dict[str, Any], float]:
    doc = recording("payments-db-latency")
    return (doc, *read(doc))


@pytest.fixture(scope="module")
def bad_deploy() -> tuple[dict[str, Any], dict[str, Any], float]:
    doc = recording("payments-bad-deploy")
    return (doc, *read(doc))


def edge(out: dict[str, Any], source: str, target: str) -> dict[str, Any]:
    (e,) = [e for e in out["series"]["edges"] if (e["source"], e["target"]) == (source, target)]
    return e


def p95_before_after(out: dict[str, Any], series: dict[str, Any], at: datetime) -> tuple:
    """Median of the bucket p95s before `at`, and from the first whole bucket after it."""
    starts = [datetime.fromisoformat(b) for b in out["series"]["buckets"]]
    before = [p for s, p in zip(starts, series["p95_ms"], strict=True) if s < at and p is not None]
    after = [p for s, p in zip(starts, series["p95_ms"], strict=True) if s > at and p is not None]
    return statistics.median(before), statistics.median(after)


def test_graph_has_the_demo_edges(db_latency: tuple) -> None:
    _, out, _ = db_latency
    assert out["environment"] == "demo"
    assert {(e["source"], e["target"]) for e in out["graph"]["edges"]} == DEMO_EDGES
    kinds = {n["name"]: n["kind"] for n in out["graph"]["nodes"]}
    assert kinds == {
        "gateway": "service",
        "catalog": "service",
        "orders": "service",
        "payments": "service",
        "postgresql@postgres": "external",
        "redis@redis": "external",
    }


def test_payments_to_postgres_slows_down_and_catalog_to_postgres_does_not(
    db_latency: tuple,
) -> None:
    doc, out, _ = db_latency
    fault = step(doc, "fault_applied")
    before, after = p95_before_after(out, edge(out, "payments", "postgresql@postgres"), fault)
    assert after > 100 * before, (before, after)  # the scenario adds 800 ms to every query
    before, after = p95_before_after(out, edge(out, "catalog", "postgresql@postgres"), fault)
    assert after < 2 * before, (before, after)


def test_a_15_minute_window_takes_a_few_seconds(db_latency: tuple) -> None:
    _, out, elapsed = db_latency
    assert len(out["series"]["buckets"]) == 90
    assert elapsed < 5


def test_calls_that_got_no_answer_stay_on_their_edge(bad_deploy: tuple) -> None:
    # While payments restarts with the new version, a few calls from orders fail
    # before reaching it and have no server span. They belong to orders -> payments,
    # not to a node of their own.
    _, out, _ = bad_deploy
    assert {(e["source"], e["target"]) for e in out["graph"]["edges"]} == DEMO_EDGES
    (to_payments,) = [g for g in out["graph"]["edges"] if g["target"] == "payments"]
    (payments,) = [s for s in out["series"]["services"] if s["service"] == "payments"]
    assert to_payments["errors"] > sum(payments["errors"]) > 0


def test_error_logs(bad_deploy: tuple) -> None:
    _, out, _ = bad_deploy
    logs = out["logs"]
    assert logs
    assert all(x["severity_number"] >= win.WARN for x in logs)
    assert len({x["id"] for x in logs}) == len(logs)
    assert {x["body"] for x in logs if x["service"] == "payments"} == {"handler failed"}


def test_cli(capsys: pytest.CaptureFixture[str]) -> None:
    doc = recording("payments-db-latency")
    run_window = doc["run"]["window"]
    args = ["window", "--start", run_window["start"], "--end", run_window["end"]]
    assert main([*args, "--database", database_name(doc["id"])]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == "incidentlens.window/v0"
    assert out["database"] == database_name(doc["id"])
