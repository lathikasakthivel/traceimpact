# Configuration reference

TraceImpact is configured by `traceimpact.yml` (also accepted: `traceimpact.yaml`,
`.traceimpact.yml`, `.traceimpact.yaml`). TraceImpact looks for the file in the
current directory and its parents; `--config PATH` on any command points at a
specific file. If no file is found, built-in defaults are used and the current
directory is treated as the project root.

For existing PlanGuard projects only, if no canonical TraceImpact config file is
found, legacy `planguard.yml`/`planguard.yaml`/`.planguard.yml`/`.planguard.yaml`
files are still discovered and loaded (with a migration note where relevant).
Canonical files always take precedence. Run `traceimpact migrate --dry-run` to
review the non-destructive copy of legacy config/state before migrating; see
[migration.md](migration.md).

Relative paths in the configuration (query globs, migrations, seed scripts,
the metadata store, report files, `code.roots`) are resolved against the
directory that contains the config file.

`traceimpact init` inspects the project and writes a tailored, commented template
of this file; `traceimpact scan` reports what it discovered without writing
anything.

---

## Environment variable expansion

Any string value in the YAML can reference environment variables:

```yaml
database:
  url: ${TRACEIMPACT_DATABASE_URL:-postgresql://postgres:postgres@localhost:5432/postgres}
```

| Syntax | Behaviour |
|---|---|
| `${VAR}` | Value of `VAR`, or an empty string when unset. |
| `${VAR:-default}` | Value of `VAR`, or `default` when `VAR` is unset. |

Expansion runs before validation, recursively through strings, lists and
mappings. This works in any string field (URLs, paths, labels, report names).

A `.env` file in the project directory (the config file's directory, or the
current directory when no config exists) is loaded before `${VAR}` expansion.
Simple `KEY=VALUE` lines, `#` comments and optional single/double quotes are
supported. Existing environment variables always win: `.env` never overrides
them. This makes `traceimpact check` work locally with the same secrets/URLs as
CI without exporting them manually.

### Environment variables read by TraceImpact

| Variable | Used by | Purpose |
|---|---|---|
| `TRACEIMPACT_DATABASE_URL` | all database commands | Fallback database URL when neither `--db` nor `database.url` is set. |
| `DATABASE_URL` | all database commands | Last-resort fallback database URL. |
| `TRACEIMPACT_DATASET_SIZE` | seed scripts | Requested dataset size for the current isolated run. |
| `TRACEIMPACT_TEST_DATABASE_URL` | integration tests | PostgreSQL maintenance URL for `tests/integration`. |
| `TRACEIMPACT_REQUIRE_HYPOPG` | integration tests | When `1`/`true`, missing PostgreSQL/HypoPG fails the HypoPG tests instead of skipping (set by the CI HypoPG job). |
| `TRACEIMPACT_REQUIRE_DOCKER` | integration tests | When `1`/`true`, unavailable Docker fails the Docker isolation tests instead of skipping (set by the CI Docker job). |
| `TRACEIMPACT_TEST_DOCKER_IMAGE` | Docker tests | Image used by `tests/integration/test_docker_isolation.py` (default `postgres:16`). |
| `GITHUB_ACTIONS`, `GITHUB_EVENT_NAME`, `GITHUB_EVENT_PATH`, `GITHUB_REPOSITORY`, `GITHUB_REF`, `GITHUB_SHA`, `GITHUB_BASE_REF`, `GITHUB_HEAD_REF`, `GITHUB_SERVER_URL`, `GITHUB_API_URL`, `GITHUB_RUN_ID`, `GITHUB_ACTOR` | `check` | GitHub Actions / PR context detection. |
| `GITHUB_TOKEN` / `GH_TOKEN` | `check` | Token used to publish the Check run and PR comment. |
| `GITLAB_CI`, `CI_SERVER_NAME`, `CI_SERVER_URL`, `CI_API_V4_URL`, `CI_PROJECT_ID`, `CI_PROJECT_PATH`, `CI_COMMIT_SHA`, `CI_COMMIT_REF_NAME`, `CI_MERGE_REQUEST_IID`, `CI_MERGE_REQUEST_TARGET_BRANCH_NAME`, `CI_MERGE_REQUEST_SOURCE_BRANCH_NAME`, `CI_MERGE_REQUEST_DIFF_BASE_SHA`, `CI_PIPELINE_SOURCE`, `GITLAB_USER_LOGIN` | `check` | GitLab CI / merge-request context detection. |
| `TRACEIMPACT_GITLAB_TOKEN` / `GITLAB_TOKEN` / `GL_TOKEN` | `check` | Token used to publish the GitLab commit status and merge-request note (`TRACEIMPACT_GITLAB_TOKEN` takes precedence). |
| `TRACEIMPACT_BASE_REF`, `TRACEIMPACT_HEAD_REF`, `TRACEIMPACT_PR_NUMBER`, `TRACEIMPACT_REPOSITORY`, `TRACEIMPACT_PROJECT_ID`, `TRACEIMPACT_GITHUB_TOKEN`, `TRACEIMPACT_GITLAB_TOKEN` | `check` | Local/offline overrides for simulating a PR context. |

### Legacy PlanGuard environment aliases

Existing environments that still export `PLANGUARD_*` names continue to work.
Canonical `TRACEIMPACT_*` variables always take precedence when both are set;
`DATABASE_URL` and the CI/provider-native variables retain their existing
fallbacks. Supported aliases include:

| Canonical | Legacy alias accepted |
|---|---|
| `TRACEIMPACT_DATABASE_URL` | `PLANGUARD_DATABASE_URL` |
| `TRACEIMPACT_DATASET_SIZE` | `PLANGUARD_DATASET_SIZE` |
| `TRACEIMPACT_TEST_DATABASE_URL` | `PLANGUARD_TEST_DATABASE_URL` |
| `TRACEIMPACT_GITLAB_TOKEN` | `PLANGUARD_GITLAB_TOKEN` |
| `TRACEIMPACT_GITHUB_TOKEN` | `PLANGUARD_GITHUB_TOKEN` |
| `TRACEIMPACT_BASE_REF`, `TRACEIMPACT_HEAD_REF`, `TRACEIMPACT_PR_NUMBER`, `TRACEIMPACT_REPOSITORY`, `TRACEIMPACT_PROJECT_ID` | matching `PLANGUARD_*` overrides |
| `TRACEIMPACT_CONFIG`, `TRACEIMPACT_DB_URL`, `TRACEIMPACT_ALL_QUERIES`, `TRACEIMPACT_BASELINE`, `TRACEIMPACT_BASELINE_FILE`, `TRACEIMPACT_EXTRA_ARGS`, `TRACEIMPACT_FAIL_ON`, `TRACEIMPACT_MODE`, `TRACEIMPACT_PUBLISH`, `TRACEIMPACT_REPORT_DIR`, `TRACEIMPACT_INSTALL_SPEC` | matching `PLANGUARD_*` aliases (workflow/action inputs) |

Seed scripts receive `TRACEIMPACT_DATABASE_URL` and `TRACEIMPACT_DATASET_SIZE`
plus the matching `PLANGUARD_*` aliases during the compatibility window. Legacy
`/* planguard:qid=<id> */` tags and `<!-- planguard:summary -->` markers are
also recognised. Deprecated aliases are planned for removal no earlier than
`1.0.0`; see [migration.md](migration.md) for the full compatibility matrix.

Database URL precedence: `--db URL` → `database.url` →
`TRACEIMPACT_DATABASE_URL` (or legacy `PLANGUARD_DATABASE_URL`) →
`DATABASE_URL`.

---

## Full reference

```yaml
project: my-app                      # name used in reports and the API

database:
  url: ${TRACEIMPACT_DATABASE_URL:-postgresql://postgres:postgres@localhost:5432/postgres}
  adapter: postgres                  # adapter registry key (only "postgres" ships today)
  connect_timeout: 5                 # seconds
  statement_timeout_ms: 120000       # cap for EXPLAIN ANALYZE / measured statements

metadata:
  store: sqlite                      # only "sqlite" ships today
  path: .traceimpact/traceimpact.db

benchmarks:
  profile: standard                  # quick (5/1) | standard (20/3) | thorough (50/10)
  cache_mode: warm                   # warm | cold (session DISCARD ALL, not OS/shared-buffer flush)
  iterations: 20                     # measured executions per query/parameter set
  warmup: 3                          # unmeasured warmup executions
  concurrency: 1                     # worker threads (each uses its own connection)
  timeout_ms: 120000
  queries:                           # files, directories or globs (relative to project root)
    - queries/**/*.sql
  dataset_sizes: []                  # e.g. [1000, 10000]; each size is a separate run
  migrations_dir: migrations/        # applied in sorted filename order in isolated runs
  migrations_pattern: "*.sql"
  migrations_include: []             # fnmatch allow-list on migration filenames
  migrations_exclude: []             # fnmatch deny-list on migration filenames
  seed_script: scripts/seed.py       # Python script, or use seed_sql (not both)
  seed_sql: seed.sql
  parameter_sweep: true              # false = measure only the first parameter set per query
  setup_target: false                # never mutate a non-isolated target unless true

thresholds:
  latency_pct: 20                    # p95 latency delta (%) that counts as a regression signal
  min_latency_delta_ms: 1.0          # minimum absolute p95 delta (ms) for a timing signal (noise floor)
  buffer_read_pct: 50                # buffer-read delta (%) that counts as a signal
  p_value: 0.05                      # significance level for Welch / Mann-Whitney
  min_effect: 0.3                    # minimum |Cohen's d|
  scan_change: critical              # severity for a worsening scan-strategy change: none|info|warning|critical
  join_change: warning               # severity for a join-strategy change
  max_seq_scan_rows: 1000            # above this, a Seq Scan is "large table" (warning)
  row_estimate_error: 10             # q-error above this is a row-estimate mismatch
  buffer_reads_warning: 1000         # per-node buffer reads above this raise high_buffer_reads
  nested_loop_loops: 1000            # nested loops above this raise nested_loop_many_iterations
  sort_spill_blocks: 1               # temp blocks above this raise sort_spills_to_disk
  gate_fail_on: warning              # fallback gate policy: none|warning|critical
  min_iterations_for_stats: 5        # fewer samples -> statistical tests skipped

regression:
  weights:                           # relative contribution to the 0-100 score
    latency: 0.45
    buffers: 0.25
    plan: 0.20
    estimates: 0.10
  score_scale: 1.0                   # multiplier applied before clamping to 0..100
  critical_score: 70                 # score at/above which severity becomes critical
  warning_score: 35                  # score at/above which severity becomes warning

code:
  roots: ["."]                       # directories/files scanned by `traceimpact code`
  languages: ["python"]              # python, csharp (aliases: c#, cs, dotnet, efcore)
  exclude: [".venv", "venv", "node_modules", ".git", "build", "dist", ".traceimpact"]

isolation:
  mode: scratch                      # scratch | docker | none
  docker_image: postgres:16
  database: postgres                 # maintenance DB used to CREATE/DROP scratch databases
  keep: false                        # keep scratch DB / container after the run (debugging)
  startup_timeout_s: 60              # Docker readiness wait

ci:
  baseline: main                     # default baseline ref for gate / check / verify
  fail_on: warning                   # optional; overrides thresholds.gate_fail_on (none|warning|critical)
  report: traceimpact-report.html
  json_report: traceimpact-report.json
  markdown_report: traceimpact-report.md
  provider: auto                     # auto | github | gitlab | local | none
  check_name: TraceImpact              # GitHub Check run / GitLab commit status name
  publish_check: true                # publish the Check run (GitHub) / commit status (GitLab)
  publish_comment: true              # publish/update the PR/MR summary comment or note
  changed_queries_only: true         # check benchmarks only affected queries when true

runtime:                             # optional; defaults shown, existing configs load unchanged
  service: app                       # service label stored in captures
  environment: local                 # environment label stored in captures
  sample_rate: 1.0                   # request-level sampling probability (0.0-1.0)
  max_events: 10000                  # bound events recorded in one capture
  max_requests: 1000                 # bound request scopes recorded in one capture
  capture_source: false              # opt-in relative source file/line capture for queries
  min_repetitions: 5                 # executions per request before N+1 classification (>= 2)
  min_distinct_bindings: 2           # distinct binding tokens required for N+1 (>= 2)
  min_requests_for_comparison: 3     # requests required on both sides for timing comparison (>= 1)
```

Unknown keys are rejected with a configuration error (exit code `2`), which
catches typos such as `thresholds.latency` instead of `thresholds.latency_pct`.

---

## Section notes

### `database`

- `adapter` selects the implementation registered in
  `traceimpact.adapters`. PostgreSQL is the only adapter in this release.
- `statement_timeout_ms` is applied to benchmark sessions as a safety cap.
  Individual queries can override it per run via the `benchmarks.timeout_ms`
  setting (used when measuring writes).
- The database URL is excluded from `config_hash()`, so moving between
  environments does not change baseline identity.

### `benchmarks`

- `profile` / `cache_mode` define the reproducible sampling policy used by
  `benchmark`, `analyze`, `compare`, `gate` and `check` (see the notes below).
- `queries` is a list of files, directories or glob patterns; each `.sql` file
  is split into statements and parsed for directives (see below). Passing
  `--queries` on the command line overrides this list.
- `migrations_dir` is only applied inside an isolated database (`scratch` or
  `docker`). Files are sorted by name; `migrations_pattern` filters the glob,
  and `migrations_include` / `migrations_exclude` are `fnmatch` patterns on the
  file name. `migrations_include` is applied first, then `migrations_exclude`.
  Migration scripts are executed with the adapter's script runner, so they may
  contain multiple statements, `CREATE EXTENSION`, etc.
- `seed_script` is executed with the current Python interpreter, with the
  project root as working directory. It receives `TRACEIMPACT_DATABASE_URL`
  pointing at the isolated database and, when dataset scaling is active,
  `TRACEIMPACT_DATASET_SIZE`. `PYTHONPATH` defaults to the project root.
  A non-zero exit fails the run with exit code `6`.
- `seed_sql` runs a `.sql` file through the adapter instead. If both are set,
  `seed_script` wins.
- With `dataset_sizes`, every size runs separately; before each subsequent
  size the isolated database is reset (`DROP SCHEMA public CASCADE; CREATE
  SCHEMA public;`), migrations are re-applied and the seed runs with that size.
  Report file names get a `.ds<N>` suffix.
- `profile` selects a named sampling policy: `quick` (5 iterations, 1 warm-up),
  `standard` (20/3) or `thorough` (50/10). Precedence is explicit CLI flags
  (e.g. `--iterations`, `--warmup`, `--profile`, `--cache-mode`) > a selected
  non-standard profile > configured `iterations`/`warmup`. `standard` preserves
  custom configured iteration/warm-up values unless passed explicitly on the
  CLI. `profile` and `cache_mode` are validated; `doctor` shows the active
  policy.
- `cache_mode` is recorded on every run: `warm` (default) keeps the connection
  session and PostgreSQL shared buffers warm between samples; `cold` issues
  `DISCARD ALL` before each query's warm-up to reset session state and cached
  plans. **`cold` is session-cold only** — it does not flush PostgreSQL shared
  buffers or the OS page cache, and is not equivalent to a database restart.
- Every run stores environment metadata (TraceImpact/Python/PostgreSQL versions,
  platform, profile, cache mode, iterations, warm-up, concurrency, dataset
  size, key server settings where available) in
  `run.metadata["environment"]`. Comparisons use this to flag environments
  that are not directly comparable (for example different PostgreSQL versions,
  CPU/memory class or platform).
- `parameter_sweep: false` measures only the first parameter combination of
  each query (useful for quick local loops).
- `setup_target` is the explicit opt-in for mutating a **non-isolated**
  database: with `isolation.mode: none` (or `--no-isolation`) migrations and
  seed are skipped unless this is `true`. Isolated runs ignore it because they
  are always prepared.

### `thresholds`

| Key | Default | Effect |
|---|---|---|
| `latency_pct` | `20` | p95 delta that makes a query a candidate regression. Also drives severity: `>= latency_pct` → warning, `>= 2 × latency_pct` → critical (unless raised higher by other signals). |
| `min_latency_delta_ms` | `1.0` | Absolute p95 delta noise floor in milliseconds. A timing signal requires both the relative `latency_pct` threshold and at least this absolute change, so sub-millisecond jitter on very fast queries is reported as a note rather than a regression or improvement. Set to `0` for purely relative thresholds. Plan and buffer signals are unaffected. |
| `buffer_read_pct` | `50` | Buffer-read delta (shared reads, or derived from the current plan) that counts as a signal; requires at least 10 additional reads. |
| `p_value` | `0.05` | Maximum p-value (smaller of Welch's t-test and Mann-Whitney U) for a finding to be statistically significant. |
| `min_effect` | `0.3` | Minimum absolute Cohen's d for significance. |
| `scan_change` | `critical` | Severity applied when a relation's scan strategy gets worse (e.g. Index Scan → Seq Scan, or index removed). `none` disables it. |
| `join_change` | `warning` | Severity applied when a join strategy changes. |
| `max_seq_scan_rows` | `1000` | Seq Scan row threshold for the `seq_scan_large_table` diagnostic. |
| `row_estimate_error` | `10` | q-error threshold for `row_estimate_mismatch` diagnostics and the estimate component of the score. |
| `buffer_reads_warning` | `1000` | Per-node buffer read threshold for `high_buffer_reads`. |
| `nested_loop_loops` | `1000` | Loop-count threshold for `nested_loop_many_iterations`. |
| `sort_spill_blocks` | `1` | Temp read/written block threshold for `sort_spills_to_disk`. |
| `gate_fail_on` | `warning` | Gate failure policy when neither `--fail-on` nor `ci.fail_on` is set. |
| `min_iterations_for_stats` | `5` | Minimum samples per side before Welch/Mann-Whitney/Cohen's d run. Below it, confidence is capped and the score alone decides severity. |

Benchmark findings also carry uncertainty metadata: coefficient of variation
(high variability/noise), bootstrap confidence interval for median change,
sample-sufficiency/inconclusive flags and a plan-vs-timing signal breakdown.
High variability or insufficient samples produce explicit uncertainty rather
than certain regression claims. Comparisons of runs captured in different
environments are annotated with comparability mismatches.

### `regression`

The regression score is a weighted sum of four normalised components:

```
raw = latency_weight·latency + buffers_weight·buffers + plan_weight·plan + estimates_weight·estimates
score = clamp(raw × score_scale) × 100
```

- **latency** = `clamp(latency_delta_pct / (latency_pct × 2))`
- **buffers** = `clamp(buffer_delta_pct / (buffer_read_pct × 2))`
- **plan** = `1.0` worsening scan change, `0.6` join-strategy change, `0.4`
  structural change, `0.2` other non-improving scan changes
- **estimates** = `clamp(log10(after_q_error) / 3)` when the after q-error is
  above `row_estimate_error` and more than 2× the before q-error

`warning_score` and `critical_score` translate the score into severity; a
higher severity from scan/join changes or a large latency delta is kept.
`score_scale` is useful to make the score more or less sensitive without
changing individual thresholds.

### `code`

Used by `traceimpact code extract` and `traceimpact code map`. `roots` may be
directories or files relative to the project root; `exclude` directory names
are skipped while walking. Supported `languages` are `python` (default) and
`csharp` (aliases `c#`, `cs`, `dotnet`, `efcore`). Python extraction includes
raw SQL, Django `raw()`, SQLAlchemy/Django builder reconstruction for common
patterns and refusal of untranslatable builders; C# extraction covers EF Core
raw/interpolated SQL and common LINQ chains. `traceimpact init` adds `csharp` to
generated configs when a C#/.NET project is detected.

### `isolation`

| Mode | How the database is prepared | Requires | When to use |
|---|---|---|---|
| `scratch` | Creates `traceimpact_<random>` on the same server via the maintenance DB (`isolation.database`), applies migrations + seed, drops the DB afterwards (terminating sessions first). | `CREATEDB` privilege on the maintenance DB. | Default. Fast, local, works with a normal PostgreSQL install. |
| `docker` | Starts an ephemeral `docker_image` container (default `postgres:16`) with `docker run -d` (no `--rm`), a random loopback port and a per-session random `POSTGRES_PASSWORD` passed through the container environment. Waits with bounded startup/port/readiness timeouts, reports redacted diagnostics on failure, and force-removes the container (`docker rm -f`) on success, errors and interruption. | Docker CLI and a running daemon; the image is pulled on first use (or must already exist locally). | Complete version isolation, no `CREATEDB` needed on your server. |
| `none` | Uses the configured database as-is; migrations and seed are skipped unless `benchmarks.setup_target: true`. | — | Benchmarking a staging/replica database or a database you manage yourself. |

`keep: true` leaves the scratch database or ready container in place after the
run so you can inspect it; the name/container id is printed in the run output
for debugging. Startup failures always remove the failed container even with
`keep: true`. `--no-isolation` on a command forces `none` for that invocation.
`TRACEIMPACT_DATABASE_URL` must point at a maintenance database (e.g. `postgres`)
when using `scratch`, because TraceImpact creates the throw-away database on
the same server. In `docker` mode the configured database URL is never touched
(migrations, seed, benchmarks and scratch databases all run inside the
container).

#### Docker isolation requirements and troubleshooting

- Verify `docker version` and `docker info` succeed for **Linux** containers;
  on Docker Desktop this requires a working WSL 2 backend on Windows or a
  running VM on macOS (`com.docker.service` must be running on Windows).
- If the image is not present locally, pull it first:
  `docker pull postgres:16` (or set `isolation.docker_image`). A missing image
  fails startup with a diagnostic that includes the `docker pull` hint.
- The `docker run` invocation is bounded by at least 60 seconds (or
  `isolation.startup_timeout_s` if higher, allowing for first-time image pull);
  port discovery and PostgreSQL readiness share the
  `isolation.startup_timeout_s` budget (default 60 seconds). Failure messages
  include redacted container log/inspect diagnostics; credentials are never
  printed.
- `traceimpact doctor` reports Docker CLI/daemon availability and the exact
  reason Docker is unavailable (for example a stopped daemon or WSL update
  requirement). Docker is optional: `scratch` and `none` modes work without it.
- Cleanup failures are reported explicitly and never mask the original run
  error; `isolation.keep: true` keeps a ready container for inspection (remove
  it manually with `docker rm -f <id>`).

#### HypoPG (optional hypothetical-index verification)

HypoPG is an optional PostgreSQL extension used by `traceimpact index
recommend` (and the index advisor API) to validate candidate indexes without
building them. TraceImpact never creates permanent indexes on user databases.

- **Detection:** `doctor` and the advisor distinguish server *availability*
  (`pg_available_extensions`) from *installed* state (`pg_extension`).
  HypoPG 1.x is expected; supported hypothetical access methods are `btree`
  (default), `brin`, `hash` and `bloom`. GIN/GiST/SP-GiST are rejected before
  calling HypoPG.
- **Installation:** install the distro/package extension on the PostgreSQL
  server (for example `postgresql-16-hypopg` on Ubuntu/Debian) or build it from
  the official <https://github.com/HypoPG/hypopg> instructions and restart
  PostgreSQL. It is not a Python dependency and is not required for core
  functionality.
- **Enablement:** in throw-away `scratch`/`docker` isolation, `index recommend`
  may run `CREATE EXTENSION IF NOT EXISTS hypopg` in the isolated database
  only. It never runs `CREATE EXTENSION` against a user database; if HypoPG is
  available but not installed there, verification is skipped with an explicit
  note and heuristic recommendations are returned. Use `--no-hypopg` to skip
  verification explicitly.
- **Verification semantics:** each candidate is created as a hypothetical index
  with `hypopg_create_index()` (DDL parsed and validated, passed as a bound
  parameter), fresh before/after `EXPLAIN` plans are compared, and
  hypothetical indexes are always reset (`hypopg_reset()`) before and after,
  including on errors. `hypopg` indexes are session-local and never physical;
  reports label them as hypothetical and include explicit notes when
  verification was unavailable, skipped or failed.
- **Compatibility:** PostgreSQL 13–16 is supported when the matching HypoPG
  build is installed. The CI `postgres-hypopg` job runs PostgreSQL 16 with the
  distro HypoPG package and sets `TRACEIMPACT_REQUIRE_HYPOPG=1` so missing
  extension coverage fails the job instead of skipping.
- **Troubleshooting:** `hypopg` not listed in `pg_available_extensions` means
  the server package is not installed on the server; available but not
  installed on a user database means TraceImpact will not create it there
  (run in `scratch`/`docker` isolation or install it manually on a disposable
  database). Unsupported access methods produce a skipped candidate with an
  explanatory note instead of a backend error.

### `ci`

- `baseline` is the default baseline label/id for `traceimpact gate`,
  `traceimpact check` and `traceimpact verify`.
- `fail_on` is optional. **Failure precedence: `--fail-on` CLI option →
  `ci.fail_on` → `thresholds.gate_fail_on`.**
- `report`, `json_report`, `markdown_report` name the files written by
  `traceimpact gate` and `traceimpact check` under `--report-dir` (or the project
  root). They write all three formats unless disabled with `--no-html`,
  `--no-json` or `--no-markdown`.
- `provider` selects the PR/check reporting provider: `auto` (default) uses
  GitHub when a GitHub repository and token (`GITHUB_TOKEN`/`GH_TOKEN`) are
  present, GitLab when GitLab CI context and a token
  (`TRACEIMPACT_GITLAB_TOKEN`/`GITLAB_TOKEN`/`GL_TOKEN`) are present, otherwise
  local; `github` and `gitlab` force a provider; `local` prints the Markdown
  summary only; `none` disables provider resolution. Local runs never make
  network calls.
- `check_name` is the GitHub Check run name and the GitLab commit status name
  (default `TraceImpact`).
- `publish_check` / `publish_comment` toggle Check run/commit status and
  idempotent PR comment/MR note publishing. GitHub requires `checks: write` and
  `pull-requests: write`; GitLab requires a token with `api` scope. The
  summary/comment marker is `<!-- traceimpact:summary -->` in both providers.
  `--no-publish` disables both for one run.
- `changed_queries_only: true` (default) makes `traceimpact check` benchmark only
  queries affected by the detected changes; set to `false` to always benchmark
  the full configured workload. `--all-queries` and `--no-impact` also bypass
  selection for one run.

| `fail_on` | Exit code `10` when… |
|---|---|
| `none` | never (reports and verdict are still produced). |
| `warning` | any finding classified `regression` or `error` has severity `warning` or `critical`. |
| `critical` | any finding classified `regression` or `error` has severity `critical`. |

### `runtime`

Optional section controlling runtime capture defaults and N+1 analysis. All
keys have defaults; omitting the section or running against a 0.4.0 config is
fully compatible. A capture is produced by application code using
`traceimpact.runtime` (see [docs/architecture.md](architecture.md#stage-5-additions-050))
and is analyzed/compared offline by `traceimpact runtime analyze` / `compare`.

| Key | Default | Effect |
|---|---|---|
| `service` | `app` | Service label written to capture metadata and shown in reports. |
| `environment` | `local` | Environment label; mismatches between compared captures produce a warning. |
| `sample_rate` | `1.0` | Probability in `[0, 1]` that a request scope is recorded. Sampled captures report observed counts only and carry a sampling note. |
| `max_events` | `10000` | Maximum query events per capture. Overflow sets `truncated`, increments dropped counters and adds an analysis note. |
| `max_requests` | `1000` | Maximum request scopes (or unscoped single-query records) per capture. |
| `capture_source` | `false` | When `true`, records best-effort relative source file/line/function per query (off for overhead/path privacy). `capture_source` passed to `RuntimeRecorder` takes precedence in code. |
| `min_repetitions` | `5` | Minimum executions of one query shape within a single request to be an N+1 candidate (`>= 2`). CLI `runtime analyze --min-repetitions` overrides. |
| `min_distinct_bindings` | `2` | Minimum distinct opaque binding tokens within a request; fewer are classified `repeated_constant` (`>= 2`). CLI `--min-distinct-bindings` overrides. |
| `min_requests_for_comparison` | `3` | Minimum observed requests on **both** sides before DB-time or request-latency signals are compared. CLI `runtime compare --min-requests` overrides. |

Capture bounds and N+1 thresholds are policy choices; tune them for the
workload. `runtime analyze` thresholds are read from config unless overridden
on the command line. `runtime compare` uses `thresholds.latency_pct` as the
timing materiality threshold (in addition to the minimum request count). The
runtime section does not affect benchmarks, baselines, gates or existing
commands.

---

## Query files and directives

A query file is one or more SQL statements separated by `;`. Comments
immediately before a statement are parsed as directives:

```sql
-- name: order_history
-- description: Recent orders for one customer
-- params: customer_id=1,250,5000
-- tag: critical=true
-- tag: checkout
SELECT o.id, o.status, o.total, o.created_at
FROM orders o
WHERE o.customer_id = :customer_id
ORDER BY o.created_at DESC
LIMIT 20;
```

| Directive | Meaning |
|---|---|
| `-- name: <name>` | Query name and id (unless a `qid` tag overrides the id). |
| `-- description: <text>` | Free-text description shown in reports. |
| `-- params: key=v1,v2,v3` | One parameter set per comma-separated value. Values are coerced: `true`/`false` → bool, `null`/`none` → NULL, integers, floats, quoted strings; otherwise text. |
| `-- params-json: [...]` | Explicit JSON: a list of parameter objects (one per set), a single object (one set), or a scalar (stored as `{"value": ...}`). |
| `-- param-set: a=1,b=x` | Repeatable. Each line is one complete parameter set (multiple keys). |
| `-- param: a=1,b=x` | Repeatable. All lines together form **one** parameter set. |
| `-- tag: key=value` | Free-form tag. |
| `-- tag: name` | Tag with value `"true"`. |

Directive names are case-insensitive; an optional `@` prefix is accepted
(`-- @name: ...`). Lines are only treated as directives when they appear before
the statement's SQL text.

### Parameter sets

- When a query has **one** parameter set, it is measured as `<name>` with id
  `<name>`.
- When a query has **multiple** parameter sets, TraceImpact measures each one
  separately as `<name> #1`, `<name> #2`, … with ids `<id>#1`, `<id>#2`, …
  Each variant gets its own baseline (baseline ids include the query id).
- `benchmarks.parameter_sweep: false` measures only the first set.
- `-- params: 1,250,5000` without `=` binds each value to `:value`; this is
  rarely useful and `params-json` is clearer.

### Placeholders

Named placeholders use `:name` syntax and are converted to psycopg2
`%(name)s` parameters only in SQL code — never inside string literals,
comments, dollar-quoted bodies or `::` casts. Positional `%s` and `$1` styles
can be written literally if the query needs no named parameters.

`-- write-sql` for `traceimpact index test` is executed as raw SQL and does
**not** translate `:name` placeholders; write literal values there.

### Query id tags (`qid`)

Add a comment tag anywhere in the SQL to give a query a stable identity that
survives renames and links to application code:

```sql
/* traceimpact:qid=checkout_recent_orders */
SELECT ...
```

- The qid becomes `Query.id` (and the query id used for baselines and
  matching).
- `traceimpact code extract` records the tag and `traceimpact code map` matches
  benchmark queries by qid first, then by SQL fingerprint.
- The tag is stripped before fingerprint normalisation, so adding or removing
  a qid never changes the SQL fingerprint.
- Characters allowed in a qid: letters, digits, `_`, `-`, `:`, `.`.

### Fingerprints and matching

SQL is normalised with `sqlglot`: comments are removed and every literal,
named placeholder (`:name`), psycopg placeholder (`%(name)s`) and positional
parameter (`%s`, `$1`) becomes an anonymous placeholder. The query
fingerprint is the first 16 hex characters of the SHA-256 of that canonical
form. Literal SQL, `:name`, `%(name)s`, `%s` and `$1` forms of the same
statement therefore share one fingerprint, which is what lets
`code map`, baseline matching by fingerprint and query comparisons line up.

---

## Baselines, labels and identity

- A baseline is the successful measurement of one query variant: SQL,
  parameters, latency samples, plan, buffers and metadata.
- Baseline ids are content-addressed over `query_id`, `query_fingerprint`,
  `plan_fingerprint`, `git_commit`, `environment`, `schema_version` and
  `config_hash`. Saving the same baseline twice is idempotent.
- Labels (`main`, `release-1.4`, …) live in a separate table and point at
  baselines. `traceimpact benchmark --label main` binds the new baselines to
  `main` and replaces previous bindings for that label; the old baselines stay
  stored and remain addressable by id.
- `traceimpact compare` / `gate --baseline <ref>` resolves `latest` (or omitted)
  to the newest baseline per query id, a label to the newest baseline per
  query id bound to that label, and a 16-hex-char id to that single baseline.
- Export/import: `traceimpact baseline export --label main -o main.json` and
  `traceimpact baseline import main.json --label main --replace-label` move
  baselines between machines or CI runs. The file is a JSON array of baseline
  objects (`{"baselines": [...]}` is also accepted).

---

## Configuration errors

Invalid YAML, unknown keys, wrong types or missing config files exit with code
`2`. `traceimpact doctor` checks the config, database connectivity, extensions
and isolation prerequisites before you run a benchmark or gate.
