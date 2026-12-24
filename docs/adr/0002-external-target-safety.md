# 0002 — Never mutate a non-isolated target without explicit opt-in

Status: Accepted (Stage 2; extended in Stage 3)

## Context

Benchmarks, `EXPLAIN ANALYZE`, postgres migration checks and fix verification
can create objects or run DDL. Running those against a developer's or
production database by accident is unacceptable. Transaction rollback also does
not undo sequences, `pg_notify`, advisory locks or external side effects.

## Decision

- Prepare databases only through the isolation layer. `migrations_dir` and
  seed scripts run only in `scratch`/`docker` isolation.
- In `isolation.mode: none` (or `--no-isolation`), migrations and seed are
  skipped unless `benchmarks.setup_target: true` is explicitly set.
- `index test` and `verify` refuse to touch an external target without
  `--allow-external`; even then they accept only reversible `CREATE INDEX` /
  `ANALYZE` statements, never destructive DDL, and drop indexes they created.
- `verify --allow-external` refuses `CREATE INDEX ... IF NOT EXISTS` when the
  index already exists, so a pre-existing index is never dropped.
- `drift --replay` requires `scratch` or `docker`; plain `drift` only runs
  read-only catalog queries.
- Lock probes run only in isolated modes.
- PlanGuard never auto-applies migrations or fix candidates. Candidate SQL is a
  hypothesis; `verify` evaluates it in isolation.
- Credentials are masked in human/JSON output, reports and error messages.

## Consequences

- Safety behaviour is testable and documented from `docs/project-status.md`.
- External verification is intentionally narrower than isolated verification;
  destructive or multi-statement fixes require isolation.
- Users who want to prepare a non-isolated database do so explicitly and take
  responsibility for the target.
