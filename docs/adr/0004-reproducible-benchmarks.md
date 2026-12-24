# 0004 — Reproducible benchmark profiles, environment metadata and explicit uncertainty

Status: Accepted (Stage 4)

## Context

Benchmark timings vary by hardware, PostgreSQL version/configuration, cache
state, sample count, concurrency and noise. A single small latency difference
must not be reported as a certain regression, and results captured in different
environments must not be treated as directly comparable.

## Decision

- Named sampling profiles bundle a policy: `quick` (5 measured / 1 warm-up),
  `standard` (20 / 3) and `thorough` (50 / 10). Precedence is CLI flags >
  explicitly selected profile > config iteration/warmup values.
- Cache policy (`warm` default, `cold`) is recorded on every run; `cold` uses
  `DISCARD ALL` before warm-up and is documented as session-cold only, not an OS
  or shared-buffer flush.
- Every run stores environment metadata (PlanGuard version, Python, PostgreSQL
  version, platform, profile, cache mode, iterations, warm-up, concurrency,
  dataset size) in `run.metadata["environment"]`.
- Statistics report medians/percentiles, coefficient of variation and noise,
  bootstrap confidence intervals and sample sufficiency. Findings with too few
  samples or high variability are marked inconclusive/low-confidence rather than
  certain.
- Regression findings separate plan/index-structure changes from timing
  changes; statistical support (p-value, effect size) is reported separately
  from severity.
- Comparisons validate environment comparability (POSIX platform/arch class,
  CPU/memory, PostgreSQL version and key settings) and surface mismatches
  instead of silently comparing incompatible runs.

## Consequences

- Small samples produce warnings/uncertainty instead of false certainty.
- Exact numbers are still hardware/configuration-dependent; shared buffers and
  OS cache cannot be flushed by a normal session.
- Cross-environment comparisons remain possible but are explicitly annotated as
  less comparable.
