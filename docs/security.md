# Security, privacy and local data handling

TraceImpact runs on your machine. It has no mandatory cloud service, account,
telemetry or upload path, and it never sends project source, SQL, plans,
baselines or runtime captures anywhere. Network calls exist only when you
explicitly use a configured CI publisher (`traceimpact check` on GitHub/GitLab
with a token, or `--publish`) or start the optional local API (`traceimpact
serve`, which binds to `127.0.0.1` by default and has optional bearer-token
authentication; see [API access controls](#api-access-controls)).

This document covers what TraceImpact stores, what runtime capture records and
what it deliberately refuses to record. See also
[docs/architecture.md](architecture.md#stage-5-additions-050),
[docs/configuration.md](configuration.md#runtime) and
[ADR 0006](adr/0006-runtime-capture-and-analysis.md).

## Local artifacts

| Artifact | Location (default) | Contents | Notes |
|---|---|---|---|
| Configuration | `traceimpact.yml` | Database URL (supports `${ENV}` expansion), policy, paths | Avoid committing real credentials; use environment expansion. Passwords are masked in diagnostics, doctor output and error messages. |
| Metadata store | `.traceimpact/traceimpact.db` | Baselines, labels, runs, comparisons, reports metadata, impacts, fix candidates, verifications, runtime captures/analyses | SQLite file; add `.traceimpact/` to your `.gitignore`. Single-writer local store. |
| Reports | `reports/*` | HTML/JSON/Markdown/terminal reports | May include SQL normalised shapes, plans, timings, schema details and endpoint labels. Treat as internal artifacts. |
| Runtime captures | wherever you write them (demo uses `reports/runtime/`) | Normalised SQL, opaque binding tokens, timings, endpoints/operations, optional source locations, service/environment/git/Python metadata | JSON; on POSIX written with best-effort owner-only (`0600`) permissions. Do not commit captures. |
| Schema/impact caches | inside the SQLite store | Migration-derived catalogs, drift comparisons, verification results | No raw database rows are stored. |

## Runtime capture privacy design

Runtime capture is opt-in per application and runs in-process through
`traceimpact.runtime`. It is designed so captured evidence is useful for N+1 and
endpoint analysis even if a capture file is later shared internally.

- **SQL is stored normalised, not raw.** Literal strings, numbers, boolean/NULL
  keywords, dollar-quoted strings, `E''`/`B''`/`X''`/`U&''`/`N''` literals and
  placeholders are replaced with bind placeholders before storage. Literal
  redaction is shared with the SQL parser (`traceimpact.sql.parser`) and uses a
  hardened fallback scanner (nested block comments, line comments, dollar
  quoting, prefixed strings, numbers and common placeholder styles) if sqlglot
  cannot parse a statement. An unterminated string/comment drops the remainder
  rather than leaking it.
- **Parameter values are never stored, hashed, logged or serialised into
  captures.** Only the parameter count and an opaque `binding_key` are kept.
  The key is `HMAC-SHA256` with a random per-capture secret (truncated to 16
  hex characters) over raw SQL plus canonicalised parameters. The secret is
  never exported, so keys cannot be brute-forced offline from a capture; equal
  bindings within one capture compare equal and different bindings differ.
  Canonicalisation handles primitives/containers/dates/`Decimal`/`UUID`/`bytes`
  deterministically and collapses unknown objects to type markers instead of
  using `repr`/`str`.
- **Exception messages are not stored.** Only the exception class name and
  error status are recorded, because messages can echo data.
- **Endpoints are templated.** Supplied framework route templates are used as
  is; raw paths are reduced to templates with numeric/UUID/long-hex segments
  replaced and query strings never read. Unknown attribution is marked
  `unattributed`, never guessed.
- **Source locations are opt-in.** `capture_source: true` (or the recorder
  argument) records relative file path, line and function when available; it
  is off by default to avoid overhead and path leakage.
- **Credentials are never recorded.** Connection strings, DSNs, driver
  connection objects and query parameters are not part of capture metadata.
- **No raw SQL retention in the normalisation cache.** Repeated parameterised
  statements are cached by the SHA-256 digest of the raw SQL, mapping to the
  normalised SQL/shape/statement type only. Raw statements (which may contain
  literals) are never stored in the cache; the cache is bounded (512 entries)
  and thread-safe.
- **No external calls.** Capture, analysis, comparison and storage are purely
  local. `traceimpact runtime` never connects to a database itself.

## Runtime capture bounds and failure isolation

- `runtime.max_events` (default `10000`) and `runtime.max_requests` (default
  `1000`) bound a capture; overflow sets `truncated` and increments dropped
  counters, and analysis surfaces a truncation note.
- `runtime.sample_rate` (default `1.0`) samples at request granularity;
  sampled captures report observed counts only and carry a sampling note.
- Instrumentation entry points catch their own failures, increment
  `internal_errors` and never raise into the host application. The hooks do
  not change query results, commit/rollback behaviour or exception propagation
  (SQLAlchemy error events still reach the application).
- Integration overhead is measured/illustrative only in local demos; there is
  no production overhead claim. Turn instrumentation on explicitly and keep
  bounds/sampling sized to the workload.

## Storage, retention and cleanup

- Runtime captures saved with `runtime analyze --save-label LABEL` live in
  the `runtime_captures` SQLite table as a JSON snapshot plus the latest
  analysis. Saving under an existing label replaces it.
- There is no automatic retention policy or pruning yet. Remove captures with
  `SQLiteStore.delete_runtime_capture(label)` or remove the metadata file; delete
  capture JSON files you no longer need. Keep capture files and the metadata
  store out of version control and backups you do not control.
- Reports and SQLite files may contain normalised SQL shapes, table/column
  names and endpoint labels. That is metadata, not rows, but it can still be
  confidential; handle artifacts accordingly.

## CI/CD tokens and publishing

- Publishing is opt-in: without `--publish` and a GitHub/GitLab CI context with
  a token, `traceimpact check` runs in local report mode and makes no network
  calls.
- Tokens (`GITHUB_TOKEN`, `TRACEIMPACT_GITLAB_TOKEN`, etc.) are read from the
  environment, never written to reports, captures, logs or the metadata store.
- `traceimpact check` sends only summary/check/comment metadata to the provider
  API. It does not upload source code, SQL files, plans, captures or baseline
  files. `--no-publish` disables publishing for one run.
- Provider error payloads and transport exception messages are recursively
  redacted against the configured token before they are surfaced in
  `PublishResult` details, JSON summaries or terminal output.
- The shared HTTP transport refuses cross-origin redirects (including
  HTTPS-to-HTTP downgrades), so `Authorization` / `PRIVATE-TOKEN` headers are
  never forwarded to a different host. TLS certificate verification uses
  Python's default context; custom `api_url` endpoints must use HTTPS.
- Publishing failures (HTTP 4xx/5xx, 429 rate limits, timeouts or network
  errors) are reported as `PublishResult(ok=False)` warnings and do not change
  the gate/check exit code (which is driven by findings). The transport uses a
  20 s timeout and performs no retries/backoff; a failed check/comment can be
  republished by re-running `check`. Use `--no-publish` / `publish: false` for
  untrusted forks or read-only tokens.
- The transport reads responses wholly into memory (JSON API responses are
  small, but a misconfigured `api_url` could return a large body; there is no
  explicit response-size cap).

## Database safety boundaries

- Benchmarks and `EXPLAIN ANALYZE` execute in rolled-back transactions.
  Rollback does not undo sequence increments, `pg_notify`, advisory locks,
  large objects or external side effects (see
  [docs/project-status.md](project-status.md)).
- Isolated modes (`scratch`, `docker`) create and drop throw-away databases.
  A non-isolated target is never mutated unless explicitly permitted
  (`benchmarks.setup_target: true`, `--allow-external`, `--no-isolation`).
- Runtime capture does not alter or wrap transactions; it only observes
  executions while the application runs. Use it against local/test/staging
  systems or with explicit approval, never as a silent production change.
- `traceimpact init --database-url` accepts credentials on the command line;
  prefer environment variables to avoid shell history. Passwords are masked in
  errors, scan output and doctor diagnostics for URL userinfo, keyword DSNs
  (including quoted values with spaces) and URI `password=...` query
  parameters. Masking is for display only; the real URL is still written to
  `traceimpact.yml` when passed via `--database-url` or discovered from a
  committed `database.url`, so prefer `${ENV}` expansion and keep configs out
  of git when they contain credentials.
- The optional API (`traceimpact serve`) exposes endpoints that read/modify
  the local metadata store and can run configured benchmarks, impact analysis,
  and ad-hoc `EXPLAIN ANALYZE`/benchmark SQL. It binds to `127.0.0.1` by
  default and refuses any non-loopback `--host` unless `--allow-remote` is
  passed. Remote mode also requires `TRACEIMPACT_API_TOKEN` (at least 16
  characters) and disables API docs by default; every route then requires
  `Authorization: Bearer <token>` (constant-time comparison). Setting
  `TRACEIMPACT_API_TOKEN` on loopback enables the same bearer check locally.
  Trusted-host validation, disabled-by-default CORS (explicit origins only;
  wildcard origins rejected) and TLS termination at a trusted reverse proxy
  are the remaining operator responsibilities. Never log or commit the token
  value.
- Seed scripts are user-configured code run with `TRACEIMPACT_DATABASE_URL` in
  the environment; failure output includes the last 2000 characters of the
  script's stdout/stderr. Make sure seed scripts do not print connection
  strings or secrets.

## API access controls

`traceimpact serve` (requires `pip install "traceimpact[api]"`) applies these
controls from `src/traceimpact/api/app.py` and
`src/traceimpact/cli/commands/serve.py`:

| Control | Behaviour |
|---|---|
| Default bind | `127.0.0.1:8765` (loopback only). |
| Remote bind | Non-loopback `--host` is refused unless `--allow-remote` is passed; remote mode then requires `TRACEIMPACT_API_TOKEN` with 16+ characters. |
| Bearer auth | If `TRACEIMPACT_API_TOKEN` (or `api_token=`) is set, every route including `/health`, `/docs`, `/redoc` and `/openapi.json` requires `Authorization: Bearer <token>`. Missing/malformed/wrong tokens return `401` with `WWW-Authenticate: Bearer`. |
| Docs | Enabled on loopback, disabled by default in remote mode; override with `--docs`/`--no-docs`. |
| Trusted hosts | Default allowlist covers loopback and `testserver`; remote mode leaves deployment host validation to the reverse proxy. |
| CORS | Disabled unless `--allow-origin` is repeated with explicit non-wildcard origins. Credentials are not enabled. Wildcard origins are rejected at startup and by `create_app`. |

The API remains intended for local/trusted-network use. Put a TLS-terminating
reverse proxy with its own network controls in front of any remote deployment,
and run it with a dedicated low-privilege OS account and limited filesystem
access to the project and metadata store.

## Reporting a security concern

Do not include credentials, raw capture files or production data in a public
issue. Follow [SECURITY.md](../SECURITY.md) and share a minimal reproduction
using synthetic data instead.
