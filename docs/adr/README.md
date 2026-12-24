# Architecture decision records

Short records of decisions that shape PlanGuard's architecture. They capture
the context and trade-offs at the time of the decision; later records may
supersede earlier ones.

| ADR | Decision |
|---|---|
| [0001](0001-local-first-sqlite-and-isolation.md) | Local-first defaults, SQLite metadata store and explicit isolation modes |
| [0002](0002-external-target-safety.md) | Never mutate a non-isolated target without explicit opt-in |
| [0003](0003-conservative-orm-extraction.md) | Reconstruct representative ORM SQL conservatively and refuse ambiguity |
| [0004](0004-reproducible-benchmarks.md) | Benchmark profiles, environment metadata and explicit uncertainty |
| [0005](0005-schema-modeling-and-uncertainty.md) | Versioned schema catalog with confirmed vs. inferred dependencies and notes |
| [0006](0006-runtime-capture-and-analysis.md) | Opt-in request-scoped runtime capture, privacy-preserving tokens and evidence-graded N+1 comparison |

When adding a decision that affects module boundaries, safety rules, public
interfaces or stored data, add a new numbered record using the same structure:
Status, Context, Decision, Consequences.
