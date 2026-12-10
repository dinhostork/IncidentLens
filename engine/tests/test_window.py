import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pytest

from incidentlens import window as win
from incidentlens.cli import main

T0 = datetime(2026, 12, 1, 14, 0, tzinfo=UTC)


class FakeServer:
    """Answers each of the window's queries with prepared rows and keeps what it was sent."""

    def __init__(self, **answers: list[dict]) -> None:
        self.answers = {"environments": [], "edges": [], "services": [], "names": [], "logs": []}
        self.answers.update(answers)
        self.databases = {"otel"}
        self.sent: list[tuple[str, str, dict[str, str]]] = []

    def has_database(self, name: str) -> bool:
        return name in self.databases

    def rows(self, sql: str, params: Mapping[str, str] | None = None) -> list[dict]:
        if "UNION DISTINCT" in sql:
            kind = "environments"
        elif "WITH joined" in sql:
            kind = "edges"
        elif "SELECT DISTINCT ServiceName" in sql:
            kind = "names"
        elif "otel_logs" in sql:
            kind = "logs"
        else:
            kind = "services"
        self.sent.append((kind, sql, dict(params or {})))
        return self.answers[kind]


def stats(bucket: int, requests: int, errors: int, q: list[float]) -> dict:
    # Counts come back as strings: JSONEachRow quotes 64-bit integers.
    return {"bucket": str(bucket), "requests": str(requests), "errors": str(errors), "q": q}


def log_row(**fields: object) -> dict:
    row = {
        "ns": "1796133600123456789",
        "service": "payments",
        "severity_number": 17,
        "severity_text": "ERROR",
        "body": "handler failed",
        "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
        "span_id": "00f067aa0ba902b7",
        "attributes": {"error": "nil pointer"},
        "resource": {"service.name": "payments", "service.version": "1.0.1"},
    }
    row.update(fields)
    return row


def test_window_is_cut_to_whole_buckets() -> None:
    w = win.Window(T0, T0 + timedelta(minutes=15, milliseconds=4), 10)
    assert w.buckets == 90
    assert w.stop == T0 + timedelta(minutes=15)
    assert w.params()["end"] == "2026-12-01 14:15:00.000000"
    assert w.bucket_starts()[:2] == ["2026-12-01T14:00:00.000Z", "2026-12-01T14:00:10.000Z"]


@pytest.mark.parametrize(
    ("start", "end", "bucket", "message"),
    [
        (T0, T0, 10, "end is not after start"),
        (T0, T0 - timedelta(seconds=1), 10, "end is not after start"),
        (T0, T0 + timedelta(seconds=5), 10, "shorter than one bucket"),
        (T0, T0 + timedelta(minutes=1), 0, "bucket is not positive"),
        (T0, T0 + timedelta(days=2), 10, "more than 10000"),
        (T0.replace(tzinfo=None), T0 + timedelta(minutes=1), 10, "start has no time zone"),
    ],
)
def test_window_refuses(start: datetime, end: datetime, bucket: int, message: str) -> None:
    with pytest.raises(win.WindowError, match=message):
        win.Window(start, end, bucket)


def test_iso_ns_keeps_nanoseconds() -> None:
    assert win.iso_ns(1796133600000000001) == "2026-12-01T14:00:00.000000001Z"


def test_log_id_follows_the_documented_recipe() -> None:
    # engine/README.md says how the ID is made, so anyone can recompute it.
    canonical = (
        '[1796133600123456789,"payments","4bf92f3577b34da6a3ce929d0e0e4736","00f067aa0ba902b7",'
        '17,"handler failed",{"error":"nil pointer"},'
        '{"service.name":"payments","service.version":"1.0.1"}]'
    )
    expected = "log_" + hashlib.sha256(canonical.encode()).hexdigest()[:16]
    assert win.log_id(log_row()) == expected


def test_log_id_depends_on_the_record_not_on_map_order() -> None:
    assert win.log_id(log_row()) != win.log_id(log_row(ns="1796133600123456790"))
    assert win.log_id(log_row()) != win.log_id(log_row(resource={"service.name": "payments"}))
    a = log_row(attributes={"a": "1", "b": "2"})
    b = log_row(attributes={"b": "2", "a": "1"})
    assert win.log_id(a) == win.log_id(b)


def test_read_fills_empty_buckets_and_builds_the_graph() -> None:
    server = FakeServer(
        environments=[{"environment": "demo"}],
        edges=[
            {"source": "orders", "target": "payments", **stats(0, 20, 2, [1.5, 3.0, 4.0])},
            {"source": "orders", "target": "payments", **stats(2, 10, 0, [2.0, 2.5, 2.5])},
            {"source": "payments", "target": "postgresql@postgres", **stats(1, 5, 0, [1, 1, 1])},
        ],
        services=[{"service": "payments", **stats(0, 20, 2, [1.0, 2.0, 3.0])}],
        names=[{"service": "orders"}, {"service": "payments"}],
        logs=[log_row(trace_id="", span_id="")],
    )
    out = win.read(server, win.Window(T0, T0 + timedelta(seconds=30), 10))

    assert out["schema"] == "incidentlens.window/v0"
    assert out["window"] == {"start": "2026-12-01T14:00:00.000Z", "end": "2026-12-01T14:00:30.000Z"}
    assert out["environment"] == "demo"
    assert out["graph"]["nodes"] == [
        {"name": "orders", "kind": "service"},
        {"name": "payments", "kind": "service"},
        {"name": "postgresql@postgres", "kind": "external"},
    ]
    assert out["graph"]["edges"] == [
        {"source": "orders", "target": "payments", "requests": 30, "errors": 2},
        {"source": "payments", "target": "postgresql@postgres", "requests": 5, "errors": 0},
    ]
    edge = out["series"]["edges"][0]
    assert edge["requests"] == [20, 0, 10]
    assert edge["rate"] == [2.0, 0.0, 1.0]
    assert edge["error_ratio"] == [0.1, None, 0.0]
    assert edge["p95_ms"] == [3.0, None, 2.5]
    assert out["series"]["services"][0]["p99_ms"] == [3.0, None, None]
    assert len(out["series"]["buckets"]) == 3

    (log,) = out["logs"]
    assert log["id"].startswith("log_")
    assert log["time"] == "2026-12-01T14:00:00.123456789Z"
    assert log["trace_id"] is None and log["span_id"] is None
    assert "resource" not in log

    # Every query after the environment one is filtered to it.
    for kind, sql, params in server.sent[1:]:
        assert "deployment.environment.name" in sql, kind
        assert params["environment"] == "demo"
        assert params["end"] == "2026-12-01 14:00:30.000000"


def test_read_refuses_a_window_with_two_environments() -> None:
    server = FakeServer(environments=[{"environment": "prod"}, {"environment": "demo"}])
    with pytest.raises(win.WindowError, match="'demo', 'prod'"):
        win.read(server, win.Window(T0, T0 + timedelta(minutes=1)))
    assert [kind for kind, _, _ in server.sent] == ["environments"]


def test_read_with_an_environment_does_not_look_for_others() -> None:
    server = FakeServer()
    out = win.read(server, win.Window(T0, T0 + timedelta(minutes=1)), environment="prod")
    assert out["environment"] == "prod"
    assert "environments" not in [kind for kind, _, _ in server.sent]


def test_read_of_an_empty_window() -> None:
    server = FakeServer()
    out = win.read(server, win.Window(T0, T0 + timedelta(minutes=1)))
    assert out["environment"] is None
    assert out["graph"] == {"nodes": [], "edges": []}
    assert "environment" not in server.sent[-1][2]


@pytest.mark.parametrize("database", ["otel; DROP TABLE x", "rec-1", ""])
def test_read_refuses_a_bad_database_name(database: str) -> None:
    with pytest.raises(win.WindowError, match="is not a database name"):
        win.read(FakeServer(), win.Window(T0, T0 + timedelta(minutes=1)), database=database)


def test_read_refuses_a_missing_database() -> None:
    with pytest.raises(win.WindowError, match="no database rec_x"):
        win.read(FakeServer(), win.Window(T0, T0 + timedelta(minutes=1)), database="rec_x")


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--start", "2026-12-01T14:00:00", "--end", "2026-12-01T14:15:00Z"], "time zone"),
        (["--start", "yesterday", "--end", "2026-12-01T14:15:00Z"], "not an RFC 3339 time"),
        (
            ["--start", "2026-12-01T14:00:00Z", "--end", "2026-12-01T14:15:00Z", "--bucket", "1h"],
            "--bucket",
        ),
    ],
)
def test_cli_window_argument_errors(
    args: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["window", *args])
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_cli_window_refusal_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["window", "--start", "2026-12-01T14:15:00Z", "--end", "2026-12-01T14:00:00Z"])
    assert code == 2
    assert "end is not after start" in capsys.readouterr().err
