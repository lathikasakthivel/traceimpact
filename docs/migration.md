# Migrating from PlanGuard to TraceImpact

TraceImpact is the new name for PlanGuard, starting with version `0.5.0`.
There is no hosted service or schema conversion step: existing projects keep
their configuration, baselines, runtime captures and verification history.
The canonical names are `traceimpact`, `traceimpact.yml`,
`.traceimpact/traceimpact.db` and `TRACEIMPACT_*` environment variables.

Legacy `planguard` names remain supported as compatibility aliases so existing
checkouts, CI jobs and scripts continue to work while you migrate. The aliases
are deprecated and are scheduled for removal no earlier than `1.0.0`.

## What remains compatible

| Surface | Canonical TraceImpact | Legacy PlanGuard (accepted) | Behaviour |
|---|---|---|---|
| Package import | `import traceimpact` | `import planguard` | Legacy imports resolve to the same canonical modules; a `DeprecationWarning` is emitted once. |
| Console script | `traceimpact ...` | `planguard ...`, `python -m planguard ...` | Same commands and exit codes; the legacy entry point prints a deprecation notice to stderr. |
| Configuration | `traceimpact.yml`, `traceimpact.yaml`, `.traceimpact.yml`, `.traceimpact.yaml` | `planguard.yml`, `planguard.yaml`, `.planguard.yml`, `.planguard.yaml` | Canonical config files always win; legacy names are discovered only when no canonical config exists. Passing a legacy path to `--config` also works. |
| Local state | `.traceimpact/traceimpact.db` | `.planguard/planguard.db` | If the default canonical database does not exist yet but the legacy database does, TraceImpact opens the legacy file in place without copying or deleting it. |
| Environment variables | `TRACEIMPACT_*` | `PLANGUARD_*` | Canonical names take precedence. Both spellings work for database URL, CI overrides, GitLab token, dataset size and the integration-test URL. |
| SQL tags | `/* traceimpact:qid=<id> */` | `/* planguard:qid=<id> */` | Legacy tags are read and mapped; rewriting a tag upgrades it to the canonical spelling. |
| PR/MR summary marker | `<!-- traceimpact:summary -->` | `<!-- planguard:summary -->` | Existing summary comments/notes with either marker are found and updated in place. |
| Reports and baseline files | `traceimpact-report.*`, `.traceimpact-baselines/` | `planguard-report.*`, `.planguard-baselines/` | New runs default to canonical names; existing files remain where they are unless you move them. |
| Ignored directories | `.traceimpact/` | `.planguard/` | Both are excluded from discovery/code scans; keep both in `.gitignore` during/after migration. |

Legacy environment aliases: `PLANGUARD_DATABASE_URL`,
`PLANGUARD_DATASET_SIZE`, `PLANGUARD_TEST_DATABASE_URL`,
`PLANGUARD_GITLAB_TOKEN`, `PLANGUARD_GITHUB_TOKEN`, `PLANGUARD_BASE_REF`,
`PLANGUARD_HEAD_REF`, `PLANGUARD_PR_NUMBER`, `PLANGUARD_REPOSITORY`,
`PLANGUARD_PROJECT_ID`, `PLANGUARD_ALL_QUERIES`, `PLANGUARD_BASELINE`,
`PLANGUARD_BASELINE_FILE`, `PLANGUARD_CONFIG`, `PLANGUARD_DB_URL`,
`PLANGUARD_EXTRA_ARGS`, `PLANGUARD_FAIL_ON`, `PLANGUARD_MODE`,
`PLANGUARD_PUBLISH`, `PLANGUARD_REPORT_DIR` and `PLANGUARD_INSTALL_SPEC`.
The CI reusable workflow and composite action now expose `TRACEIMPACT_*`
names. If you need to run the old package alongside the new one, do not
install both distributions together; use one release and import through the
compatibility shim.

## Run the migration command

`traceimpact migrate` performs a **non-destructive copy** of legacy PlanGuard
files into canonical TraceImpact locations:

```bash
# 1. Review what would happen (writes nothing)
traceimpact migrate --dry-run

# 2. Apply the copy (safe to re-run; never deletes or overwrites)
traceimpact migrate

# 3. Verify the canonical project and its stored history
traceimpact doctor
traceimpact baseline list
```

Options:

- `--dir PATH` selects the project directory (default `.`).
- `--dry-run` reports `would_copy` / `would_create` actions without writing.
- `--json` prints the machine-readable report.

What it does:

1. Copies a legacy config (`planguard.yml`/`.yaml` or `.planguard.yml`/`.yaml`)
   to the matching canonical filename (`traceimpact.yml`/`.yaml` etc.). Known
   legacy defaults in the copy are rewritten: `.planguard/planguard.db` to
   `.traceimpact/traceimpact.db`, `planguard-report.*` to
   `traceimpact-report.*`, `${PLANGUARD_...}` environment references to
   `${TRACEIMPACT_...}`, legacy repository links to the TraceImpact placeholder
   and the header comment. Your project-specific settings are preserved.
2. Copies files from `.planguard/` to `.traceimpact/`. `planguard.db` is
   copied as `traceimpact.db` (including SQLite `-wal`/`-shm` sidecars if
   present); other state files keep their relative names. Baselines, runtime
   captures, impact records and verification history are stored inside that
   SQLite file, and no schema changes are made.
3. Leaves every legacy file and directory untouched.

Guarantees:

- **Never overwrites** an existing TraceImpact config or state file. A conflict
  is reported as `kept`; the legacy source and the existing canonical target
  are both unchanged.
- **Never deletes** originals. Migration is idempotent: once copied, re-running
  reports `kept` actions and `changed: false` (or no actions if there is
  nothing legacy in the directory).
- **Fails clearly** if a destination cannot be written; fix permissions and
  re-run, since already-copied files are skipped safely.

## Manual migration and rollback

Manual migration is equivalent to copying the files yourself:

```bash
cp planguard.yml traceimpact.yml
mkdir -p .traceimpact
cp .planguard/planguard.db .traceimpact/traceimpact.db
```

Before migrating, capture a recovery point: commit or stash your work and copy
the legacy config and `.planguard/` directory to a backup location outside the
repository. The migration command itself does not modify the backup or
originals, so rollback is simply a matter of continuing to use the legacy
files:

- If you want to abandon the new canonical files, restore them from the backup
  (or delete only the `traceimpact.yml` and `.traceimpact/` files that
  `traceimpact migrate` created; never delete `.planguard/`).
- To temporarily keep using the legacy configuration without changing files,
  pass `--config planguard.yml` explicitly. Canonical config names take
  precedence over legacy names during auto-discovery, so remove/rename the
  copied `traceimpact.yml` if you want auto-discovery to return to the legacy
  file.
- `traceimpact migrate` never alters database schemas, so no schema rollback
  is required. If you used TraceImpact after migration, new writes go to
  `.traceimpact/traceimpact.db`; keep both files until you have verified your
  baselines and captures, then archive the legacy copy according to your own
  retention policy.

## After migration

- Commit the new canonical config (with secrets kept in environment variables
  or `.env`) and keep `.traceimpact/`, `.planguard/`, reports and captures out
  of version control.
- Update CI workflows and scripts from `PLANGUARD_*` variables and
  `planguard` commands to the `TRACEIMPACT_*` and `traceimpact` spellings.
- If you maintain templates that use `/* planguard:qid=... */` or
  `<!-- planguard:summary -->`, update them to the canonical `traceimpact`
  markers; old markers continue to be recognised.
