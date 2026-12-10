# engine

Reconstruction engine and the `incidentlens` CLI. The reconstruction itself is not implemented yet. What exists:

- `incidentlens scenario run <id>`: runs a benchmark scenario on the local stack and writes a manifest under `runs/`. See [Running a scenario](../bench/README.md#running-a-scenario). It reads the scenario files, `demo/faults.py` and `bench/validate.py` from the checkout, so run it from inside the repo (`make scenario ID=<id>` from the root).
- `incidentlens recording save <run>` and `incidentlens recording load <path>`: save a run's telemetry and change events from ClickHouse to files, and load them into a database of their own. See [Recordings](../bench/README.md#recordings). `src/incidentlens/recording/tables.json` lists the ClickHouse columns the engine is written against.
- `incidentlens window`: prints what a time window holds, which is what the reconstruction will analyze. See [Reading a window](#reading-a-window).

```sh
uv sync
uv run incidentlens --version
uv run pytest
```

`uv run pytest` leaves out the tests marked `recordings`, which read the published recordings loaded into ClickHouse. Run them with `make check-recordings test-recordings` from the root, which is what CI does.

## Reading a window

```sh
incidentlens window --start 2026-12-01T14:00:00Z --end 2026-12-01T14:15:00Z
incidentlens window --start ... --end ... --database rec_payments_db_latency_20261128t142637z
make window START=2026-12-01T14:00:00Z END=2026-12-01T14:15:00Z [DB=otel] [ENV=demo]
```

It reads the exporter's tables in `--database`: `otel` on the stack, or a database a recording was loaded into. ClickHouse is reached through `CLICKHOUSE_URL`, `CLICKHOUSE_USER` and `CLICKHOUSE_PASSWORD`, which default to the stack's. The output is one line of JSON on stdout. Exit codes: 0 done, 2 refused (bad arguments, no such database, more than one environment), 1 ClickHouse failed, 130 interrupted.

The window is `[start, end)`, cut to a whole number of buckets (`--bucket`, default `10s`) so the last bucket is not a few milliseconds long. `window.end` in the output is where it was cut.

Only one environment is read at a time, by `deployment.environment.name` in the resource (or `deployment.environment`, the older name). Without `--environment`, the window's only environment is used, and a window that holds more than one is refused, since services with the same name in two environments would be merged.

A 15-minute window of the demo at the default load takes about half a second.

### Output

`incidentlens.window/v0`. Not stable yet: Phase 2 will change it, and once the engine builds on it, a change to how it reads telemetry needs an ADR.

```json
{
  "schema": "incidentlens.window/v0",
  "window": {"start": "2026-12-01T14:00:00.000Z", "end": "2026-12-01T14:15:00.000Z"},
  "database": "otel",
  "environment": "demo",
  "bucket_seconds": 10,
  "graph": {
    "nodes": [{"name": "payments", "kind": "service"}, {"name": "postgresql@postgres", "kind": "external"}],
    "edges": [{"source": "payments", "target": "postgresql@postgres", "requests": 402, "errors": 0}]
  },
  "series": {
    "buckets": ["2026-12-01T14:00:00.000Z", "2026-12-01T14:00:10.000Z"],
    "services": [{"service": "payments", "requests": [], "errors": [], "rate": [], "error_ratio": [], "p50_ms": [], "p95_ms": [], "p99_ms": []}],
    "edges": [{"source": "payments", "target": "postgresql@postgres", "requests": [], "...": []}]
  },
  "logs": [
    {"id": "log_1f0c4e9a7b2d6e13", "time": "2026-12-01T14:05:01.404878919Z", "service": "payments",
     "severity_number": 17, "severity_text": "ERROR", "body": "handler failed",
     "trace_id": "...", "span_id": "...", "attributes": {"error": "..."}}
  ]
}
```

**Graph.** An edge goes from the service of a `CLIENT` (or `PRODUCER`) span to the service of the `SERVER` (or `CONSUMER`) span whose parent it is, in the same trace. Its counts are the caller's view: client spans, and errors among them. A client span with no such child is named from its attributes, as in the [telemetry conventions](../docs/telemetry-conventions.md#naming-dependencies-without-their-own-telemetry): `server.service.name` or `peer.service`, then `db.system.name@server.address`, then `server.address`, then `unknown`. When only `server.address` names it, and other calls from the same service to the same address in the window did reach a server span, the target is that server's service. Without this, calls that fail before reaching a restarting service (a DNS error in the bad deploy run) would show up as a node of their own. Server spans are looked for up to a minute outside the window, for calls made just before its end.

A node is `service` when it has spans of its own in the window, and `external` when it is only the target of client spans.

**Series.** Per service from its server spans, per edge from the client spans above. A span falls in the bucket its start time is in. `requests` and `errors` are counts, `rate` is requests per second, `error_ratio` is errors over requests, where an error is `StatusCode = 'Error'` and nothing else. `p50_ms`, `p95_ms` and `p99_ms` are exact quantiles of span duration in milliseconds. Every bucket is present: one with no requests has `rate` 0 and `null` ratio and latencies.

**Logs.** Records at `SeverityNumber` 13 (WARN) and above, ordered by time. `trace_id` and `span_id` are `null` when the record has none.

The exporter's `otel_logs` has no record ID, so `id` is derived from the record: `log_` followed by the first 16 hex digits of the SHA-256 of the UTF-8 JSON array

```
[timestamp in ns, service, trace id, span id, severity number, body, attributes, resource attributes]
```

with object keys sorted and no spaces (Python's `json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)`). Trace and span IDs are the hex strings ClickHouse stores, empty when absent. The same record gives the same ID on the stack and in a loaded recording, and it can be recomputed from the record alone. Two records equal in all of these fields get the same ID; nothing in the data tells them apart either.
