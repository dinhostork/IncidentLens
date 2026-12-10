"""What a time window holds: the service graph, series per service and per edge, error logs.

Read from the tables the Collector's ClickHouse exporter creates, in the database
given: the stack's `otel`, or a loaded recording. The output is
incidentlens.window/v0, described in engine/README.md. It is not stable yet.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

SCHEMA = "incidentlens.window/v0"

QUANTILES = (0.5, 0.95, 0.99)
# SeverityNumber: 13 to 16 is warning, 17 and above is error.
WARN = 13
MAX_BUCKETS = 10_000
# How far outside the window a server span is still looked for as the child of a
# client span in it: a call made just before the end, or clocks that disagree.
JOIN_SLACK = 60

_DATABASE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_IN_WINDOW = "Timestamp >= {start:DateTime64(6, 'UTC')} AND Timestamp < {end:DateTime64(6, 'UTC')}"
_BUCKET = "intDiv(toUnixTimestamp64Nano(Timestamp) - {start_ns:Int64}, {bucket_ns:Int64})"
_STATS = (
    "toUInt64(count()) AS requests, toUInt64(countIf(StatusCode = 'Error')) AS errors,"
    f" arrayMap(x -> x / 1e6, quantilesExact({', '.join(map(str, QUANTILES))})(Duration)) AS q"
)


class WindowError(Exception):
    """The window cannot be read as asked."""


class Server(Protocol):
    """What reading a window needs from ClickHouse. The real one is clickhouse.ClickHouse."""

    def rows(self, sql: str, params: Mapping[str, str] | None = None) -> list[dict]: ...

    def has_database(self, name: str) -> bool: ...


def _ns(t: datetime) -> int:
    return (t - _EPOCH) // timedelta(microseconds=1) * 1000


def iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def iso_ns(ns: int) -> str:
    """RFC 3339 with all nine digits, which a datetime cannot hold."""
    seconds, frac = divmod(ns, 1_000_000_000)
    whole = datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{whole}.{frac:09d}Z"


@dataclass(frozen=True)
class Window:
    """From start to end, cut to a whole number of buckets.

    A partial last bucket would turn one request in a few milliseconds into a
    rate spike, so the window ends where the last whole bucket does (`stop`).
    """

    start: datetime
    end: datetime
    bucket: int = 10  # seconds

    def __post_init__(self) -> None:
        for name in ("start", "end"):
            if getattr(self, name).tzinfo is None:
                raise WindowError(f"{name} has no time zone")
        if self.end <= self.start:
            raise WindowError("end is not after start")
        if self.bucket <= 0:
            raise WindowError("bucket is not positive")
        if self.buckets == 0:
            raise WindowError(f"the window is shorter than one bucket ({self.bucket}s)")
        if self.buckets > MAX_BUCKETS:
            raise WindowError(
                f"{self.buckets} buckets of {self.bucket}s, more than {MAX_BUCKETS}:"
                " use a shorter window or larger buckets"
            )

    @property
    def buckets(self) -> int:
        return (self.end - self.start) // timedelta(seconds=self.bucket)

    @property
    def stop(self) -> datetime:
        return self.start + self.buckets * timedelta(seconds=self.bucket)

    def bucket_starts(self) -> list[str]:
        return [iso(self.start + timedelta(seconds=i * self.bucket)) for i in range(self.buckets)]

    def params(self) -> dict[str, str]:
        def fmt(t: datetime) -> str:
            return t.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")

        return {
            "start": fmt(self.start),
            "end": fmt(self.stop),
            "start_ns": str(_ns(self.start)),
            "bucket_ns": str(self.bucket * 1_000_000_000),
            "slack": str(JOIN_SLACK),
        }


def _env(alias: str = "") -> str:
    # deployment.environment.name replaced deployment.environment in semconv 1.27.
    attrs = f"{alias}ResourceAttributes"
    return (
        f"if(mapContains({attrs}, 'deployment.environment.name'),"
        f" {attrs}['deployment.environment.name'], {attrs}['deployment.environment'])"
    )


def _env_filter(filtered: bool, alias: str = "") -> str:
    return f" AND {_env(alias)} = {{environment:String}}" if filtered else ""


def _traces(database: str) -> str:
    return f"{database}.otel_traces"


def environments(server: Server, database: str, window: Window) -> list[str]:
    """The environments that have spans or logs in the window."""
    rows = server.rows(
        f"SELECT {_env()} AS environment FROM {_traces(database)} WHERE {_IN_WINDOW}"
        f" UNION DISTINCT"
        f" SELECT {_env()} AS environment FROM {database}.otel_logs WHERE {_IN_WINDOW}",
        window.params(),
    )
    return sorted(r["environment"] for r in rows)


def _edges_sql(database: str, env: bool) -> str:
    # A client span's target is the service of the server span that has it as
    # parent. Without one (a database, an uninstrumented callee, or a call that
    # never got an answer) it is named from the client span's attributes, as in
    # docs/telemetry-conventions.md. When that name is only server.address, and
    # other calls from the same service to the same address did reach a server
    # span, they name it: otherwise a callee that is restarting would show up as a
    # second node next to itself, holding exactly the failed calls.
    return f"""
WITH joined AS (
    SELECT
        c.ServiceName AS source,
        c.Timestamp AS Timestamp,
        c.Duration AS Duration,
        c.StatusCode AS StatusCode,
        s.ServiceName AS callee,
        c.SpanAttributes['server.address'] AS address,
        multiIf(
            c.SpanAttributes['server.service.name'] != '',
                c.SpanAttributes['server.service.name'],
            c.SpanAttributes['peer.service'] != '', c.SpanAttributes['peer.service'],
            c.SpanAttributes['db.system.name'] != '' AND address != '',
                concat(c.SpanAttributes['db.system.name'], '@', address),
            address
        ) AS named,
        named = address AS by_address
    FROM {_traces(database)} AS c
    LEFT ANY JOIN (
        SELECT TraceId, ParentSpanId, ServiceName
        FROM {_traces(database)}
        WHERE Timestamp >= {{start:DateTime64(6, 'UTC')}} - toIntervalSecond({{slack:UInt32}})
          AND Timestamp < {{end:DateTime64(6, 'UTC')}} + toIntervalSecond({{slack:UInt32}})
          AND SpanKind IN ('Server', 'Consumer') AND ParentSpanId != ''{_env_filter(env)}
    ) AS s ON s.TraceId = c.TraceId AND s.ParentSpanId = c.SpanId
    WHERE {_IN_WINDOW.replace("Timestamp", "c.Timestamp")}
      AND c.SpanKind IN ('Client', 'Producer'){_env_filter(env, "c.")}
),
by_address AS (
    SELECT source, address, argMax(callee, (n, callee)) AS service
    FROM (
        SELECT source, address, callee, count() AS n
        FROM joined
        WHERE callee != '' AND by_address AND address != ''
        GROUP BY source, address, callee
    )
    GROUP BY source, address
)
SELECT
    j.source AS source,
    multiIf(
        j.callee != '', j.callee,
        j.by_address AND a.service != '', a.service,
        j.named != '', j.named,
        'unknown'
    ) AS target,
    {_BUCKET} AS bucket,
    {_STATS}
FROM joined AS j
LEFT ANY JOIN by_address AS a
    ON a.source = j.source AND a.address = j.address AND j.by_address
GROUP BY source, target, bucket
SETTINGS join_use_nulls = 0
"""


def _services_sql(database: str, env: bool) -> str:
    return f"""
SELECT ServiceName AS service, {_BUCKET} AS bucket, {_STATS}
FROM {_traces(database)}
WHERE {_IN_WINDOW} AND SpanKind IN ('Server', 'Consumer'){_env_filter(env)}
GROUP BY service, bucket
"""


def _names_sql(database: str, env: bool) -> str:
    return (
        f"SELECT DISTINCT ServiceName AS service FROM {_traces(database)}"
        f" WHERE {_IN_WINDOW}{_env_filter(env)}"
    )


def _logs_sql(database: str, env: bool) -> str:
    return f"""
SELECT
    toString(toUnixTimestamp64Nano(Timestamp)) AS ns,
    ServiceName AS service,
    SeverityNumber AS severity_number,
    SeverityText AS severity_text,
    Body AS body,
    TraceId AS trace_id,
    SpanId AS span_id,
    LogAttributes AS attributes,
    ResourceAttributes AS resource
FROM {database}.otel_logs
WHERE {_IN_WINDOW} AND SeverityNumber >= {WARN}{_env_filter(env)}
ORDER BY Timestamp, ServiceName
"""


def log_id(row: Mapping[str, Any]) -> str:
    """A stable ID for a log record, which the exporter's otel_logs does not have.

    The first 16 hex digits of the SHA-256 of a JSON array of the record's
    timestamp in nanoseconds, service, trace ID, span ID, severity number, body,
    attributes and resource attributes (keys sorted, no spaces, UTF-8). Records
    that agree on all of these are the same record as far as anyone can tell.
    """
    fields = [
        int(row["ns"]),
        row["service"],
        row["trace_id"],
        row["span_id"],
        int(row["severity_number"]),
        row["body"],
        row["attributes"],
        row["resource"],
    ]
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "log_" + hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _series(window: Window, rows: list[dict]) -> dict[str, list]:
    """Per-bucket arrays for one service or edge. Buckets with no requests have rate 0
    and no error ratio or latency."""
    n = window.buckets
    requests, errors = [0] * n, [0] * n
    quantiles: list[list[float | None]] = [[None] * n for _ in QUANTILES]
    for r in rows:
        i = int(r["bucket"])
        requests[i], errors[i] = int(r["requests"]), int(r["errors"])
        for k, v in enumerate(r["q"]):
            quantiles[k][i] = round(float(v), 3)
    out: dict[str, list] = {
        "requests": requests,
        "errors": errors,
        "rate": [round(x / window.bucket, 3) for x in requests],
        "error_ratio": [
            round(errors[i] / requests[i], 4) if requests[i] else None for i in range(n)
        ],
    }
    for q, values in zip(QUANTILES, quantiles, strict=True):
        out[f"p{round(q * 100)}_ms"] = values
    return out


def _group(rows: list[dict], *keys: str) -> dict[tuple[str, ...], list[dict]]:
    groups: dict[tuple[str, ...], list[dict]] = {}
    for r in rows:
        groups.setdefault(tuple(r[k] for k in keys), []).append(r)
    return dict(sorted(groups.items()))


def read(
    server: Server, window: Window, *, database: str = "otel", environment: str | None = None
) -> dict[str, Any]:
    """Everything in incidentlens.window/v0 for the window.

    Without an environment, the window's only one is used. A window that holds more
    than one is refused, since their services would be merged.
    """
    if not _DATABASE.match(database):
        raise WindowError(f"{database!r} is not a database name")
    if not server.has_database(database):
        raise WindowError(f"no database {database} in ClickHouse")
    if environment is None:
        found = environments(server, database, window)
        if len(found) > 1:
            names = ", ".join(repr(e) for e in found)
            raise WindowError(
                f"the window holds more than one environment ({names}): pick one with --environment"
            )
        environment = found[0] if found else None

    params = window.params()
    env = environment is not None
    if env:
        params["environment"] = environment

    edge_rows = server.rows(_edges_sql(database, env), params)
    service_rows = server.rows(_services_sql(database, env), params)
    names = {r["service"] for r in server.rows(_names_sql(database, env), params)}
    log_rows = server.rows(_logs_sql(database, env), params)

    edges = [
        {"source": source, "target": target, **_series(window, rows)}
        for (source, target), rows in _group(edge_rows, "source", "target").items()
    ]
    services = [
        {"service": service, **_series(window, rows)}
        for (service,), rows in _group(service_rows, "service").items()
    ]
    nodes = names | {e["source"] for e in edges} | {e["target"] for e in edges}
    logs = [
        {
            "id": log_id(r),
            "time": iso_ns(int(r["ns"])),
            "service": r["service"],
            "severity_number": int(r["severity_number"]),
            "severity_text": r["severity_text"],
            "body": r["body"],
            "trace_id": r["trace_id"] or None,
            "span_id": r["span_id"] or None,
            "attributes": r["attributes"],
        }
        for r in log_rows
    ]
    logs.sort(key=lambda x: (x["time"], x["service"], x["id"]))

    return {
        "schema": SCHEMA,
        "window": {"start": iso(window.start), "end": iso(window.stop)},
        "database": database,
        "environment": environment,
        "bucket_seconds": window.bucket,
        "graph": {
            "nodes": [
                {"name": n, "kind": "service" if n in names else "external"} for n in sorted(nodes)
            ],
            "edges": [
                {
                    "source": e["source"],
                    "target": e["target"],
                    "requests": sum(e["requests"]),
                    "errors": sum(e["errors"]),
                }
                for e in edges
            ],
        },
        "series": {"buckets": window.bucket_starts(), "services": services, "edges": edges},
        "logs": logs,
    }
