# CI/CD integration

TraceImpact is built to fail a pipeline when a query gets slower and to explain
why. There are two CI entry points:

```
traceimpact check --config traceimpact.yml --baseline main
  1. detect the PR/base branch and the changed files (git diff + untracked)
  2. analyse schema/SQL/code impact to select only affected queries
  3. benchmark those queries (isolated scratch database by default)
  4. compare against the target-branch baseline
  5. write HTML / JSON / Markdown reports, publish a GitHub Check run and an
     idempotent PR summary comment, or a GitLab commit status and an idempotent
     MR note (or print the summary locally)
  6. exit 0 when the policy passes (or nothing is affected), exit 10 on regression

traceimpact gate --config traceimpact.yml --baseline main
  1. benchmark the full configured workload
  2. compare against the stored baseline
  3. write HTML / JSON / Markdown reports
  4. exit 0 when the policy passes, exit 10 when regressions exceed it
```

`check` is the default mode of the GitHub action and reusable workflow; `gate`
remains available for full-workload gating. Everything below is a thin wrapper
around these commands. There is no hosted service, no account and no code
upload: the pipeline runs TraceImpact locally on the CI runner, and only the
Check/comment or commit-status/note metadata is sent to the GitHub or GitLab API
when a token is available.

---

## PR-aware check

`traceimpact check` combines the existing benchmark/compare/regression engine
with the change-impact engine:

| Step | What happens |
|---|---|
| **Context** | Detects GitHub Actions/PR context (`GITHUB_*`, event payload, token) or GitLab CI/MR context (`CI_*`, `GITLAB_CI`, MR IID/base branch), or runs in `local` mode. `--base`/`TRACEIMPACT_BASE_REF` overrides the base ref; `ci.provider` can force `github`, `gitlab`, `local` or `none`. |
| **Change selection** | Changed files are taken from the merge-base with the base ref plus uncommitted/untracked files. Migrations are diffed as versioned schema catalogs; changed SQL files and changed Python application code are attributed to queries. Only affected queries are benchmarked. |
| **No changes** | If no changed files are detected (clean checkout) or `--all-queries` / `--no-impact` / `ci.changed_queries_only: false` is set, the full workload is benchmarked. If changes exist but none affect configured queries, nothing is benchmarked and the check passes (`0`). |
| **Baseline** | `--baseline` or `ci.baseline` resolves against the store; baselines are filtered to the selected queries so unrelated baselines do not appear as `missing`. If no baseline matches, the check exits `8` with a hint to capture one on the base branch. |
| **Impact record** | The impact analysis is persisted in the metadata store (unless there is nothing to report in all-queries mode) and its id appears in the JSON summary. |
| **Reporting** | HTML/JSON/Markdown reports are written before the exit code is raised. In GitHub, a Check run (`ci.check_name`) is created/updated and one PR comment is created or updated in place using the marker `<!-- traceimpact:summary -->`. In GitLab, a commit status (`ci.check_name`) is posted for the pipeline commit and one merge-request note with the same marker is created or updated in place. |
| **Exit** | Same stable codes as `gate`: `0` pass/nothing affected, `10` regressions exceed `fail_on`, `2/3/6/7/8` for configuration/connection/benchmark/isolation/storage errors. |

The provider layer lives in `src/traceimpact/ci/` (`context.py`, `provider.py`,
`github.py`, `gitlab.py`, `http.py`, `summary.py`) and is provider-neutral.
GitHub and GitLab are implemented with stdlib `urllib` (no extra dependency)
through the shared transport in `http.py`; future providers can implement the
same `publish_check` / `publish_comment` interface.

Local simulation of a PR (useful before pushing):

```bash
TRACEIMPACT_BASE_REF=main TRACEIMPACT_PR_NUMBER=42 \
  traceimpact check --config traceimpact.yml --format json --no-publish -o check.json
```

`--format json` includes `context`, `selection` (mode, changed files,
migration/SQL files, affected query ids, reasons, notes), `impact_id`, `pairs`
(run + full comparison), `reports`, `published` and the Markdown `summary`.

---

## Exit codes

| Code | Meaning | Typical CI handling |
|---:|---|---|
| `0` | Gate/check passed (verdict `pass` or `warn` below the failure policy; or no affected queries) | Green build. |
| `10` | Regression detected — findings exceeded the `fail_on` policy | Red build; inspect the report artifact. |
| `2` | Configuration error | Fix `traceimpact.yml` / inputs. |
| `3` | Database connection error | Check the service container / `database-url`. |
| `4` | Adapter error (e.g. missing extension) | Install the extension or adjust the config. |
| `6` | Benchmark error (query failed, seed script failed) | Fix the query/seed; the error message names the query. |
| `7` | Isolation error (no `CREATEDB`, Docker unavailable) | Use the PostgreSQL service container with a superuser, or `isolation.mode: docker`/`none`. |
| `8` | Metadata store error | Check the store path / permissions. |

Codes `1` (generic), `5` (SQL/plan parse) and `130` (interrupted) can also
occur. In a shell, treat `10` as "performance regression" and any other
non-zero as "TraceImpact could not complete the check".

---

## Failure policy

`traceimpact gate` and `traceimpact check` fail when a finding is classified
`regression` or `error` and its severity is at or above the policy level:

| `fail_on` | Fails on |
|---|---|
| `none` | nothing (reports and verdict are still produced; useful for shadow runs) |
| `warning` | `warning` and `critical` findings |
| `critical` | `critical` findings only |

Resolution order (first one set wins):

1. `--fail-on` on the command line (or the `fail-on` input of the action/workflow)
2. `ci.fail_on` in `traceimpact.yml`
3. `thresholds.gate_fail_on` in `traceimpact.yml` (default `warning`)

A `warn` verdict (warning findings below a `critical` policy) still exits `0`.
The verdict is in the console output, the reports and the job summary.

---

## Baseline persistence

A gate is only as good as its baseline. TraceImpact stores baselines in the local
SQLite metadata file (`.traceimpact/traceimpact.db`), which is gitignored. CI
runners start empty, so pick one of these strategies:

### 1. Committed baseline export (recommended for most teams)

Export baselines to a JSON file and commit it (for example
`.traceimpact-baselines/main.json`). Update it on the main branch when a change
is intentional.

```bash
# Locally or in a "update baselines" job on main
traceimpact benchmark --label main --format json -o reports/baseline.json
traceimpact baseline export --label main -o .traceimpact-baselines/main.json
git add .traceimpact-baselines/main.json && git commit -m "chore: refresh query baselines"
```

In the pull-request gate, import the file and compare against the label:

```bash
traceimpact baseline import .traceimpact-baselines/main.json --label main --replace-label
traceimpact gate --baseline main
```

Both the composite action (`baseline-file` input) and the reusable workflow do
the import for you.

### 2. Cache the metadata store

Persist `.traceimpact/` between runs with your CI cache or a workspace volume.
This is convenient for self-hosted runners and for `scratch`/`none` workflows
where the runner is stable, but caches are not guaranteed to be present or
fresh, so the first run on a new cache has no baseline to compare against
(queries are reported as `new`, the gate passes, and you may want
`--update-baseline` on main to seed it).

### 3. Artifact hand-off between jobs

Upload the metadata store or `traceimpact baseline export` output as an artifact
from the main-branch job and download it in the pull-request job. The
reusable workflow's `baseline-file` input accepts a downloaded export.

### 4. Always benchmark the base branch

For maximum freshness, run a job on the target branch (`main`) in the same
pipeline, export its baselines as an artifact, and import them into the gate
job for the pull request. This costs an extra benchmark run but needs no
committed state and compares against exactly the current main.

> **Note on labels:** `traceimpact benchmark --label main` rebinds `main` to the
> new baselines. `traceimpact baseline import ... --label main --replace-label`
> does the same. Old baselines stay in the store and remain addressable by id.

---

## GitHub Actions

Two integrations ship in this repository:

| File | Type | Use when |
|---|---|---|
| `action.yml` (repository root) | Composite action | Your workflow already starts PostgreSQL (service container, docker-compose, external DB) and you want TraceImpact as one step. Defaults to `check` mode. |
| `.github/workflows/traceimpact-gate.yml` | Reusable workflow (`workflow_call`) | You want a complete job: PostgreSQL service container + install + baseline import + PR-aware `check` (or `gate`) + job summary + artifact upload. |

### Composite action

```yaml
name: Performance

on: [pull_request]

permissions:
  contents: read
  checks: write
  pull-requests: write

jobs:
  gate:
    runs-on: ubuntu-latest
    services:
      postgres:
        image: postgres:16
        env:
          POSTGRES_USER: postgres
          POSTGRES_PASSWORD: postgres
          POSTGRES_DB: postgres
        ports: ["5432:5432"]
        options: >-
          --health-cmd "pg_isready -U postgres"
          --health-interval 5s
          --health-timeout 5s
          --health-retries 10
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4
        with:
          fetch-depth: 0   # full history so changed-query selection can find the base branch
          persist-credentials: false

      # The composite action installs TraceImpact from its own checkout
      # ($GITHUB_ACTION_PATH), so check this repository out next to your
      # project. (The reusable workflow's install-spec can use PyPI instead.)
      - name: Check out TraceImpact
        uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4
        with:
          repository: lathikasakthivel/traceimpact
          ref: main
          path: .traceimpact-action
          persist-credentials: false

      - uses: ./.traceimpact-action
        with:
          mode: check
          config: traceimpact.yml
          baseline: main
          baseline-file: .traceimpact-baselines/main.json
          fail-on: warning
          database-url: postgresql://postgres:postgres@localhost:5432/postgres
          report-dir: reports

      - uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4
        if: always()
        with:
          name: traceimpact-reports
          path: reports/
```

If the action lives in the same repository as your application, use
`uses: ./` (with `action.yml` at the repository root) or copy the action into
a subdirectory such as `.github/actions/traceimpact`.

**Inputs**

| Input | Default | Description |
|---|---|---|
| `mode` | `check` | `check` runs `traceimpact check` (changed-query selection, impact analysis, GitHub Check/PR comment); `gate` runs the legacy full-workload `traceimpact gate`. |
| `config` | `traceimpact.yml` | Path to the config file, relative to the job's working directory. |
| `baseline` | `""` | Baseline label or id. Empty uses `ci.baseline` from the config. Also used as the import label when `baseline-file` is set. |
| `baseline-file` | `""` | Optional JSON export (`traceimpact baseline export`). Imported before the run with `--label <baseline> --replace-label` (or unlabelled when `baseline` is empty). |
| `fail-on` | `""` | `none`, `warning` or `critical`. Empty falls back to `ci.fail_on`, then `thresholds.gate_fail_on`. |
| `database-url` | `""` | Passed as `--db`. Empty uses `database.url` / `TRACEIMPACT_DATABASE_URL`. |
| `report-dir` | `""` | Passed as `--report-dir`. Empty writes reports under the project root. |
| `publish` | `true` | In `check` mode, publish the Check run and PR comment when a token is available (`--no-publish` when false). |
| `base-ref` | `""` | Base git ref for change detection; empty uses the PR base branch. |
| `all-queries` | `false` | In `check` mode, benchmark all configured queries instead of changed-query selection. |
| `python-version` | `3.12` | Python used by `actions/setup-python`. |
| `extra-args` | `""` | Extra arguments appended to the TraceImpact command (e.g. `--no-isolation`). |

The step fails with TraceImpact's exit code (typically `10` for a regression),
so `if: always()` on the artifact upload is what makes reports available for
failed runs. The action passes `GITHUB_TOKEN` from `${{ github.token }}` so
`check` can publish the Check run and PR comment when the workflow grants
`checks: write` and `pull-requests: write`.

### Reusable workflow

```yaml
name: Performance

on: [pull_request]

permissions:
  contents: read
  checks: write
  pull-requests: write

jobs:
  performance:
    uses: lathikasakthivel/traceimpact/.github/workflows/traceimpact-gate.yml@main
    with:
      mode: check
      config: traceimpact.yml
      baseline: main
      baseline-file: .traceimpact-baselines/main.json
      install-spec: "git+https://github.com/lathikasakthivel/traceimpact@main"
      fail-on: warning
      report-dir: reports
```

The reusable workflow checks out with `fetch-depth: 0`, starts a `postgres:16`
service container, installs TraceImpact (`install-spec` can be a PyPI name, a git
URL, or a path), imports `baseline-file` when given, runs `traceimpact check`
(default) or `gate`, publishes the Markdown report to the job summary
(`$GITHUB_STEP_SUMMARY`) and uploads the report directory as an artifact
(`if: always()`). The `check` mode additionally publishes the GitHub Check run
and PR comment using the workflow token.

| Input | Default | Description |
|---|---|---|
| `mode` | `check` | `check` (PR-aware) or `gate` (full workload). |
| `config` | `traceimpact.yml` | Config path relative to `working-directory`. |
| `baseline` | `""` | Baseline label/id; empty uses `ci.baseline`. Also the import label. |
| `baseline-file` | `""` | Optional baseline JSON export to import first. |
| `fail-on` | `""` | `none`/`warning`/`critical`; empty uses config (`ci.fail_on` → `thresholds.gate_fail_on`). |
| `database-url` | `postgresql://postgres:postgres@localhost:5432/postgres` | URL of the service container, or your own database. |
| `install-spec` | `traceimpact` | pip install target for TraceImpact. The default resolves from PyPI once a release is published; use a git URL or checkout path until then. |
| `python-version` | `3.12` | Python version. |
| `postgres-image` | `postgres:16` | Service container image. |
| `working-directory` | `.` | Directory containing the config file. |
| `report-dir` | `reports` | Report output directory (passed as `--report-dir`). |
| `publish` | `true` | In `check` mode, publish the Check run and PR comment. |
| `base-ref` | `""` | Base git ref for change detection; empty uses the PR base branch. |
| `all-queries` | `false` | In `check` mode, benchmark all configured queries. |
| `fetch-depth` | `0` | Checkout depth; `0` fetches full history for changed-query selection. |
| `extra-args` | `""` | Extra arguments for the TraceImpact command. |
| `artifact-name` | `traceimpact-reports` | Name of the uploaded artifact. |

**Isolation inside the service container.** The default
`postgresql://postgres:postgres@localhost:5432/postgres` URL is the
maintenance database; the `postgres` superuser has `CREATEDB`, so TraceImpact's
default `scratch` isolation creates and drops a throw-away database per run.
Your project's `migrations_dir` and `seed_script`/`seed_sql` are applied there,
so the benchmark never touches the maintenance database's contents. If your
project does not use migrations, set `isolation.mode: none` and make the service
container itself the throw-away database (it is discarded when the job ends).

### Demo workflow in this repository

`.github/workflows/ci.yml` runs eleven jobs on push to `main` and on pull
requests (all with least-privilege `permissions: contents: read` and
SHA-pinned actions):

1. **unit** - Python 3.10-3.13 matrix: `pyflakes` + `pytest -m "not integration"`.
2. **integration** - PostgreSQL 13, 14, 15 and 16 service-container matrix (`postgres:<version>`), running the core integration suite (`tests/integration` with the dedicated Docker and HypoPG files excluded) with `TRACEIMPACT_TEST_DATABASE_URL` (legacy `PLANGUARD_TEST_DATABASE_URL` is also accepted).
3. **docker-isolation** - hosted Ubuntu Docker daemon, `docker version`, `docker info`, `docker pull postgres:16`, then `pytest -q -m integration tests/integration/test_docker_isolation.py` with `TRACEIMPACT_REQUIRE_DOCKER=1`. Live tests cover container lifecycle, explicit cleanup on success/errors/`keep`, startup/image failure diagnostics, and isolated migrations/seed/benchmark runs that never touch the configured target database. Docker is an optional product dependency; the job exists to validate the Docker isolation path.
4. **postgres-hypopg** - installs `postgresql-16` and `postgresql-16-hypopg` on hosted Ubuntu, verifies PostgreSQL 16 + `hypopg` availability, then runs `tests/integration/test_hypopg_postgres.py` and `tests/integration/test_postgres.py` with `TRACEIMPACT_REQUIRE_HYPOPG=1`. Missing HypoPG fails the job instead of skipping; coverage includes extension lifecycle, hypothetical composite/partial/expression plans, reset/non-physical guarantees, unsupported-method rejection and CLI `index recommend` in scratch isolation.
5. **demo** - installs TraceImpact, runs `traceimpact doctor`, captures a baseline on
   the healthy demo schema, verifies the healthy gate passes, verifies the
   regression config exits with code `10`, generates index recommendations and
   uploads `demo/reports/`.

Optional vs required in product use: core PostgreSQL benchmarking works with
just a database and Python; Docker isolation and HypoPG verification are
optional capabilities. In CI their dedicated jobs are required checks so the
supported paths are exercised live rather than skipped.

### Local validation of Docker and HypoPG paths

```bash
# Docker isolation (Linux containers, daemon running):
docker pull postgres:16
TRACEIMPACT_REQUIRE_DOCKER=1 python -m pytest -q -m integration tests/integration/test_docker_isolation.py

# HypoPG (PostgreSQL 16 with postgresql-16-hypopg installed):
export TRACEIMPACT_TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres
TRACEIMPACT_REQUIRE_HYPOPG=1 python -m pytest -q -m integration \
  tests/integration/test_hypopg_postgres.py tests/integration/test_postgres.py
```

`TRACEIMPACT_REQUIRE_DOCKER=1` and `TRACEIMPACT_REQUIRE_HYPOPG=1` turn a
missing environment into a hard failure. Without them, the corresponding
live tests skip with the exact reason (for example no Docker daemon or
`hypopg` not available). `traceimpact doctor` reports Docker availability and
HypoPG available/installed diagnostics; `TRACEIMPACT_TEST_DOCKER_IMAGE`
overrides the image used by the Docker tests (default `postgres:16`).

---

## GitLab CI

GitLab's `services:` feature gives the job a PostgreSQL container reachable at
the service alias. Install TraceImpact from a checkout, a git URL or PyPI and run
the same `check` (merge-request-aware) or `gate` (full workload) command.
`traceimpact check` detects GitLab CI context from the runner variables and, when
a token is available (`TRACEIMPACT_GITLAB_TOKEN`, `GITLAB_TOKEN` or `GL_TOKEN`),
posts a **commit status** for the pipeline commit (`ci.check_name`) and creates
or updates one **merge-request note** containing `<!-- traceimpact:summary -->`.
Without a token it falls back to `local` mode: it selects changed queries using
git, prints the Markdown summary and writes reports as artifacts.

```yaml
stages:
  - test

performance:
  stage: test
  image: python:3.12
  services:
    - name: postgres:16
      alias: postgres
  variables:
    POSTGRES_USER: postgres
    POSTGRES_PASSWORD: postgres
    POSTGRES_DB: postgres
    TRACEIMPACT_DATABASE_URL: postgresql://postgres:postgres@postgres:5432/postgres
    PIP_CACHE_DIR: "$CI_PROJECT_DIR/.cache/pip"
    # Masked/protected project or group access token with `api` scope.
    # Leave unset to run in local mode (reports only, no MR note/status).
    TRACEIMPACT_GITLAB_TOKEN: "$TRACEIMPACT_GITLAB_TOKEN"
  cache:
    key: pip
    paths:
      - .cache/pip
  before_script:
    - python -m pip install --upgrade pip
    - python -m pip install traceimpact
    - traceimpact --version
  script:
    - traceimpact doctor
    - |
      if [ -f .traceimpact-baselines/main.json ]; then
        traceimpact baseline import .traceimpact-baselines/main.json --label main --replace-label
      fi
    # Merge-request-aware check: base branch/ref comes from CI_MERGE_REQUEST_TARGET_BRANCH_NAME.
    - traceimpact check --baseline main --base "${CI_MERGE_REQUEST_TARGET_BRANCH_NAME:-main}" --report-dir reports
  artifacts:
    when: always
    paths:
      - reports/
    expire_in: 1 week
  # Exit code 10 (regression detected) fails the job.
```

Run the job in a merge-request pipeline (`workflow:rules` / `rules: if:
$CI_PIPELINE_SOURCE == "merge_request_event"` or a branch pipeline with an open
MR). `CI_MERGE_REQUEST_IID` is required for the MR note; the commit status is
posted even without it (for the pipeline commit). Required runner variables for
publishing are `CI_PROJECT_ID` or `CI_PROJECT_PATH`, `CI_COMMIT_SHA` and
`CI_API_V4_URL` (all provided by GitLab). `CI_JOB_TOKEN` is not used because it
cannot create project commit statuses or MR notes; use a project/group access
token with `api` scope stored as a masked CI variable, and keep it off
untrusted fork pipelines.

Notes:

- The status appears on the commit and in the merge-request widget; the
  idempotent MR note is updated in place on later pushes.
- If you vendor TraceImpact next to the application (or use a submodule),
  replace the pip line with `python -m pip install "$CI_PROJECT_DIR/traceimpact"`.
  Until the first PyPI release is published, use a git URL or checkout path.
- Without a committed baseline file, run `traceimpact benchmark --label main`
  first on the default branch (or in an earlier job) and persist
  `.traceimpact/` via `cache:` or artifacts.
- GitLab merge-request checkouts are often shallow. Fetch the target branch
  (`git fetch origin "$CI_MERGE_REQUEST_TARGET_BRANCH_NAME"`) or set
  `GIT_DEPTH` so `--base` resolves locally; if it does not, `check` falls back
  to the full workload and says so in the selection notes.
- To keep the check non-blocking while you tune thresholds, pass
  `--fail-on none` or set `allow_failure: true`; the report still records the
  verdict.

---

## Other CI systems (Jenkins, Buildkite, Azure DevOps, CircleCI, …)

The recipe is the same everywhere:

```bash
python -m pip install traceimpact   # or a git URL / checkout until released on PyPI

# Optional: restore baselines exported from main
traceimpact baseline import baselines/main.json --label main --replace-label

# Run the PR-aware check (or `gate` for the full workload) against a disposable PostgreSQL
export TRACEIMPACT_DATABASE_URL="postgresql://postgres:postgres@db-host:5432/postgres"
traceimpact check --config traceimpact.yml --baseline main --base origin/main --report-dir reports --no-publish
```

Use a disposable PostgreSQL instance (container, service, or scratch server)
so `scratch` isolation can create databases. Archive `reports/` on failure.
Exit code `10` is the only code that means "regression"; everything else
non-zero is an infrastructure or configuration error.

---

## Reports and job summaries

`traceimpact gate` and `traceimpact check` write three files into the report root
(the project root by default, or `--report-dir`):

| File | Config key | Contents |
|---|---|---|
| `traceimpact-report.html` | `ci.report` | Self-contained styled report (summary, verdict, per-query comparison, diagnosis, diagnostics, plan diff highlights). |
| `traceimpact-report.json` | `ci.json_report` | Full machine-readable report (`AnalysisReport` with embedded run and comparison). |
| `traceimpact-report.md` | `ci.markdown_report` | Markdown version for PR comments and job summaries. |

With multiple `dataset_sizes`, files are suffixed with `.ds<size>` (e.g.
`traceimpact-report.ds1000.md`). The files are written even when the gate fails
(exit `10`), because the exit happens after reporting.

`traceimpact check` already publishes an idempotent PR summary comment (with
marker `<!-- traceimpact:summary -->`) and a Check run through the GitHub API
when `GITHUB_TOKEN` and the workflow permissions are available, so no extra
comment action is required for the default `check` mode. For `gate` runs, or
if you prefer the existing actions, append the Markdown report to the job
summary:

```yaml
- name: Publish summary
  if: always()
  run: |
    if [ -f reports/traceimpact-report.md ]; then
      cat reports/traceimpact-report.md >> "$GITHUB_STEP_SUMMARY"
    fi
```

To post a pull-request comment from `gate` reports with the Markdown file, use
your preferred comment action (`gh pr comment`,
`peter-evans/create-or-update-comment`,
`marocchino/sticky-pull-request-comment`, …). For a short console summary
suitable for logs, `traceimpact gate --format json` prints the report JSON to
stdout; `traceimpact check --format json` prints the check summary (selection,
impact id, comparison pairs, publish results, Markdown summary).

### What is in the report

- **Verdict** (`pass`, `warn`, `fail`) and counts by severity/classification.
- **Comparison table** per query: baseline vs current p95, delta %, buffer
  reads, score, severity, classification, confidence.
- **Findings**: reasons, statistical evidence (p-values, effect size), the
  regression score breakdown, layered diagnosis (root cause, contributing
  factors, operator attribution) and plan-diff highlights.
- **Diagnostics**: plan-rule and SQL anti-pattern findings for the current run.
- **Environment**: git commit/branch, PostgreSQL version, dataset size,
  concurrency, config hash.

---

## Pull-request workflow tips

- **Gate on a policy you trust.** Start with `--fail-on critical` to catch
  plan-breaking changes, then tighten to `warning` once your workload and
  runner are stable. Sub-millisecond queries on shared CI runners jitter by
  20–30%, so keep `thresholds.latency_pct` and `min_iterations_for_stats`
  realistic for the runner (see the demo config comments).
- **Tag critical queries.** Use `-- tag: critical=true` in query files or a
  separate query set for the hot path, and gate that set on `warning` while
  the long tail uses `critical`.
- **Refresh baselines deliberately.** Update the committed baseline export in
  a dedicated job/commit on the main branch when a regression is intentional
  (`--update-baseline` on a passing gate does this automatically for the
  metadata store; export afterwards).
- **Use `traceimpact check` as the default PR job.** It benchmarks only queries
  affected by the change set, so PRs that do not touch SQL/migrations stay
  fast; `mode: gate` remains available for full-workload gates.
- **Use `traceimpact impact` / `traceimpact verify` on risky migrations.** Run
  `impact analyze` locally or in the PR job to see affected queries and fix
  candidates, then `verify --candidate <id>` (or `--file migrations/fix.sql`)
  in isolation to measure whether the fix resolves the regression and what it
  costs in writes/storage/concurrency before merging.
- **Keep the report artifact.** HTML and JSON reports make it possible to see
  which operator changed, the row-estimate error and the score without
  re-running anything.
- **Use `traceimpact index recommend` as an advisory step** (not a failing one)
  to surface missing indexes in the PR; run `traceimpact index test --index N`
  locally or in a nightly job to verify read benefit and write cost.

---

## Security and secrets

- TraceImpact never uploads source code, SQL or reports by itself; reports stay
  in the runner's workspace. In `check` mode with the GitHub or GitLab
  provider, only the Check run/commit status and PR/MR summary (counts, query
  names, metrics and report references) are sent to the API using the
  configured token.
- Database URLs can contain passwords. Prefer the CI secret store and
  `TRACEIMPACT_DATABASE_URL` or the action's `database-url` input over committing
  a URL to `traceimpact.yml`. `${VAR:-default}` expansion in the config lets you
  keep a safe local default while CI injects the real URL. A project `.env` is
  read for local convenience but never overrides existing environment
  variables.
- `traceimpact doctor` and `traceimpact scan` mask the password when printing
  connection targets/candidates; `traceimpact check` never serializes the token
  into its JSON context.
- The metadata store is a local SQLite file; no server or daemon is needed.
- Repository Actions (`.github/workflows/ci.yml`,
  `.github/workflows/traceimpact-gate.yml`, `.github/workflows/release.yml`,
  `action.yml`) are pinned to immutable commit SHAs, checkouts set
  `persist-credentials: false`, and workflow permissions are minimal (`contents:
  read` by default; `checks: write`/`pull-requests: write` only for the
  reusable gate; `contents: write` only on the GitHub release job). The
  release workflow publishes only from version tags and uses protected
  environments `pypi` and `github-release`.
- The optional REST API (`traceimpact serve`) binds to `127.0.0.1` by default.
  Non-loopback binding requires `--allow-remote` and a 16+ character
  `TRACEIMPACT_API_TOKEN` bearer token; CORS is off unless explicit origins are
  configured and API docs are disabled by default in remote mode. See
  [security.md](security.md#api-access-controls).
- GitHub publishing needs `checks: write` and `pull-requests: write`; the
  reusable workflow declares those permissions. GitLab publishing needs a token
  with `api` scope (`TRACEIMPACT_GITLAB_TOKEN`). Use `--no-publish` (or
  `publish: false`) on forks/untrusted PRs where tokens are read-only.
- The GitLab token is never serialized into the JSON check context or reports.
- Provider error payloads and transport exceptions are redacted against the
  configured token, and the shared HTTP transport refuses cross-origin
  redirects so auth headers are not forwarded to another host.
- Publishing uses a 20 s timeout with no automatic retries/backoff. HTTP
  errors (including 401/403/404/429/5xx) and network failures are reported as
  warnings in the check output/JSON (`published: [{ok: false, ...}]`) and do
  not change the finding-driven exit code. Re-run `check` or inspect the
  message (for example 403 permissions, 404 repo/PR, 429 rate limit) and retry
  after fixing the token/permissions or waiting for the rate-limit window.
