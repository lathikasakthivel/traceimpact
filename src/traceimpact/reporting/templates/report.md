# {{ report.title }}

{% if report.environment %}
**Environment:** `{{ report.environment }}`{% if report.git_branch %} · **Branch:** `{{ report.git_branch }}`{% endif %}{% if report.git_commit %} · **Commit:** `{{ report.git_commit[:10] }}`{% endif %}{% if report.schema_version %} · **Schema:** `{{ report.schema_version }}`{% endif %}


{% endif %}
**Generated:** {{ report.created_at.strftime("%Y-%m-%d %H:%M:%S UTC") }}

| Queries | Critical | Warnings | Info | Regressions | Improvements |
|---:|---:|---:|---:|---:|---:|
| {{ counts.get("queries", 0) }} | {{ counts.get("critical", 0) }} | {{ counts.get("warning", 0) }} | {{ counts.get("info", 0) }} | {{ counts.get("regressions", 0) }} | {{ counts.get("improvements", 0) }} |

{% if report.comparison %}
## Regression comparison — {{ report.comparison.verdict|upper }}

Baseline: `{{ report.comparison.baseline_label or "latest" }}`

{{ report.comparison.summary }}
{% if report.comparison.environment_comparable == false %}

**Environment differs from baseline** - timing may not be directly comparable:
{% for d in report.comparison.environment_differences %}
- {{ d }}
{% endfor %}
{% endif %}
{% if report.comparison.notes %}

**Comparison notes**
{% for n in report.comparison.notes %}
- {{ n }}
{% endfor %}
{% endif %}

| Query | Class | Severity | p95 before | p95 after | Δ latency | Buffers before | Buffers after | Score | Confidence |
|---|---|---|---:|---:|---:|---:|---:|---:|---|
{% for f in report.comparison.findings %}
| {{ f.query_name or f.query_id }} | {{ f.classification }} | {{ f.severity }} | {% if f.latency_before_ms is not none %}{{ "%.2f"|format(f.latency_before_ms) }} ms{% else %}—{% endif %} | {% if f.latency_after_ms is not none %}{{ "%.2f"|format(f.latency_after_ms) }} ms{% else %}—{% endif %} | {% if f.latency_change_pct is not none %}{{ "%+.1f"|format(f.latency_change_pct) }}%{% else %}—{% endif %} | {% if f.buffer_read_before is not none %}{{ f.buffer_read_before }}{% else %}—{% endif %} | {% if f.buffer_read_after is not none %}{{ f.buffer_read_after }}{% else %}—{% endif %} | {{ "%.0f"|format(f.score) }} | {{ f.confidence }} |
{% endfor %}
{% for f in report.comparison.findings if f.classification in ("regression", "improvement") %}
### {{ "🔴" if f.classification == "regression" else "🟢" }} {{ f.query_name or f.query_id }} — {{ f.classification }}

{% if f.diagnosis %}
**{{ f.diagnosis.summary }}**

Root cause: `{{ f.diagnosis.root_cause }}` (confidence: {{ f.diagnosis.confidence }})
{% if f.diagnosis.evidence %}
{% for e in f.diagnosis.evidence %}
- {{ e }}
{% endfor %}
{% endif %}
{% if f.diagnosis.affected_operators %}
| Operator | Relation | Before | After | Δ | Contribution |
|---|---|---:|---:|---:|---:|
{% for op in f.diagnosis.affected_operators %}
| {{ op.node_type }} | {{ op.relation or "—" }} | {{ op.before }} | {{ op.after }} | {% if op.change_pct is not none %}{{ "%+.1f"|format(op.change_pct) }}%{% else %}new{% endif %} | {% if op.contribution_pct is not none %}{{ "%.1f"|format(op.contribution_pct) }}%{% else %}—{% endif %} |
{% endfor %}
{% endif %}
{% if f.diagnosis.suggestions %}
**Suggestions**
{% for s in f.diagnosis.suggestions %}
- {{ s }}
{% endfor %}
{% endif %}
{% endif %}
{% if f.reasons %}
**Reasons**
{% for r in f.reasons %}
- {{ r }}
{% endfor %}
{% endif %}
{% if f.plan_diff and f.plan_diff.changed %}
**Plan changes**
{% for c in f.plan_diff.scan_strategy_changes %}
- {{ c.detail }}
{% endfor %}
{% for c in f.plan_diff.join_strategy_changes %}
- {{ c.detail }}
{% endfor %}
{% for c in f.plan_diff.nodes_added %}
- + {{ c.detail }}
{% endfor %}
{% for c in f.plan_diff.nodes_removed %}
- − {{ c.detail }}
{% endfor %}
{% for c in f.plan_diff.operator_changes %}
- {{ c.detail }}
{% endfor %}
{% endif %}
{% endfor %}
{% endif %}

{% if report.run and report.run.queries %}
## Query performance

| Query | p50 | p95 | p99 | Exec time | Buffers (read / hit) | Samples | Throughput |
|---|---:|---:|---:|---:|---:|---:|---:|
{% for q in report.run.queries %}
| {{ q.query_name or q.query_id }} | {% if q.stats.count %}{{ "%.2f"|format(q.stats.p50_ms) }} ms{% else %}—{% endif %} | {% if q.stats.count %}{{ "%.2f"|format(q.stats.p95_ms) }} ms{% else %}—{% endif %} | {% if q.stats.count %}{{ "%.2f"|format(q.stats.p99_ms) }} ms{% else %}—{% endif %} | {% if q.execution_time_ms is not none %}{{ "%.2f"|format(q.execution_time_ms) }} ms{% else %}—{% endif %} | {% if q.buffers %}{{ q.buffers.total_reads }} / {{ q.buffers.total_hits }}{% else %}—{% endif %} | {{ q.stats.count }} | {% if q.throughput_qps is not none %}{{ "%.1f"|format(q.throughput_qps) }} qps{% else %}—{% endif %} |
{% endfor %}
{% if report.run.queries|selectattr("error")|list %}
### Errors

{% for q in report.run.queries if q.error %}
- **{{ q.query_name or q.query_id }}**: {{ q.error }}
{% endfor %}
{% endif %}
{% endif %}

{% if report.diagnostics %}
## Diagnostics

| Severity | Code | Finding | Object | Recommendation |
|---|---|---|---|---|
{% for d in report.diagnostics %}
| {{ d.severity }} | `{{ d.code }}` | **{{ d.title }}** — {{ d.message }} | {{ d.relation or "—" }} | {{ d.recommendation or "—" }} |
{% endfor %}
{% endif %}

{% if report.index_report and report.index_report.recommendations %}
## Index recommendations

| Benefit | Confidence | DDL | Reason | Read benefit | Write overhead |
|---|---:|---|---|---:|---:|
{% for rec in report.index_report.recommendations %}
| {{ rec.benefit }} | {{ "%.2f"|format(rec.confidence) }} | `{{ rec.sql }}` | {{ rec.reason }} | {% if rec.estimated_read_improvement_pct is not none %}{{ "%+.1f"|format(rec.estimated_read_improvement_pct) }}%{% else %}—{% endif %} | {% if rec.write_overhead_pct is not none %}{{ "%+.1f"|format(rec.write_overhead_pct) }}%{% else %}—{% endif %} |
{% endfor %}
{% if report.index_report.redundant_indexes %}
### Redundant indexes

| Index | Table | Covered by | Reason |
|---|---|---|---|
{% for r in report.index_report.redundant_indexes %}
| `{{ r.redundant }}` | {{ r.table }} | `{{ r.covered_by }}` | {{ r.reason }} |
{% endfor %}
{% endif %}
{% if report.index_report.notes %}
{% for n in report.index_report.notes %}
> {{ n }}
{% endfor %}
{% endif %}
{% endif %}

---
*Generated by TraceImpact — open-source PostgreSQL performance engineering.*
