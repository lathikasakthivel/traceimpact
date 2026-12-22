# CLI reference

```
Usage: planguard [OPTIONS] COMMAND [ARGS]...

  PlanGuard — PostgreSQL performance engineering: plans, benchmarks,
  regressions and CI gates.

Options:
  -V, --version  Show the version and exit.
  -h, --help     Show this message and exit.

Commands:
  analyze    Capture execution plans, measure queries and diagnose...
  baseline   List, save, inspect, export and import performance baselines.
  benchmark  Benchmark queries and (by default) store baselines.
  code       Find SQL in application code and link it to benchmarks,...
  compare    Compare current performance against a stored baseline.
  doctor     Check configuration, database connectivity, extensions and...
  gate       CI gate: benchmark, compare against a baseline, write...
  index      Index intelligence: recommendations, redundancy detection...
  init       Create a PlanGuard configuration in a project.
  report     Generate a report from a stored benchmark run and/or...
  serve      Start the local PlanGuard REST API (requires the 'api' extra).
  version    Print the PlanGuard version.
  workload   Profile query traffic with pg_stat_statements and replay...
```

## Conventions

- **`--config PATH` is a per-command option**, not a group option. When
  omitted, PlanGuard searches the current directory and its parents for
  `planguard.yml`, `planguard.yaml`, `.planguard.yml` or `.planguard.yaml`.
  If none is found, built-in defaults are used and the project root is the
  current directory.
- **Database URL precedence:** `--db URL` → `database.url` in the config →
  `PLANGUARD_DATABASE_URL` → `DATABASE_URL`.
- **Paths** in the config (`metadata.path`, `benchmarks.queries`,
  `migrations_dir`, `seed_script`, `code.roots`, report paths) are resolved
  relative to the directory containing the config file.
- **Isolation:** commands that execute queries (`analyze`, `benchmark`,
  `compare`, `gate`, `workload replay`, `index`) use the configured isolation
  mode (`scratch` by default) unless `--no-isolation` is passed. Isolated runs
  apply migrations and seed data automatically; non-isolated runs never mutate
  the target database unless `benchmarks.setup_target: true`.
- **Reports:** `--format` chooses `terminal`, `json`, `md`/`markdown` or
  `html`; `-o/--output` writes to a file (format inferred from the extension
  when `--format` is not given, otherwise from `--format`). With `--format
  json` and no `-o`, JSON is printed to stdout.
- **Exit codes:** see the table at the end of this document.

---

## `planguard init`

Create `planguard.yml`, a `.planguard/` directory and an example query file.

| Option | Description |
|---|---|
| `--dir DIRECTORY` | Project directory (default `.`). |
| `--database-url TEXT` | Write this URL into `planguard.yml`. |
| `--force` | Overwrite an existing `planguard.yml`. |
| `--example / --no-example` | Create `queries/example.sql` (default: yes). |

```bash
planguard init --database-url postgresql://postgres:postgres@localhost:5432/mydb
```

The generated config contains commented defaults for every section; see
[configuration.md](configuration.md).

---

## `planguard analyze`

Capture execution plans, measure queries and diagnose plan and SQL issues.
Runs isolated (migrations + seed applied) by default; use `--no-isolation` to
analyze an existing database as-is.

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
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
planguard analyze --no-isolation
planguard analyze --queries queries/orders.sql --index --format html -o reports/analysis.html
```

The report includes the run summary, plan diagnostics, SQL pattern findings,
per-query latency and buffer statistics, and (with `--index`) index
recommendations.

---

## `planguard benchmark`

Benchmark queries and store the run plus baselines. With `--label main` the
baselines are bound to that label (existing bindings for the label are
replaced).

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
| `--db TEXT` | Database URL override. |
| `--queries PATH` | Query files/dirs/globs (repeatable). |
| `--label TEXT` | Save resulting baselines under this label. |
| `--iterations INTEGER` | Measured iterations per query. |
| `--warmup INTEGER` | Warmup iterations per query. |
| `--concurrency INTEGER` | Concurrent benchmark workers. |
| `--dataset-sizes INTEGER` | Dataset sizes to benchmark (repeatable). |
| `--no-isolation` | Benchmark the target database directly. |
| `--no-save` | Do not save the run or baselines. |
| `--index` | Include index recommendations in the report. |
| `--format ...` / `-o, --output` | Report format and output file. |

```bash
planguard benchmark --label main
planguard benchmark --label main --no-isolation --format json -o reports/baseline.json
planguard benchmark --dataset-sizes 1000 --dataset-sizes 10000 --label scale-test
```

When several dataset sizes are used, one run/baseline set is stored per size
and file outputs get a `.ds<size>` suffix.

---

## `planguard compare`

Benchmark (or load a stored run with `--run`) and compare it with stored
baselines. Saves the run and comparison in the metadata store.

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
| `--db TEXT` | Database URL override. |
| `--baseline TEXT` | Baseline label, baseline id, or `latest` (default). |
| `--run TEXT` | Compare a stored run instead of benchmarking now. |
| `--queries PATH` | Query files/dirs/globs (repeatable). |
| `--iterations` / `--warmup` / `--concurrency` | Benchmark overrides. |
| `--dataset-sizes INTEGER` | Dataset sizes (repeatable). |
| `--no-isolation` | Benchmark the target database directly. |
| `--fail-on [none\|warning\|critical]` | Exit `10` when regressions exceed this level (default `none`). |
| `--index` | Include index recommendations in the report. |
| `--format ...` / `-o, --output` | Report format and output file. |

```bash
planguard compare --baseline main
planguard compare --baseline main --format json -o reports/comparison.json
planguard compare --run 3f16dce7ceac --baseline main
```

Baseline resolution:

- `latest` (or omitted): the most recent baseline per query id across the store.
- a label: the most recent baseline per query id among baselines bound to that label.
- a baseline id: that single baseline.

Queries are matched to baselines by query id first, then by SQL fingerprint.
Unmatched current queries are reported as `new`; baselines not present in the
run are reported as `missing`.

---

## `planguard gate`

CI gate: benchmark, compare against a baseline, write reports and exit with
code `10` when regressions exceed the configured policy.

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
| `--db TEXT` | Database URL override. |
| `--baseline TEXT` | Baseline label/id (default: `ci.baseline`). |
| `--fail-on [none\|warning\|critical]` | Failure policy. Default: `ci.fail_on`, then `thresholds.gate_fail_on`. |
| `--queries PATH` | Query files/dirs/globs (repeatable). |
| `--iterations` / `--warmup` / `--concurrency` | Benchmark overrides. |
| `--dataset-sizes INTEGER` | Dataset sizes (repeatable). |
| `--no-isolation` | Benchmark the target database directly. |
| `--report-dir TEXT` | Directory for HTML/JSON/Markdown reports (default: project root). |
| `--html / --no-html` | Write the HTML report (default: on). |
| `--json / --no-json` | Write the JSON report (default: on). |
| `--markdown / --no-markdown` | Write the Markdown report (default: on). |
| `--update-baseline` | Save the current run as the new baseline for the label — only if no query regressed or errored. |
| `--format [terminal\|json\|md\|markdown]` | Console output format (default `terminal`). |

```bash
planguard gate --baseline main
planguard gate --baseline main --fail-on critical --report-dir reports
planguard gate --config planguard-regression.yml --baseline main --format json
```

Report files are named by `ci.report`, `ci.json_report` and
`ci.markdown_report` (defaults: `planguard-report.html`, `.json`, `.md`) and
written relative to the report root — the project root by default, or
`--report-dir` when given. With multiple dataset sizes the files get a
`.ds<size>` suffix before the extension. Reports are written before the exit
code is raised, so they exist even when the gate fails.

Failure policy:

| `fail_on` | Gate fails (exit `10`) when… |
|---|---|
| `none` | never (still writes reports and prints the verdict). |
| `warning` | any finding classified `regression` or `error` has severity `warning` or `critical`. |
| `critical` | any finding classified `regression` or `error` has severity `critical`. |

`compare` uses the same policy via its `--fail-on` option (default `none`).

---

## `planguard baseline`

Manage stored baselines.

### `baseline list`

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
| `--label TEXT` | Only baselines bound to this label. |
| `--fingerprint TEXT` | Only baselines for this query fingerprint. |
| `--environment TEXT` | Only baselines for this environment. |
| `--limit INTEGER` | Maximum rows (default `100`). |
| `--json` | Print JSON (`BaselineSummary` objects: `id`, `label`, `query_fingerprint`, `query_name`, `environment`, `git_branch`, `git_commit`, `schema_version`, `p95_ms`, `created_at`). |

```bash
planguard baseline list --label main
planguard baseline list --json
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
planguard baseline save --run 3f16dce7ceac --label release-1.4
planguard baseline save --label main --no-isolation
```

### `baseline show BASELINE_ID`

Show one baseline in detail (`--json` for the full object, including SQL,
latency samples, plan and buffers).

### `baseline delete [BASELINE_ID]`

Delete a baseline by id, or remove a label binding with `--label LABEL`
(baselines are kept when deleting a label binding).

```bash
planguard baseline delete 3f16dce7ceac
planguard baseline delete --label release-1.4
```

### `baseline export`

Export baselines as a portable JSON array.

| Option | Description |
|---|---|
| `--label TEXT` | Export only baselines bound to this label. |
| `-o, --output TEXT` | Output file (default: stdout). |

```bash
planguard baseline export --label main -o baselines/main.json
```

### `baseline import SOURCE`

Import baselines from a JSON export (array or `{"baselines": [...]}`).

| Option | Description |
|---|---|
| `--label TEXT` | Bind imported baselines to this label. |
| `--replace-label` | Replace existing bindings for the label. |

```bash
planguard baseline import baselines/main.json --label main --replace-label
```

---

## `planguard report`

Generate a report from a stored run and/or comparison.

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
| `--run TEXT` | Stored run id or `latest` (default `latest`). |
| `--comparison TEXT` | Stored comparison id or `latest`. |
| `--index` | Include index recommendations. |
| `--format [terminal\|json\|md\|markdown\|html]` | Output format (default `html`). |
| `-o, --output TEXT` | Output file (default `planguard-report.<ext>`). |

```bash
planguard report --comparison latest --format markdown -o reports/latest.md
planguard report --run latest --format html
```

---

## `planguard index`

### `index recommend`

Recommend missing indexes, flag redundant existing indexes and (with HypoPG)
verify candidates.

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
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
planguard index recommend
planguard index recommend --no-hypopg --format json -o reports/index.json
planguard index recommend --run 3f16dce7ceac
```

Recommendations include the `CREATE INDEX` DDL, method (`btree`/`gin`),
benefit (`high`/`medium`/`low`), confidence, reason, related queries, storage
estimate and (when measured) HypoPG read-cost improvement and write overhead.

### `index test`

Measure a candidate index's read benefit and write overhead in isolation.

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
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
planguard index test --index 1
planguard index test --ddl "CREATE INDEX idx_orders_customer_created_at ON orders (customer_id, created_at DESC)" \
  --query-id order_history#1 \
  --write-sql "INSERT INTO orders (customer_id, status, total) VALUES (1, 'paid', 10.0)"
```

With `isolation.mode: none` the command refuses to touch the target database
unless `--allow-external` is passed; it then creates the index, measures, and
drops the index afterwards. In isolated modes the database is throw-away and
migrations/seed are applied first.

---

## `planguard workload`

### `workload profile`

Capture the top queries from `pg_stat_statements` on the configured database
(requires the extension).

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
| `--db TEXT` | Database URL override. |
| `--limit INTEGER` | Number of statements (default `50`). |
| `--min-calls INTEGER` | Minimum call count (default `1`). |
| `--environment TEXT` | Environment label stored in the profile (default: project name). |
| `-o, --output TEXT` | Write the workload profile as JSON. |
| `--json` | Print JSON instead of a table. |

```bash
planguard workload profile --limit 30 -o workload.json
```

### `workload replay PROFILE_FILE`

Replay a captured workload profile with concurrency. In isolated modes the
scratch/docker database is prepared from migrations + seed first; each
statement runs through the rollback-only measurement path.

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
| `--db TEXT` | Database URL override. |
| `--concurrency INTEGER` | Worker threads (default `4`). |
| `--iterations INTEGER` | Passes over the workload per worker (default `1`). |
| `--duration FLOAT` | Run for N seconds instead of a fixed iteration count. |
| `--no-isolation` | Replay against the configured database directly. |
| `--json` | Print JSON results. |

Statements with bind parameters (`$1`, `$2`), session/transaction control and
DDL are filtered out before replay.

```bash
planguard workload replay workload.json --concurrency 8 --duration 30
```

---

## `planguard code`

### `code extract`

Extract SQL queries from application source code (currently Python: raw DB-API
`execute()` calls, SQLAlchemy `text()` / `execute(text())`, Django
`Model.objects.raw()`, generic helper calls receiving SQL string literals, and
ORM builder calls such as `session.query(Model)`).

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
| `--root PATH` | Source root/file (repeatable; default `code.roots`). |
| `--language TEXT` | Languages to scan (repeatable; currently `python`). |
| `-o, --output TEXT` | Write results as JSON. |
| `--json` | Print JSON. |

```bash
planguard code extract --root src --json
```

### `code map`

Map benchmark queries to their locations in application code. Matching uses
the `/* planguard:qid=<id> */` tag first, then SQL fingerprint equality.

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
| `--queries PATH` | Query files/globs (repeatable; default `benchmarks.queries`). |
| `--root PATH` | Source root/file (repeatable; default `code.roots`). |
| `--json` | Print JSON: `{query_id: {query_fingerprint, match_type, locations: [...]}}`. |

```bash
planguard code map
planguard code map --json
```

---

## `planguard doctor`

Check configuration, database connectivity, extensions (`pg_stat_statements`,
HypoPG), Docker, git repository metadata and the metadata store. Optional
checks report `FAIL`/`WARN` without failing the command; configuration or
connectivity problems are reported clearly.

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
| `--db TEXT` | Database URL override. |

```bash
planguard doctor
```

---

## `planguard serve`

Start the local REST API (requires `pip install -e ".[api]"`).

| Option | Description |
|---|---|
| `--config PATH` | Path to `planguard.yml`. |
| `--host TEXT` | Bind address (default `127.0.0.1`). |
| `--port INTEGER` | Port (default `8765`). |
| `--reload` | Auto-reload on code changes (development). |

```bash
planguard serve --port 8765
```

Endpoints are listed in [architecture.md](architecture.md#optional-rest-api).
There is no authentication layer; keep the default localhost binding.

---

## `planguard version`

Print the PlanGuard version (`planguard --version` / `-V` also works).

---

## Exit codes

| Code | Meaning |
|---:|---|
| `0` | Success |
| `1` | Generic PlanGuard error |
| `2` | Configuration error |
| `3` | Database connection error |
| `4` | Database adapter error (including missing extensions) |
| `5` | SQL or plan parse error |
| `6` | Benchmark error |
| `7` | Isolation error (scratch database / Docker) |
| `8` | Metadata store error |
| `10` | Performance gate failed (`RegressionDetected`) |
| `130` | Interrupted (Ctrl-C) |
