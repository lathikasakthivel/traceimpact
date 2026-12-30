# TraceImpact migration report (PlanGuard → TraceImpact 0.5.0)

**Migration date:** 2026-12-29 (post-rename local validation completed 2026-12-30)  
**Baseline commit (unchanged, preserved):** `0b4cdd14bab047e2b9697f3845c89b92cc212660`
(`0b4cdd1`) on branch `main`, with local branch
`pre-traceimpact-migration` pointing at the same commit.  
**Original Stage 5 ancestry:** `15440b757d14cf158c29de5553fcc2582f9935f9`
(preserved; no commit amended, squashed or rewritten).  
**Migration workflow:** in-place source rename on existing history; no fresh
repository, no force-push and no remote/tag created.  
**Post-approval note (2026-12-30):** the owner later confirmed the public
destination `https://github.com/lathikasakthivel/traceimpact`; current-facing
`OWNER` / `<owner>` placeholders were replaced on top of the preserved history.
References to placeholders in this report and the pre-rename acceptance report
are retained as historical pre-approval records (see
[0.5.0 external validation report](../release/0.5.0-external-validation-report.md)).

Companion documents:
[0.5.0 external validation report](../release/0.5.0-external-validation-report.md),
[0.5.0 release notes](../release/0.5.0-release-notes.md),
[0.5.0 public release checklist](../release/0.5.0-public-release-checklist.md),
[migration guide](../migration.md) and the historical
[PlanGuard acceptance report](../release/0.5.0-acceptance-report.md).

## 1. Brand and distribution identity

| Surface | Canonical TraceImpact value |
|---|---|
| Product name | **TraceImpact** |
| Category | **Application & Database Performance Intelligence** |
| Tagline | **Trace every query. Understand every impact.** |
| Workflow | **Change → Impact → Evidence → Verification** |
| Version | `0.5.0` (unchanged; Alpha) |
| Python package / distribution | `traceimpact` |
| Import name | `traceimpact` (`import traceimpact`) |
| CLI command | `traceimpact` (plus `python -m traceimpact`) |
| Preferred install | `pip install traceimpact` (pending PyPI publication approval) |
| Configuration | `traceimpact.yml` / `traceimpact.yaml` / `.traceimpact.yml` / `.traceimpact.yaml` |
| Local metadata store | `.traceimpact/traceimpact.db` |
| Environment prefix | `TRACEIMPACT_` |
| Reports / baselines | `traceimpact-report.*`, `.traceimpact-baselines/` |
| SQL tag / summary marker | `/* traceimpact:qid=<id> */`, `<!-- traceimpact:summary -->` |
| Preferred repository identity | `traceimpact` (owner/org not yet confirmed) |

## 2. External availability and conflict observations

These are **search observations made on 2026-12-29**, not legal advice, trademark
clearance or a reservation of any name. They must be re-checked at the moment
of repository creation and PyPI publication.

| Target | Observation | Interpretation / uncertainty |
|---|---|---|
| PyPI `traceimpact` | Project metadata/endpoint returned **HTTP 404** (no project) during earlier probe. | No existing PyPI project was observed, **not** proof that the name is reserved for this project or cannot be claimed by someone else. Re-check immediately before trusted-publisher setup. |
| PyPI `traceimpact-cli` | Returned **HTTP 404**. | No observed project; irrelevant as a fallback unless needed. |
| PyPI `planguard` | Existing project, unrelated to this codebase. | Legacy name is occupied by another project; do not publish under `planguard`. |
| GitHub namespace `traceimpact` (user/account) | GitHub API lookup returned **HTTP 404**. | No such user/account observed at probe time; availability is not guaranteed. |
| GitHub repository `traceimpact/traceimpact` | GitHub API lookup returned **HTTP 404** at probe time. | Not an approved target and must not be assumed owned. The migration moved URLs to explicit `OWNER` placeholders. |
| Other public GitHub repositories | `amanvaibhav162/TraceImpact` and `47zcytw755-arch/TraceImpact-core` exist; GitHub name search returned 5 related name hits. | Similar repository names exist publicly. Not an assertion of trademark infringement or product equivalence; distinguish this project clearly via owner/org and description. |
| Domains | `traceimpact.com` and `traceimpact.ai` resolve; `traceimpact.io`, `traceimpact.dev` and `traceimpact.app` had no A record at probe time. | Resolution does not establish ownership or availability for purchase. No domain was registered or configured. |
| Web/product search | No exact match for this product was observed; adjacent database-observability products exist. | Category is competitive; no uniqueness/clearance claim is made. |
| Trademark databases | Search was inconclusive/not a formal clearance search. | **Unverified**; obtain professional clearance before commercial branding claims. |

**Repository URL policy at migration time:** because the owner/org was
unconfirmed during the migration, public-facing URLs (`pyproject.toml`
`[project.urls]`, issue-template links, the generated config template header,
README/docs examples and release metadata) initially used explicit
`https://github.com/OWNER/traceimpact` or `<owner>/traceimpact` placeholders.
Following owner approval of `https://github.com/lathikasakthivel/traceimpact`,
current-facing placeholders were replaced (see the post-approval note above).
Nothing was pushed or published during the migration itself.

## 3. Source, packaging and documentation migration

- Moved `src/planguard` to `src/traceimpact` with `git mv` (history follows the
  renames) and updated package imports across source, tests, demo and CI.
- Renamed console entry points, package data and templates; `pyproject.toml`
  finds both packages under `src` and ships `traceimpact/reporting/templates/*`.
- Kept the canonical implementation in `src/traceimpact` only. The legacy
  package in `src/planguard/` is a minimal meta-path alias loader plus
  `__main__.py`; it delegates to the canonical modules and emits a
  `DeprecationWarning` once. `planguard` console script calls
  `traceimpact.cli.main:legacy_main`, which writes a deprecation warning to
  stderr and runs the canonical CLI with `prog_name="planguard"`.
- Renamed demo configs (`demo/traceimpact*.yml`,
  `demo/ecommerce/traceimpact*.yml`), demo regression config, GitHub reusable
  workflow (`.github/workflows/traceimpact-gate.yml`) and documentation paths.
- Updated tests to import `traceimpact` and added `test_legacy_compat.py`,
  `test_migration.py` and `test_api_security.py`.
- Updated public docs (`README.md`, `CHANGELOG.md`, `ROADMAP.md`, `SECURITY.md`,
  `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `docs/architecture.md`,
  `docs/ci-cd.md`, `docs/cli.md`, `docs/configuration.md`, `docs/demo.md`,
  `docs/development.md`, `docs/orm-support.md`, `docs/project-status.md`,
  `docs/security.md`, release notes/checklist) and added `docs/migration.md`.
- Historical records (`docs/research/*`, `docs/adr/*`,
  `docs/stage-5-implementation-report.md`, and
  `docs/release/0.5.0-acceptance-report.md`) retain accurate historical
  PlanGuard/`planguard` references. The acceptance report carries a banner
  explaining that its counts/commands are pre-rename evidence.

## 4. Legacy compatibility contract

| Surface | Behavior while compatibility remains (removal planned no earlier than 1.0.0) |
|---|---|
| `import planguard` and submodules | Resolve to the same module objects as `traceimpact.*` via alias loader; no duplicated code; deprecation warning once. |
| `planguard` / `python -m planguard` | Runs canonical CLI with legacy program name; warning on stderr; same commands, output schema and exit codes. |
| Config discovery | Canonical `traceimpact*` files win; legacy `planguard.yml`/`.yaml`, `.planguard.yml`/`.yaml` discovered only when no canonical config exists. Explicit `--config` paths always work. |
| Default metadata path | `.traceimpact/traceimpact.db` when present or when custom path configured; if absent and `.planguard/planguard.db` exists, open legacy DB in place (no copy/delete) and allow migration copy later. |
| Environment variables | `TRACEIMPACT_*` wins over matching `PLANGUARD_*`; aliases cover database URL, dataset size, test URL, CI overrides/tokens, workflow/action inputs, seed environment and GitHub/GitLab context. |
| SQL qid tags | Both `/* traceimpact:qid=... */` and `/* planguard:qid=... */` are read; rewrite emits canonical form. |
| PR/MR summary marker | Both `<!-- traceimpact:summary -->` and `<!-- planguard:summary -->` are found and updated in place; new comments use canonical marker. |
| Discovery/exclusion | `.traceimpact/` and legacy `.planguard/` are both excluded from scans/attribution. |
| Reports/baselines | New runs use canonical defaults; existing `planguard-report.*`/`.planguard-baselines` files are not deleted or auto-moved. |

The migration command's non-destructive copies are documented in
[docs/migration.md](../migration.md). It copies legacy config/state into
canonical locations, rewrites known legacy defaults
(`.planguard/planguard.db`, `planguard-report.*`, `${PLANGUARD_...}` references,
legacy URL/header), maps `planguard.db` to `traceimpact.db` (including SQLite
`-wal`/`-shm` sidecars), never deletes originals, never overwrites existing
canonical files (reports `kept`), never changes the SQLite schema and is
idempotent. `--dry-run` reports planned actions without writing; `--json`
provides machine-readable results. Rollback is documented: originals remain,
created canonical files can be removed to return to legacy files, or
`--config planguard.yml` can be used explicitly. Unit tests cover dry-run,
copy/apply preservation, config rewriting, DB copy, idempotency, conflict
retention, CLI JSON/human output and missing-directory errors.

## 5. Security and release hardening

- **Serve API (`traceimpact serve`):** default loopback bind `127.0.0.1:8765`;
  non-loopback requires `--allow-remote` plus a `TRACEIMPACT_API_TOKEN` of at
  least 16 characters; optional token protects localhost too; bearer auth
  checks every route with constant-time comparison and returns `401` with
  `WWW-Authenticate: Bearer`; trusted-host allowlist defaults to loopback;
  CORS off unless explicit non-wildcard origins; wildcard origins rejected;
  docs/OpenAPI enabled on loopback by default and disabled in remote mode
  (`--docs`/`--no-docs`); token is never printed. Documented in
  `docs/cli.md`, `docs/security.md#api-access-controls`, `SECURITY.md`,
  `docs/architecture.md` and tested in `tests/unit/test_api_security.py`.
- **GitHub Actions hardening:** all third-party actions in CI, reusable gate,
  composite action and release workflow pinned to immutable commit SHAs
  (`actions/checkout` v4, `actions/setup-python` v5,
  `actions/upload-artifact` v4, `actions/download-artifact` v4,
  `pypa/gh-action-pypi-publish` release/v1); checkout uses
  `persist-credentials: false`; top-level permissions are read-only;
  publish job has `contents: read` + `id-token: write`; GitHub release uses
  `contents: write` behind the `github-release` environment; release publish is
  tag-only.
- **Release safeguards:** `release.yml` verifies tag equals `__version__`,
  checks wheel metadata/entry points/legacy shim, smoke-tests clean install and
  legacy import/CLI/migrate in the install matrix, and publishes only after
  build/install checks pass.
- **Existing controls preserved/verified:** DSN/token redaction, secret-free
  config template via env expansion, runtime capture privacy (normalized SQL
  only, no parameters/messages), cross-origin redirect refusal, absolute noise
  floor, JSON stdout/stderr separation, and package-content hygiene (no
  tests/demo/docs/`__pycache__` in distributions).
- **Residual risks (not eliminated):** Python dependencies use lower bounds
  without a lockfile; remote API still relies on operator TLS/reverse-proxy and
  token management; Docker/HypoPG/live provider/hosted CI/PyPI publication
  remain externally unverified; PyPI name ownership and repository namespace
  are unconfirmed; supply-chain SHA pins need periodic review; local metadata
  and captures remain sensitive internal artifacts.

## 6. Validation status and remaining blockers

Post-rename validation evidence (unit/Python matrix, PostgreSQL 13–16
integration, build/install, security checks, dependency audit and blocked
external items) is recorded in
[0.5.0-external-validation-report.md](../release/0.5.0-external-validation-report.md).
Inherited pre-rename PlanGuard acceptance evidence remains historical and is
not presented as post-rename evidence.

**Blocked / requires owner input before public publication:**

1. Confirm exact GitHub owner/org and repository name (`OWNER/traceimpact`);
   replace placeholder URLs in the files listed in the release checklist.
   **Resolved 2026-12-30:** owner/repository confirmed as
   `lathikasakthivel/traceimpact`; current-facing placeholders replaced.
2. Confirm GitHub authentication/permissions and approve repository creation,
   push and any branch/tag operations (no remote exists now).
3. Confirm PyPI ownership/pending trusted publisher for `traceimpact`
   (PyPI 404 is not ownership) and approve TestPyPI/first production publish
   separately.
4. Approve GitHub release creation and, if desired, commercial name/trademark
   clearance.
5. Provide external environments unavailable locally: Docker-capable host,
   HypoPG-enabled disposable PostgreSQL, live GitHub/GitLab test repositories
   and credentials, and a hosted GitHub Actions runner for workflow validation.
6. Instrument/exercise the reusable workflow and composite action on GitHub
   Actions (locally only static/unit validation was possible).
