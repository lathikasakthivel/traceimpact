# CLI reference

```
Usage: traceimpact [OPTIONS] COMMAND [ARGS]...

  TraceImpact — PostgreSQL performance engineering: plans, benchmarks,
  regressions and CI gates.

Options:
  -V, --version  Show the version and exit.
  -h, --help     Show this message and exit.

Commands:
  analyze    Capture execution plans, measure queries and diagnose...
  baseline   List, save, inspect, export and import performance baselines.
  benchmark  Benchmark queries and (by default) store baselines.
  check      PR / local check: benchmark affected queries, compare with...
  code       Find SQL in application code and link it to benchmarks,...
  compare    Compare current performance against a stored baseline.
  doctor     Check configuration, database connectivity, extensions and...
  drift      Detect drift between migration-defined and live database...
  gate       CI gate: benchmark, compare against a baseline, write...
  impact     Analyse how schema/SQL/code changes affect queries...
  index      Index intelligence: recommendations, redundancy detection...
  init       Create a tailored TraceImpact configuration by inspecting...
  migrate    Copy legacy PlanGuard config/state to TraceImpact locations...
  report     Generate a report from a stored benchmark run and/or...
  runtime    Application runtime intelligence: observe queries in...
  scan       Inspect a project: frameworks, queries, migrations, seed...
  serve      Start the TraceImpact REST API (requires the 'api' extra).
  verify     Evaluate whether a fix resolves a regression and what it...
  version    Print the TraceImpact version.
  workload   Profile query traffic with pg_stat_statements and replay...
```

## Conventions

- **`--config PATH` is a per-command option**, not a group option. When
  omitted, TraceImpact searches the current directory and its parents for
  `traceimpact.yml`, `traceimpact.yaml`, `.traceimpact.yml` or `.traceimpact.yaml`.
  If none is found, built-in defaults are used and the project root is the
  current directory.
- **Entry points:** `traceimpact …` and `python -m traceimpact …` are equivalent.
  The deprecated `planguard …` / `python -m planguard …` aliases invoke the same
  CLI and print a deprecation warning to stderr.
- **Legacy names:** canonical config discovery checks `traceimpact.yml`,
  `traceimpact.yaml`, `.traceimpact.yml` and `.traceimpact.yaml`; if none is
  found, legacy `planguard.yml`/`.yaml` and `.planguard.yml`/`.yaml` files are
  still discovered (a warning is shown where relevant). `PLANGUARD_*` env var
  aliases remain accepted; canonical `TRACEIMPACT_*` values win. See
  [migration.md](migration.md).
- **Database URL precedence:** `--db URL` → `database.url` in the config →
  `TRACEIMPACT_DATABASE_URL` (or legacy `PLANGUARD_DATABASE_URL`) → `DATABASE_URL`.
- **`.env`:** when the config is loaded, a `.env` file in the project directory
  (or current directory when no config exists) is parsed before `${VAR}`
  expansion. Existing environment variables always win; `.env` never overrides
  them.
- **Paths** in the config (`metadata.path`, `benchmarks.queries`,
  `migrations_dir`, `seed_script`, `code.roots`, report paths) are resolved
  relative to the directory containing the config file.
- **Isolation:** commands that execute queries (`analyze`, `benchmark`,
  `compare`, `gate`, `check`, `verify`, `workload replay`, `index`) use the
  configured isolation mode (`scratch` by default) unless `--no-isolation` is
  passed. Isolated runs apply migrations and seed data automatically;
  non-isolated runs never mutate the target database unless
  `benchmarks.setup_target: true`. `verify` and `index test` additionally
  require `--allow-external` for reversible fixes on a `none` target.
- **Reports:** `--format` chooses `terminal`, `json`, `md`/`markdown` or
  `html`; `-o/--output` writes to a file (format inferred from the extension
  when `--format` is not given, otherwise from `--format`). With `--format
  json` and no `-o`, JSON is printed to stdout.
- **Exit codes:** see the table at the end of this document.

---

## `traceimpact scan`

Read-only project discovery. It inspects manifests and file layout for
frameworks/ORMs and migration tools, finds SQL query files, extracts SQL
embedded in Python code, locates seed data and migration directories, and
collects PostgreSQL URL candidates from the environment, `.env`, existing
config, `alembic.ini`, Django settings and `docker-compose` files. It never
executes application code and never modifies a database. Credentials are masked
in human and JSON output.

| Option | Description |
|---|---|
| `--dir DIRECTORY` | Project directory to inspect (default `.`). |
| `--json` | Print discovery results as JSON. |
| `--write-queries PATH` | Export SQL found in application code to this query file (e.g. `queries/discovered.sql`). |
| `--check-db` | Probe the discovered PostgreSQL URL with a read-only connection. |
| `--db URL` | Probe this database URL instead of the discovered one (implies a probe). |

```bash
traceimpact scan
traceimpact scan --check-db
traceimpact scan --write-queries queries/discovered.sql --json
```

Discovered frameworks include Django, Flask, FastAPI, SQLAlchemy, Alembic,
Prisma, TypeORM, Sequelize, Knex, Drizzle, node-postgres, Rails and Go SQL
projects; detection is advisory and does not restrict query discovery.

---

## `traceimpact init`

Inspect the project (same discovery as `scan`) and generate a tailored
`traceimpact.yml` with a commented configuration, plus queries:

- if query files are discovered, they are referenced by `benchmarks.queries`;
- otherwise SQL embedded in application code is exported to
  `queries/discovered.sql` (disable with `--no-extract-queries`);
- if no queries exist at all and `--example` is on (default), a small
  `queries/example.sql` is created.

| Option | Description |
|---|---|
| `--dir DIRECTORY` | Project directory (default `.`). |
| `--database-url TEXT` | Write this URL into `traceimpact.yml` (otherwise a discovered candidate or placeholder is used). Must be a PostgreSQL URL (`postgres://` and `postgresql+driver://` spellings are normalized); invalid/non-PostgreSQL URLs exit `2` without writing the config and credentials are masked. |
| `--force` | Overwrite an existing `traceimpact.yml`. Without `--database-url`, a stale URL from the old config is not carried over. |
| `--example / --no-example` | Create `queries/example.sql` when no queries are discovered (default: yes). |
| `--extract-queries / --no-extract-queries` | Export SQL found in application code when no query files exist (default: yes). |
| `--check-db` | Probe the discovered PostgreSQL URL (read-only connection). |

```bash
traceimpact init --database-url postgresql://postgres:postgres@localhost:5432/mydb
traceimpact init --dir ./service --check-db --no-example
```

The generated config contains commented defaults for every section; see
[configuration.md](configuration.md). After writing it, `init` prints
platform-aware next steps (PowerShell on Windows, POSIX exports on Linux/macOS)
covering `doctor`, `benchmark --label main` and `check --baseline main`.

---

## `traceimpact migrate`

Non-destructively copy a legacy PlanGuard configuration/state to canonical
TraceImpact names. The command never deletes originals and never overwrites
existing TraceImpact files; re-running is idempotent. Legacy files copied are
`planguard*.yml` → `traceimpact*.yml` (with known legacy defaults rewritten)
and `.planguard/*` → `.traceimpact/*` (with `planguard.db` copied as
`traceimpact.db`). See [migration.md](migration.md) for compatibility details,
verification and rollback/recovery.

| Option | Description |
|---|---|
| `--dir DIRECTORY` | Project directory containing legacy PlanGuard files (default `.`). |
| `--dry-run` | Report what would be copied (`would_create`/`would_copy`) without writing. |
| `--json` | Emit the full migration report as JSON (`root`, `dry_run`, `changed`, `would_change`, `actions`). |

```bash
traceimpact migrate --dry-run
traceimpact migrate --dir .
traceimpact migrate --json
```

Exit codes: `0` on success (including "nothing to migrate" / "nothing changed"),
`2` if the directory is missing or a copy fails with a configuration error.

---

## `traceimpact analyze`

Capture execution plans, measure queries and diagnose plan and SQL issues.
Runs isolated (migrations + seed applied) by default; use `--no-isolation` to
analyze an existing database as-is.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Database URL override. |
| `--queries PATH` | Query files/dirs/globs (repeatable; overrides `benchmarks.queries`). |
| `--iterations INTEGER` | Measured iterations per query. |
| `--warmup INTEGER` | Warmup iterations per query. |
| `--concurrency INTEGER` | Concurrent benchmark workers. |
| `--dataset-sizes INTEGER` | Dataset sizes to benchmark (repeatable). |
| `--no-isolation` | Run against the configured database directly. |
| `--index / --no-index` | Also produce index recommendations. |
| `--hypopg / --no-hypopg` | Verify index candidates with HypoPG when available (default: on). |
| `--format [terminal\|json\|md\|markdown\|html]` | Output format (default `terminal`). |
| `-o, --output TEXT` | Report output file. |
| `--save` | Save the benchmark run in the metadata store. |

```bash
traceimpact analyze --no-isolation
traceimpact analyze --queries queries/orders.sql --index --format html -o reports/analysis.html
```

The report includes the run summary, plan diagnostics, SQL pattern findings,
per-query latency and buffer statistics, and (with `--index`) index
recommendations.

---

## `traceimpact benchmark`

Benchmark queries and store the run plus baselines. With `--label main` the
baselines are bound to that label (existing bindings for the label are
replaced).

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Database URL override. |
| `--queries PATH` | Query files/dirs/globs (repeatable). |
| `--label TEXT` | Save resulting baselines under this label. |
| `--iterations INTEGER` | Measured iterations per query. |
| `--warmup INTEGER` | Warmup iterations per query. |
| `--profile [quick\|standard\|thorough]` | Named sampling profile (5/1, 20/3, 50/10). CLI flags override profile values. |
| `--cache-mode [warm\|cold]` | Session cache policy recorded on the run (`cold` = `DISCARD ALL` before warm-up; does not flush shared/OS buffers). |
| `--concurrency INTEGER` | Concurrent benchmark workers. |
| `--dataset-sizes INTEGER` | Dataset sizes to benchmark (repeatable). |
| `--no-isolation` | Benchmark the target database directly. |
| `--no-save` | Do not save the run or baselines. |
| `--index` | Include index recommendations in the report. |
| `--format ...` / `-o, --output` | Report format and output file. |

```bash
traceimpact benchmark --label main
traceimpact benchmark --label main --no-isolation --format json -o reports/baseline.json
traceimpact benchmark --dataset-sizes 1000 --dataset-sizes 10000 --label scale-test
```

When several dataset sizes are used, one run/baseline set is stored per size
and file outputs get a `.ds<size>` suffix.

---

## `traceimpact compare`

Benchmark (or load a stored run with `--run`) and compare it with stored
baselines. Saves the run and comparison in the metadata store.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Database URL override. |
| `--baseline TEXT` | Baseline label, baseline id, or `latest` (default). |
| `--run TEXT` | Compare a stored run instead of benchmarking now. |
| `--queries PATH` | Query files/dirs/globs (repeatable). |
| `--iterations` / `--warmup` / `--concurrency` | Benchmark overrides. |
| `--profile [quick\|standard\|thorough]` / `--cache-mode [warm\|cold]` | Sampling profile and cache policy overrides (see `benchmark`). |
| `--dataset-sizes INTEGER` | Dataset sizes (repeatable). |
| `--no-isolation` | Benchmark the target database directly. |
| `--fail-on [none\|warning\|critical]` | Exit `10` when regressions exceed this level (default `none`). |
| `--index` | Include index recommendations in the report. |
| `--format ...` / `-o, --output` | Report format and output file. |

```bash
traceimpact compare --baseline main
traceimpact compare --baseline main --format json -o reports/comparison.json
traceimpact compare --run 3f16dce7ceac --baseline main
```

Baseline resolution:

- `latest` (or omitted): the most recent baseline per query id across the store.
- a label: the most recent baseline per query id among baselines bound to that label.
- a baseline id: that single baseline.

Queries are matched to baselines by query id first, then by SQL fingerprint.
Unmatched current queries are reported as `new`; baselines not present in the
run are reported as `missing`.

---

## `traceimpact gate`

CI gate: benchmark, compare against a baseline, write reports and exit with
code `10` when regressions exceed the configured policy.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Database URL override. |
| `--baseline TEXT` | Baseline label/id (default: `ci.baseline`). |
| `--fail-on [none\|warning\|critical]` | Failure policy. Default: `ci.fail_on`, then `thresholds.gate_fail_on`. |
| `--queries PATH` | Query files/dirs/globs (repeatable). |
| `--iterations` / `--warmup` / `--concurrency` | Benchmark overrides. |
| `--profile [quick\|standard\|thorough]` / `--cache-mode [warm\|cold]` | Sampling profile and cache policy overrides (see `benchmark`). |
| `--dataset-sizes INTEGER` | Dataset sizes (repeatable). |
| `--no-isolation` | Benchmark the target database directly. |
| `--report-dir TEXT` | Directory for HTML/JSON/Markdown reports (default: project root). |
| `--html / --no-html` | Write the HTML report (default: on). |
| `--json / --no-json` | Write the JSON report (default: on). |
| `--markdown / --no-markdown` | Write the Markdown report (default: on). |
| `--update-baseline` | Save the current run as the new baseline for the label — only if no query regressed or errored. |
| `--format [terminal\|json\|md\|markdown]` | Console output format (default `terminal`). |

```bash
traceimpact gate --baseline main
traceimpact gate --baseline main --fail-on critical --report-dir reports
traceimpact gate --config traceimpact-regression.yml --baseline main --format json
```

Report files are named by `ci.report`, `ci.json_report` and
`ci.markdown_report` (defaults: `traceimpact-report.html`, `.json`, `.md`) and
written relative to the report root — the project root by default, or
`--report-dir` when given. With multiple dataset sizes the files get a
`.ds<size>` suffix before the extension. Reports are written before the exit
code is raised, so they exist even when the gate fails. With `--format json`
stdout contains only the report JSON object (or a JSON array of report objects
when multiple dataset sizes are compared); report-written notices are
suppressed in JSON mode (report files are still written) and CLI failure
details go to stderr.

Failure policy:

| `fail_on` | Gate fails (exit `10`) when… |
|---|---|
| `none` | never (still writes reports and prints the verdict). |
| `warning` | any finding classified `regression` or `error` has severity `warning` or `critical`. |
| `critical` | any finding classified `regression` or `error` has severity `critical`. |

`compare` uses the same policy via its `--fail-on` option (default `none`).

---

## `traceimpact check`

PR / local performance check. Unlike `gate` (which benchmarks the full
configured workload), `check` uses the change-impact engine to benchmark only
queries affected by changed migrations, SQL files or application code, then
compares them against the target-branch baseline and reports like a PR check.

Selection modes:

- **changed** — changed files exist and the impact engine identified affected
  queries; only those are benchmarked (baselines are filtered to them, so
  unrelated baselines do not produce `missing` noise).
- **none** — changed files exist but none can affect the configured queries;
  no benchmarking runs and the command exits `0`.
- **all** — no changed files were detected (clean checkout), `--all-queries`,
  `--no-impact`, or `ci.changed_queries_only: false`; the full workload is
  benchmarked.

If a base ref is configured but not present locally (for example a shallow
checkout), selection falls back to `all` and notes it; fetch the base branch
(e.g. `fetch-depth: 0`) to enable changed-query selection.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Database URL override. |
| `--baseline TEXT` | Baseline label/id (default: `ci.baseline`). |
| `--base TEXT` | Base git ref for change detection (default: PR base branch from context). |
| `--fail-on [none\|warning\|critical]` | Failure policy. Default: `ci.fail_on`, then `thresholds.gate_fail_on`. |
| `--queries PATH` | Query files/dirs/globs (repeatable). |
| `--all-queries` | Benchmark all configured queries instead of changed-query selection. |
| `--no-impact` | Skip schema/code impact analysis (implies benchmarking all queries). |
| `--iterations` / `--warmup` / `--concurrency` | Benchmark overrides. |
| `--profile [quick\|standard\|thorough]` / `--cache-mode [warm\|cold]` | Sampling profile and cache policy overrides (see `benchmark`). |
| `--dataset-sizes INTEGER` | Dataset sizes (repeatable). |
| `--no-isolation` | Benchmark the target database directly. |
| `--report-dir TEXT` | Directory for HTML/JSON/Markdown reports (default: project root). |
| `--html / --no-html`, `--json / --no-json`, `--markdown / --no-markdown` | Toggle report formats (all on by default). |
| `--publish / --no-publish` | Publish the GitHub Check run / PR comment when a provider is configured (default: on; no-op locally). |
| `--format [terminal\|json]` | Console output format (default `terminal`). |
| `-o, --output TEXT` | Write the JSON check summary to this file (`--format json`). |

```bash
traceimpact check --baseline main
traceimpact check --base origin/main --fail-on critical
traceimpact check --all-queries --no-publish --format json -o reports/check.json
```

Publishing:

- Provider resolution comes from `ci.provider` (`auto` default): `github` when
  a GitHub repository + token are present in the environment, `gitlab` when
  GitLab CI context + a token (`TRACEIMPACT_GITLAB_TOKEN`, `GITLAB_TOKEN` or
  `GL_TOKEN`) are present, otherwise `local`; `local` prints the Markdown
  summary and never contacts a network; `none` disables publishing. `github`
  and `gitlab` can also be forced explicitly.
- With the GitHub provider, `check` creates/updates a Check run named by
  `ci.check_name` (`publish_check`) and posts/updates one PR comment marked
  with `<!-- traceimpact:summary -->` (`publish_comment`) so repeated pushes do
  not spam the PR. Requires `checks: write` and `pull-requests: write`.
- With the GitLab provider, `check` publishes a commit status for the pipeline
  commit (name `ci.check_name`, `publish_check`) and creates/updates one
  merge-request note containing `<!-- traceimpact:summary -->`
  (`publish_comment`). Requires a token with `api` scope
  (`TRACEIMPACT_GITLAB_TOKEN`); `CI_PROJECT_ID`/`CI_PROJECT_PATH`,
  `CI_COMMIT_SHA` and `CI_MERGE_REQUEST_IID` come from the runner environment.
- The provider interface is provider-neutral (`traceimpact/ci/provider.py`);
  GitHub and GitLab share the stdlib HTTP transport in `traceimpact/ci/http.py`.
  Other CI providers can be added without changing `check`.

The JSON summary (`--format json`) contains `ok`, `fail_on`, `baseline`,
`context`, `selection` (mode, changed files, migration/SQL files, affected
query ids, reasons, notes, impact id), `impact_id`, `pairs` (run id, dataset
size, full comparison report), `reports`, `published` and `summary` (Markdown).

Exit codes: `0` pass or nothing affected; `10` regressions exceed `fail_on`;
`2/3/6/7/8` for configuration/connection/benchmark/isolation/storage errors
(for example, no stored baselines match the selected queries).

---

## `traceimpact impact`

Persistent, version-aware change-impact analysis. Reconstructs schema catalogs
from ordered migrations, diffs previous vs current state, parses changed
migrations/SQL and application code, and attributes them to configured queries.
Records are stored in the SQLite store (`impacts`, `fix_candidates`,
`verifications`) and have content-addressed ids tied to schema versions,
commit, query fingerprints and changes.

### `impact analyze`

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--base REF` | Base git ref to compare migrations and changed files against. |
| `--migration PATH` | Changed migration file(s) to analyse (repeatable; overrides git detection). |
| `--changed-file PATH` | Explicit changed file path(s) (repeatable; overrides git detection). |
| `--queries PATH` | Query files/dirs/globs (repeatable). |
| `--no-code` | Skip application-code attribution. |
| `--no-save` | Do not persist the impact record. |
| `--format [terminal\|json]` | Output format (default `terminal`). |
| `-o, --output TEXT` | Write JSON output to a file. |

Without explicit `--migration`/`--changed-file`, changed migrations are detected
from git (base ref, `ci.baseline`, or working tree); if none are changed, the
latest migration is analysed by default (use `impact analyze` with an explicit
change set to avoid that). When `--changed-file` is supplied without a base ref
or explicit migrations, only migrations in that change set are analysed.

```bash
traceimpact impact analyze --migration migrations/002_regression.sql
traceimpact impact analyze --base origin/main --format json -o impact.json
```

Output includes: schema changes (operation, table, columns, index, prior
definition, file/line, risk, reason), affected queries in priority order with
reasons, affected tables/columns/indexes/constraints, source references,
migration files, fix candidates, unaffected query ids and a summary.

### `impact list`

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--limit INTEGER` | Maximum rows (default `20`). |
| `--schema-version TEXT` | Filter by schema version. |
| `--json` | Print JSON. |

### `impact show IMPACT_ID`

Show one record (`latest` accepted) with schema changes, affected queries and
fix candidates. Options: `--config`, `--json`, `--no-sql` (hide candidate SQL).

### `impact candidates [IMPACT_ID]`

List fix candidates for a record (default `latest`) with kind, title, targets,
rationale, SQL and status. Candidate kinds include `restore_index`,
`create_index` and `analyze`; candidates are hypotheses, not applied changes.
Options: `--config`, `--json`.

### `impact compose CANDIDATE_ID...`

Compose two or more fix candidates into a combined fix plan. Reports whether the
members are compatible (conflicting/duplicate definitions, duplicate index
names), redundant members, interactions, warnings, expected effects, target
queries and the combined SQL. Incompatible compositions exit `10`.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--json` | Print JSON (`CompositionResult`). |
| `-o, --output TEXT` | Write JSON output to a file. |

```bash
traceimpact impact compose <restore-index-id> <create-index-id>
traceimpact impact compose <id-1> <id-2> --json
```

### `impact delete IMPACT_ID`

Delete a stored impact record together with its candidates and verifications.

```bash
traceimpact impact list
traceimpact impact show latest
traceimpact impact candidates latest --json
traceimpact impact delete <impact-id>
```

---

## `traceimpact drift`

Compare the schema defined by ordered migration files with a live PostgreSQL
schema (or with a migration replay applied in isolation).

Without `--replay`, TraceImpact introspects the target database (default:
configured database / `--db`) and compares tables, columns, indexes and
constraints against the catalog reconstructed from migrations. Named
constraints generated by PostgreSQL are ignored to avoid false positives;
unknown constraint kinds are noted rather than reported as drift. With
`--replay`, migrations are applied in a scratch/docker database (never on the
target) and that replayed schema is introspected — useful to audit a target or
verify that migrations reproduce it without touching it.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Target PostgreSQL URL (defaults to config/env). |
| `--migration PATH` | Migration file(s) to compare (repeatable; defaults to `benchmarks.migrations_dir`). |
| `--schema TEXT` | Schema name(s) to introspect (repeatable; default `current_schema()`). |
| `--replay` | Apply migrations in an isolated scratch/docker database and introspect that instead of the target. |
| `--format [terminal\|json]` | Output format (default `terminal`). |
| `-o, --output TEXT` | Write JSON output to a file. |
| `--no-fail` | Exit `0` even when drift is detected. |

```bash
traceimpact drift --db postgresql://postgres@localhost:5432/mydb
traceimpact drift --replay --no-fail --format json -o reports/drift.json
traceimpact drift --schema public --schema billing
```

The report (`SchemaDriftReport`) contains `drifted`, `items` (operation,
direction `missing_in_live`/`extra_in_live`/`different`, table, column, index
or constraint, expected/actual, risk, reason), expected/live tables, counts,
migration/live schema versions and notes. Exit codes: `0` in sync or
`--no-fail`; `10` when drift is detected; `2/3/4/7` for configuration/
connection/adapter/isolation errors.

---

## `traceimpact verify`

Counterfactual verification of a fix candidate (or several composed
candidates) or arbitrary fix SQL. Measures the target queries before the fix,
applies the fix in an isolated database (`scratch`/`docker`), measures again,
compares both states against the stored baseline, and reports whether the
regression was resolved, whether new regressions were introduced, and the
write/storage/lock/throughput costs.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Database URL override. |
| `--candidate ID` | Fix candidate id from `impact candidates`; repeat to compose candidates and verify the combined fix. |
| `--impact ID` | Impact record id used to select target queries when no `--query` is given. |
| `--sql TEXT` | Inline fix SQL to evaluate. |
| `--file PATH` | SQL file containing the fix to evaluate. |
| `--query ID` | Restrict verification to these query ids (repeatable). |
| `--queries PATH` | Query files/dirs/globs (repeatable). |
| `--baseline TEXT` | Baseline label/id to judge resolution against (default: `ci.baseline`). |
| `--iterations` / `--warmup` | Benchmark overrides. |
| `--concurrency INTEGER` | Run a concurrent load probe with this many workers (default `1` = off). Records latency and throughput (QPS) before/after. |
| `--write-sql TEXT` | Write statement (INSERT/UPDATE/DELETE) used to measure index write overhead. |
| `--write-iterations INTEGER` | Write-measurement iterations (default `5`). |
| `--allow-external` | Allow reversible `CREATE INDEX`/`ANALYZE` fixes on a non-isolated target; created indexes are dropped afterwards. |
| `--no-lock-probe` | Skip the empirical isolated DDL lock-contention probe. |
| `--no-save` | Do not persist the verification result. |
| `--format [terminal\|json]` | Output format (default `terminal`). |
| `-o, --output TEXT` | Write JSON output to a file. |

Verdicts: `resolved`, `partially_resolved`, `not_resolved`, `worse`,
`inconclusive`. The result includes per-query before/after latency, buffer and
plan evidence, resolved/introduced flags, root-cause diagnosis, storage
estimates (and actual `pg_relation_size` where available), write-cost notes,
concurrency latency/throughput notes, static DDL lock/rewrite risks
(`lock_risks`: operation, target, lock mode, blocked reads/writes/DDL, rewrite,
risk, recommendation), the empirical lock probe result (`lock_probe`:
contended/not-contended statements in isolation), composition details when
multiple candidates were passed, and trade-offs. Verification updates the
candidate status in the store (`verified_resolved`,
`verified_partially_resolved`, `verified_not_resolved`, `verified_worse`,
`inconclusive`).

Composition: passing `--candidate` twice or more composes the candidates with
`impact/composition.py` before verification; incompatible compositions are
refused with exit `10` and no database is touched. The empirical lock probe
runs only in isolated modes (`scratch`/`docker`), is skipped for fixes with no
lock-relevant DDL (for example `ANALYZE`, whose `SHARE UPDATE EXCLUSIVE` does
not conflict with ordinary reads/writes), and can be disabled with
`--no-lock-probe`.

Safety: in isolated modes the throw-away database is prepared from migrations
and seed and the fix runs only there. In `isolation.mode: none` the command
refuses to touch the target unless `--allow-external` is passed, and then only
accepts reversible `CREATE INDEX`/`ANALYZE` statements; it refuses
`CREATE INDEX ... IF NOT EXISTS` when the index already exists, and drops
indexes it created afterwards.

Exit codes: `0` for `resolved`/`inconclusive`; `10` for
`partially_resolved`/`not_resolved`/`worse`; `2/3/6/7/8` for errors.

```bash
traceimpact verify --candidate <candidate-id>
traceimpact verify --candidate <candidate-id-1> --candidate <candidate-id-2>
traceimpact verify --file migrations/003_fix.sql
traceimpact verify --impact latest --query order_history#1 --write-sql "INSERT INTO orders (customer_id, status, total) VALUES (1, 'paid', 10.0)" --concurrency 4
```

---

## `traceimpact baseline`

Manage stored baselines.

### `baseline list`

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--label TEXT` | Only baselines bound to this label. |
| `--fingerprint TEXT` | Only baselines for this query fingerprint. |
| `--environment TEXT` | Only baselines for this environment. |
| `--limit INTEGER` | Maximum rows (default `100`). |
| `--json` | Print JSON (`BaselineSummary` objects: `id`, `label`, `query_fingerprint`, `query_name`, `environment`, `git_branch`, `git_commit`, `schema_version`, `p95_ms`, `created_at`). |

```bash
traceimpact baseline list --label main
traceimpact baseline list --json
```

### `baseline save`

Save baselines from a stored run (`--run`) or by running a fresh benchmark.

| Option | Description |
|---|---|
| `--label TEXT` | Label to bind the saved baselines to. |
| `--run TEXT` | Save baselines from a stored benchmark run id. |
| `--queries PATH` | Query files/dirs/globs (fresh benchmark). |
| `--db TEXT` | Database URL override. |
| `--iterations` / `--warmup` / `--concurrency` / `--dataset-sizes` | Benchmark overrides. |
| `--no-isolation` | Benchmark the target database directly. |
| `--no-replace-label` | Keep existing baselines bound to the label. |

```bash
traceimpact baseline save --run 3f16dce7ceac --label release-1.4
traceimpact baseline save --label main --no-isolation
```

### `baseline show BASELINE_ID`

Show one baseline in detail (`--json` for the full object, including SQL,
latency samples, plan and buffers).

### `baseline delete [BASELINE_ID]`

Delete a baseline by id, or remove a label binding with `--label LABEL`
(baselines are kept when deleting a label binding).

```bash
traceimpact baseline delete 3f16dce7ceac
traceimpact baseline delete --label release-1.4
```

### `baseline export`

Export baselines as a portable JSON array.

| Option | Description |
|---|---|
| `--label TEXT` | Export only baselines bound to this label. |
| `-o, --output TEXT` | Output file (default: stdout). |

```bash
traceimpact baseline export --label main -o baselines/main.json
```

### `baseline import SOURCE`

Import baselines from a JSON export (array or `{"baselines": [...]}`).

| Option | Description |
|---|---|
| `--label TEXT` | Bind imported baselines to this label. |
| `--replace-label` | Replace existing bindings for the label. |

```bash
traceimpact baseline import baselines/main.json --label main --replace-label
```

---

## `traceimpact report`

Generate a report from a stored run and/or comparison.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--run TEXT` | Stored run id or `latest` (default `latest`). |
| `--comparison TEXT` | Stored comparison id or `latest`. |
| `--index` | Include index recommendations. |
| `--format [terminal\|json\|md\|markdown\|html]` | Output format (default `html`). |
| `-o, --output TEXT` | Output file (default `traceimpact-report.<ext>`). |

```bash
traceimpact report --comparison latest --format markdown -o reports/latest.md
traceimpact report --run latest --format html
```

---

## `traceimpact index`

### `index recommend`

Recommend missing indexes, flag redundant existing indexes and (with HypoPG)
verify candidates.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Database URL override. |
| `--queries PATH` | Query files/dirs/globs (repeatable). |
| `--run TEXT` | Use a stored benchmark run's plans instead of capturing fresh plans. |
| `--hypopg / --no-hypopg` | Verify candidates with HypoPG when installed (default: on). |
| `--format ...` / `-o, --output` | Output format and file. |

In isolated modes (`scratch`/`docker`) the plan capture, HypoPG verification
and existing-index introspection all run against the isolated database
prepared from `migrations_dir` / seed data. With `isolation.mode: none` the
target database is used read-only.

```bash
traceimpact index recommend
traceimpact index recommend --no-hypopg --format json -o reports/index.json
traceimpact index recommend --run 3f16dce7ceac
```

Recommendations include the `CREATE INDEX` DDL, method (`btree`/`gin`),
benefit (`high`/`medium`/`low`), confidence, reason, related queries, storage
estimate and (when measured) HypoPG read-cost improvement and write overhead.

### `index test`

Measure a candidate index's read benefit and write overhead in isolation.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Database URL override. |
| `--queries PATH` | Query files/dirs/globs (repeatable). |
| `--run TEXT` | Use a stored run's plans to select the candidate. |
| `--index INTEGER` | 1-based recommendation number from `index recommend` (default `1`). |
| `--ddl TEXT` | Test a custom `CREATE INDEX` statement instead of a recommendation. |
| `--query-id TEXT` | Restrict testing to these query ids (repeatable). |
| `--iterations INTEGER` | Measured iterations before/after. |
| `--write-sql TEXT` | Write statement (INSERT/UPDATE/DELETE) used to measure write overhead. Must be self-contained SQL (no `:name` placeholders). |
| `--write-iterations INTEGER` | Write-measurement iterations (default `5`). |
| `--allow-external` | Allow testing on the target database when `isolation.mode: none`; the index is dropped afterwards. |
| `--json` | Print JSON results. |

```bash
traceimpact index test --index 1
traceimpact index test --ddl "CREATE INDEX idx_orders_customer_created_at ON orders (customer_id, created_at DESC)" \
  --query-id order_history#1 \
  --write-sql "INSERT INTO orders (customer_id, status, total) VALUES (1, 'paid', 10.0)"
```

With `isolation.mode: none` the command refuses to touch the target database
unless `--allow-external` is passed; it then creates the index, measures, and
drops the index afterwards. In isolated modes the database is throw-away and
migrations/seed are applied first.

---

## `traceimpact workload`

### `workload profile`

Capture the top queries from `pg_stat_statements` on the configured database
(requires the extension).

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Database URL override. |
| `--limit INTEGER` | Number of statements (default `50`). |
| `--min-calls INTEGER` | Minimum call count (default `1`). |
| `--environment TEXT` | Environment label stored in the profile (default: project name). |
| `-o, --output TEXT` | Write the workload profile as JSON. |
| `--json` | Print JSON instead of a table. |

```bash
traceimpact workload profile --limit 30 -o workload.json
```

### `workload replay PROFILE_FILE`

Replay a captured workload profile with concurrency. In isolated modes the
scratch/docker database is prepared from migrations + seed first; each
statement runs through the rollback-only measurement path.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Database URL override. |
| `--concurrency INTEGER` | Worker threads (default `4`). |
| `--iterations INTEGER` | Passes over the workload per worker (default `1`). |
| `--duration FLOAT` | Run for N seconds instead of a fixed iteration count. |
| `--no-isolation` | Replay against the configured database directly. |
| `--json` | Print JSON results. |

Statements with bind parameters (`$1`, `$2`), session/transaction control and
DDL are filtered out before replay.

```bash
traceimpact workload replay workload.json --concurrency 8 --duration 30
```

---

## `traceimpact code`

### `code extract`

Extract SQL queries from application source code.

- **Python:** raw DB-API `execute()` calls, SQLAlchemy `text()` /
  `execute(text())`, Django `Model.objects.raw()`, generic helper calls
  receiving SQL string literals, and ORM builder chains. Representative
  PostgreSQL SQL is reconstructed for common SQLAlchemy `select()`/`query()`
  and Django QuerySet filter/exclude/order/limit chains (including slicing).
  Untranslatable projections, filters, joins, ordering, grouping, having,
  limits/offsets, distinct/expressions, Django positional args, `Q` objects,
  unknown lookups, relation traversal and annotations return no SQL rather
  than misleading SQL.
- **C# (`csharp` / `c#` / `cs` / `dotnet` / `efcore`):** Entity Framework Core
  raw SQL calls (`FromSqlRaw`, `ExecuteSqlRaw`, `SqlQueryRaw`, …),
  interpolated SQL, and common LINQ chains (for example
  `Where(...).OrderBy(...).Take(...)`) reconstructed to representative
  PostgreSQL SQL. Unsupported calls, leftover lambda parameters,
  interpolated-string predicates and unparseable arguments are refused.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--root PATH` | Source root/file (repeatable; default `code.roots`). |
| `--language TEXT` | Languages to scan (repeatable: `python`, `csharp`; default `code.languages`). |
| `-o, --output TEXT` | Write results as JSON. |
| `--json` | Print JSON. |

```bash
traceimpact code extract --root src --json
```

### `code map`

Map benchmark queries to their locations in application code. Matching uses
the `/* traceimpact:qid=<id> */` tag first, then SQL fingerprint equality.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--queries PATH` | Query files/globs (repeatable; default `benchmarks.queries`). |
| `--root PATH` | Source root/file (repeatable; default `code.roots`). |
| `--json` | Print JSON: `{query_id: {query_fingerprint, match_type, locations: [...]}}`. |

```bash
traceimpact code map
traceimpact code map --json
```

---

## `traceimpact runtime`

Application runtime intelligence: analyze captures recorded in-process by an
instrumented Python application, and compare before/after captures.

Captures are produced with `traceimpact.runtime` (see
[docs/architecture.md](architecture.md#stage-5-additions-050) and
[docs/configuration.md](configuration.md#runtime)). The CLI never connects to
a database and never executes captured SQL. Captures store normalised SQL,
opaque binding tokens, observed endpoint labels and timings — never parameter
values, credentials, query strings or exception messages.

`CAPTURE`, `BEFORE` and `AFTER` are either JSON capture files or
`stored:LABEL` references for captures saved in the local metadata store.
`runtime analyze --stored LABEL` is equivalent to `stored:LABEL`.

### `runtime analyze [CAPTURE]`

Analyze a runtime capture for N+1 patterns, query/endpoint correlation and
per-request DB-time correlation.

| Option | Description |
|---|---|
| `--stored TEXT` | Analyze the capture saved in the local store under `LABEL` (same as `stored:LABEL`). |
| `--save-label TEXT` | Save the capture and its analysis in the local store under `LABEL` (overwrites an existing label). |
| `--config PATH` | Path to `traceimpact.yml`. |
| `--min-repetitions INTEGER` | Minimum executions of one query shape in a request to be an N+1 candidate (default: `runtime.min_repetitions`, `5`; must be `>= 2`). |
| `--min-distinct-bindings INTEGER` | Minimum distinct binding tokens in a request for parameter variation (default: `runtime.min_distinct_bindings`, `2`; must be `>= 2`). |
| `--format [terminal\|json]` | Output format (default `terminal`). |
| `-o, --output TEXT` | Write the JSON analysis to a file. |

The analysis reports:
- per-endpoint request counts, queries/request, N+1 occurrences, redundant
  executions and redundant observed DB time;
- `nplusone_findings` (only `n_plus_one` candidates, with confidence, reason,
  evidence, endpoints, sources and share of DB time);
- `repeated_patterns` (all repeated classifications: `batched`,
  `below_threshold`, `repeated_constant`, `inconclusive_repeat`,
  `n_plus_one`);
- observed query↔endpoint map (`observed` vs `unattributed` provenance, never
  inferred);
- per-request summaries correlating query count, summed observed DB time and
  request duration;
- notes for sampling, truncation, unattributed requests and unscoped queries.

```bash
traceimpact runtime analyze capture.json
traceimpact runtime analyze capture.json --format json -o analysis.json
traceimpact runtime analyze --stored before --save-label before
traceimpact runtime compare stored:before stored:after
```

### `runtime compare BEFORE AFTER`

Compare two captures endpoint-by-endpoint using observed endpoint/method as
the key.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--min-requests INTEGER` | Minimum observed requests on both sides for timing comparison (default: `runtime.min_requests_for_comparison`, `3`; must be `>= 1`). |
| `--fail-on-regression` | Exit with code `10` when the overall verdict is `regressed` or `mixed`. |
| `--format [terminal\|json]` | Output format (default `terminal`). |
| `-o, --output TEXT` | Write the JSON comparison report to a file. |

Comparison rules:
- **Structural signals** always compare observed counts: queries/request is
  material when `abs(delta) >= 0.5` AND (`abs(delta pct) >= 10%` or before is
  zero); N+1 occurrence counts and redundant work are compared directly.
- **Timing signals** (DB time per request, request-latency median and p95) are
  compared only when both captures have at least `min_requests` requests with
  observed timing, and the material threshold is `thresholds.latency_pct`
  (default `20%`). Otherwise timing is shown as insufficient/not comparable.
- Per-endpoint verdicts: `improved`, `regressed`, `mixed`, `unchanged`,
  `inconclusive`, `not_comparable` (endpoint appears on one side only).
- Overall verdict: `regressed`/`improved` when all comparable endpoints agree,
  `mixed` when both improvement and regression signals exist, `unchanged`
  when comparable and no material signal, otherwise `inconclusive`.
- Environment/service/platform/sampling/truncation mismatches and small
  request samples are returned as warnings/notes; each endpoint includes
  human-readable `evidence` strings.

```bash
traceimpact runtime compare before.json after.json
traceimpact runtime compare stored:before stored:after --format json -o comparison.json
traceimpact runtime compare before.json after.json --fail-on-regression   # exits 10 when regressed/mixed
```

Errors: unreadable/invalid capture files, missing/invalid `stored:LABEL`
references and unknown labels exit `2`; metadata-store failures exit `8`;
invalid option values are rejected by Click with exit `2`. JSON output stays
valid when `--save-label` is used (the save confirmation goes to stderr).

---

## `traceimpact doctor`

Check configuration, database connectivity, extensions (`pg_stat_statements`,
HypoPG), Docker, git repository metadata and the metadata store. The table
also reports platform/Python version, active benchmark policy
(`profile`/`cache_mode`/iterations/warm-up/concurrency/isolation), database URL
source and connection result (with failure hints for common PostgreSQL errors),
query files, migrations, seed script and local-first status. Optional checks
report `FAIL`/`WARN` without failing the command; invalid URL syntax is
reported with actionable guidance and masked credentials.

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--db TEXT` | Database URL override. |

```bash
traceimpact doctor
```

---

## `traceimpact serve`

Start the local REST API (requires `pip install -e ".[api]"`).

| Option | Description |
|---|---|
| `--config PATH` | Path to `traceimpact.yml`. |
| `--host TEXT` | Bind address (default `127.0.0.1`; non-loopback requires `--allow-remote`). |
| `--port INTEGER` | Port (default `8765`). |
| `--reload` | Auto-reload on code changes (development). |
| `--allow-remote` | Permit a non-loopback bind; requires `TRACEIMPACT_API_TOKEN` (16+ chars). |
| `--allow-origin TEXT` | Explicit browser origin allowed by CORS (repeatable; wildcard rejected). Disabled by default. |
| `--docs / --no-docs` | Enable or disable `/docs`, `/redoc` and `/openapi.json`. Default: enabled on loopback, disabled in remote mode. |
| `--help` | Show options. |

```bash
# Loopback only (default); docs available; no token required
traceimpact serve --port 8765

# Protect even localhost calls with a bearer token
TRACEIMPACT_API_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')" \
  traceimpact serve --port 8765

# Remote bind requires BOTH --allow-remote and a 16+ character token
TRACEIMPACT_API_TOKEN=... traceimpact serve --host 0.0.0.0 --allow-remote --no-docs \
  --allow-origin https://app.example
```

Security behaviour:

- `serve` refuses a non-loopback `--host` unless `--allow-remote` is passed, and
  refuses remote mode unless `TRACEIMPACT_API_TOKEN` is set and at least 16
  characters. The token is sent as `Authorization: Bearer <token>` and is never
  printed in startup output.
- Setting `TRACEIMPACT_API_TOKEN` on loopback also enables bearer auth for every
  route (including `/docs` and `/openapi.json` if enabled). Missing, malformed or
  wrong tokens return `401` with `WWW-Authenticate: Bearer`.
- Trusted-host validation allows only localhost hosts by default (or the
  explicit loopback host); remote mode passes the host check through to the
  deployment. CORS is off unless explicit origins are passed; wildcard origins
  are rejected. Credentials are disabled for CORS.
- `/health` and all `/api/v1/*` routes are protected when auth is enabled.

Endpoints are listed in [architecture.md](architecture.md#optional-rest-api)
and [security.md](security.md).

---

## `traceimpact version`

Print the TraceImpact version (`traceimpact --version` / `-V` also works).

---

## Exit codes

| Code | Meaning |
|---:|---|
| `0` | Success |
| `1` | Generic TraceImpact error |
| `2` | Configuration error |
| `3` | Database connection error |
| `4` | Database adapter error (including missing extensions) |
| `5` | SQL or plan parse error |
| `6` | Benchmark error |
| `7` | Isolation error (scratch database / Docker) |
| `8` | Metadata store error |
| `10` | Performance gate/check/verify failed, schema drift detected or runtime comparison regressed (`RegressionDetected`) |
| `130` | Interrupted (Ctrl-C) |
