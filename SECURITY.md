# Security policy

PlanGuard is a local-first developer tool. Please report suspected
vulnerabilities privately rather than opening a public issue containing
credentials, raw captures, SQL, plans or production data.

## Reporting a vulnerability

- Use the repository's private vulnerability reporting / GitHub Security
  Advisories ("Report a vulnerability" on the Security tab) once the public
  repository is available.
- If private reporting is not enabled yet, open a minimal public issue asking
  the maintainers for a private channel **without** including exploit details,
  credentials, DSNs, tokens or customer data.
- Include the affected version/commit, the component (SQL parser/executor,
  runtime capture, CI publishing, API, packaging/workflows), reproduction
  steps that use synthetic data, and the impact you believe is possible.

## Scope and safety notes

- Never test against systems or databases you do not own or lack explicit
  permission to test. Do not include real credentials, runtime capture files
  or production query text in reports.
- The optional local API (`planguard serve`) has no built-in authentication
  and binds to `127.0.0.1` by default; exposing it on a network interface
  without access controls is an operator misconfiguration.
- CI publishing is opt-in and requires an explicit token; use `--no-publish`
  for untrusted forks. See [docs/security.md](docs/security.md) for the data
  handling model, runtime capture privacy design and known limitations.
- Project dependencies are audited during release acceptance; see
  [docs/release/0.5.0-acceptance-report.md](docs/release/0.5.0-acceptance-report.md)
  for the latest local audit record and unverified external surfaces.

## Supported versions

Security fixes are provided for the current `0.5.x` line once released; older
`0.x` versions are not maintained. See `CHANGELOG.md` for release history.
