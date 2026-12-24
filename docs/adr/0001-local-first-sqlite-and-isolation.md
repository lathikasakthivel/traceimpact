# 0001 — Local-first defaults, SQLite metadata store and explicit isolation modes

Status: Accepted (Stage 1; reaffirmed through 0.4.0)

## Context

PlanGuard benchmarks PostgreSQL queries and compares results across runs. Teams
need reproducible measurements without being forced onto a hosted dashboard,
account, telemetry pipeline or shared service. Measurements must also be
repeatable on a laptop and in CI.

## Decision

- Metadata (baselines, labels, runs, comparisons, reports, impacts, fix
  candidates and verifications) lives in a local SQLite database
  (`.planguard/planguard.db` by default). Export/import is file-based JSON.
- Benchmark isolation is explicit and configurable: `scratch` (throw-away
  database on the same server), `docker` (ephemeral PostgreSQL container) or
  `none` (external target). `scratch` is the default.
- No network calls are made unless a CI provider is explicitly configured and a
  token is present. There is no mandatory telemetry, cloud account or hosted
  service.
- PostgreSQL is the first adapter behind `PlanIR`/`DatabaseAdapter`; analysis
  consumes shared models so other adapters can be added without changing the
  analysis layer.

## Consequences

- Zero-config local use; no server to operate.
- Shared/team metadata requires baseline export/import today; a shared store is
  a future extension.
- Scratch isolation requires `CREATEDB`; managed services can use `docker` or
  `none`.
- The SQLite store is single-writer; concurrent CI jobs should not share one
  metadata file on a network share.
