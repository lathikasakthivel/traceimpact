"""Optional local REST API (FastAPI).

Install with ``pip install 'traceimpact[api]'`` and start with
``traceimpact serve``. Endpoints expose stored baselines, runs, comparisons and
reports, plus analysis/compare operations. The API is local-first: ``serve``
binds to loopback by default and requires explicit remote opt-in plus a bearer
token before it can listen on a non-loopback address.
"""

from __future__ import annotations

import hmac
import os
from typing import Any, Optional, Sequence

from pydantic import BaseModel, Field

from traceimpact.config import Config, load_config
from traceimpact.errors import ConfigurationError, TraceImpactError


class AnalyzeRequest(BaseModel):
    queries: Optional[list[str]] = Field(default=None, description="Inline SQL statements to analyse. Uses configured queries when omitted.")
    iterations: Optional[int] = None
    warmup: Optional[int] = None
    include_index: bool = False
    use_isolation: Optional[bool] = None


class CompareRequest(BaseModel):
    baseline: Optional[str] = Field(default=None, description="Baseline label, id or 'latest'.")
    iterations: Optional[int] = None
    use_isolation: Optional[bool] = None


class ExplainRequest(BaseModel):
    sql: str
    params: dict[str, Any] = Field(default_factory=dict)


class ImpactRequest(BaseModel):
    base_ref: Optional[str] = Field(default=None, description="Base git ref used to compute the schema/change delta.")
    changed_files: Optional[list[str]] = Field(default=None, description="Explicit changed files (overrides git detection).")
    migration_files: Optional[list[str]] = Field(default=None, description="Explicit changed migration files.")
    include_code: bool = True
    persist: bool = True


def create_app(
    config_path: Optional[str] = None,
    *,
    api_token: Optional[str] = None,
    require_auth: bool = False,
    enable_docs: bool = True,
    cors_origins: Optional[Sequence[str]] = None,
    allowed_hosts: Optional[Sequence[str]] = None,
):
    """Create the FastAPI application.

    ``api_token`` enables bearer-token authentication for every route (except
    CORS preflight). When omitted, ``TRACEIMPACT_API_TOKEN`` is read from the
    environment. ``require_auth=True`` refuses to build an unauthenticated app.
    CORS is disabled unless explicit, non-wildcard origins are supplied.
    """
    try:
        from fastapi import FastAPI, HTTPException, Query
        from fastapi.middleware.cors import CORSMiddleware
        from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
        from starlette.middleware.trustedhost import TrustedHostMiddleware
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise TraceImpactError(
            "FastAPI is not installed.",
            hint="Install the API extra: pip install 'traceimpact[api]'",
        ) from exc

    token = api_token if api_token is not None else os.environ.get("TRACEIMPACT_API_TOKEN")
    token = token.strip() if isinstance(token, str) and token.strip() else None
    if require_auth and not token:
        raise ConfigurationError(
            "API authentication is required but TRACEIMPACT_API_TOKEN is not set.",
            hint="Set TRACEIMPACT_API_TOKEN before exposing the API outside loopback.",
        )

    origins = [origin.strip() for origin in (cors_origins or []) if origin.strip()]
    if any(origin == "*" for origin in origins):
        raise ConfigurationError(
            "Wildcard CORS origins are not allowed.",
            hint="Pass explicit origins (for example --allow-origin https://app.example).",
        )
    hosts = list(allowed_hosts) if allowed_hosts is not None else [
        "localhost",
        "127.0.0.1",
        "[::1]",
        "testserver",
    ]
    if any(host == "*" for host in hosts):
        hosts = ["*"]

    from traceimpact.adapters import create_adapter
    from traceimpact.analysis.diagnostics import analyze_plan
    from traceimpact.analysis.regression import compare_run
    from traceimpact.benchmark.orchestrator import run_benchmark
    from traceimpact.cli.helpers import (
        build_report,
        diagnostics_for_run,
        index_report_for_run,
        make_executor_options,
        resolve_queries,
    )
    from traceimpact.reporting.renderers import render_html, render_markdown
    from traceimpact.sql.parser import to_psycopg_sql
    from traceimpact.sql.query_files import parse_query_text
    from traceimpact.storage.sqlite_store import SQLiteStore
    from traceimpact.version import __version__

    app = FastAPI(
        title="TraceImpact API",
        version=__version__,
        description="Local-first PostgreSQL performance intelligence API.",
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )

    if hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
        )

    if token:
        expected = token.encode("utf-8")

        @app.middleware("http")
        async def require_bearer_token(request, call_next):  # noqa: ANN001
            # CORS preflight requests cannot carry Authorization; let the CORS
            # middleware answer them, while every real request is authenticated.
            if request.method == "OPTIONS":
                return await call_next(request)
            header = request.headers.get("authorization", "")
            scheme, _, supplied = header.partition(" ")
            supplied = supplied.strip()
            if (
                scheme.lower() != "bearer"
                or not supplied
                or not hmac.compare_digest(supplied.encode("utf-8"), expected)
            ):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Unauthorized"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return await call_next(request)

    def get_config() -> Config:
        return load_config(config_path)

    def get_store(config: Config) -> SQLiteStore:
        return SQLiteStore(config.metadata_path())

    def _error(exc: TraceImpactError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={"error": exc.message, "hint": exc.hint, "type": type(exc).__name__},
        )

    @app.exception_handler(TraceImpactError)
    async def _handle_domain_error(_request, exc: TraceImpactError):  # noqa: ANN001
        return _error(exc)

    @app.get("/health")
    def health() -> dict[str, Any]:
        config = get_config()
        return {"status": "ok", "project": config.project, "version": __version__}

    # ---- baselines -------------------------------------------------------
    @app.get("/api/v1/baselines")
    def list_baselines(
        label: Optional[str] = None,
        fingerprint: Optional[str] = None,
        environment: Optional[str] = None,
        limit: int = Query(default=100, ge=1, le=1000),
    ):
        config = get_config()
        with get_store(config) as store:
            items = store.list_baselines(
                label=label, query_fingerprint=fingerprint, environment=environment, limit=limit
            )
        return {"baselines": [item.model_dump(mode="json") for item in items]}

    @app.get("/api/v1/baselines/{baseline_id}")
    def get_baseline(baseline_id: str):
        config = get_config()
        with get_store(config) as store:
            baseline = store.get_baseline(baseline_id)
        if baseline is None:
            raise HTTPException(status_code=404, detail=f"Baseline '{baseline_id}' not found")
        return baseline.model_dump(mode="json")

    @app.delete("/api/v1/baselines/{baseline_id}")
    def delete_baseline(baseline_id: str):
        config = get_config()
        with get_store(config) as store:
            deleted = store.delete_baseline(baseline_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Baseline '{baseline_id}' not found")
        return {"deleted": True, "id": baseline_id}

    # ---- runs / comparisons / reports ------------------------------------
    @app.get("/api/v1/runs")
    def list_runs(limit: int = Query(default=20, ge=1, le=200)):
        config = get_config()
        with get_store(config) as store:
            return {"runs": store.list_runs(limit=limit)}

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id: str):
        config = get_config()
        with get_store(config) as store:
            run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        return run.model_dump(mode="json")

    @app.get("/api/v1/comparisons")
    def list_comparisons(limit: int = Query(default=20, ge=1, le=200)):
        config = get_config()
        with get_store(config) as store:
            return {"comparisons": store.list_comparisons(limit=limit)}

    @app.get("/api/v1/comparisons/{comparison_id}")
    def get_comparison(comparison_id: str):
        config = get_config()
        with get_store(config) as store:
            comparison = store.get_comparison(comparison_id)
        if comparison is None:
            raise HTTPException(status_code=404, detail=f"Comparison '{comparison_id}' not found")
        return comparison.model_dump(mode="json")

    @app.get("/api/v1/reports")
    def list_reports(limit: int = Query(default=20, ge=1, le=200)):
        config = get_config()
        with get_store(config) as store:
            return {"reports": store.list_reports(limit=limit)}

    # ---- change impact / verification history ----------------------------
    @app.get("/api/v1/impacts")
    def list_impacts(
        limit: int = Query(default=50, ge=1, le=500),
        schema_version: Optional[str] = None,
        project: Optional[str] = None,
    ):
        config = get_config()
        with get_store(config) as store:
            return {
                "impacts": store.list_impacts(project=project, schema_version=schema_version, limit=limit),
                "stats": store.impact_stats(),
            }

    @app.get("/api/v1/impacts/latest")
    def latest_impact():
        config = get_config()
        with get_store(config) as store:
            record = store.latest_impact()
        if record is None:
            raise HTTPException(status_code=404, detail="No stored impact analyses.")
        return record.model_dump(mode="json")

    @app.get("/api/v1/impacts/{impact_id}")
    def get_impact(impact_id: str):
        config = get_config()
        with get_store(config) as store:
            record = store.get_impact(impact_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"Impact record '{impact_id}' not found")
        return record.model_dump(mode="json")

    @app.delete("/api/v1/impacts/{impact_id}")
    def delete_impact(impact_id: str):
        config = get_config()
        with get_store(config) as store:
            deleted = store.delete_impact(impact_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Impact record '{impact_id}' not found")
        return {"deleted": True, "id": impact_id}

    @app.get("/api/v1/impacts/{impact_id}/candidates")
    def list_impact_candidates(impact_id: str):
        config = get_config()
        with get_store(config) as store:
            if store.get_impact(impact_id) is None:
                raise HTTPException(status_code=404, detail=f"Impact record '{impact_id}' not found")
            candidates = store.list_fix_candidates(impact_id)
        return {"candidates": [c.model_dump(mode="json") for c in candidates]}

    @app.get("/api/v1/verifications")
    def list_verifications(
        limit: int = Query(default=50, ge=1, le=500),
        impact_id: Optional[str] = None,
        candidate_id: Optional[str] = None,
    ):
        config = get_config()
        with get_store(config) as store:
            rows = store.list_verifications(
                impact_id=impact_id, fix_candidate_id=candidate_id, limit=limit
            )
        return {"verifications": rows}

    @app.get("/api/v1/verifications/{verification_id}")
    def get_verification(verification_id: str):
        config = get_config()
        with get_store(config) as store:
            result = store.get_verification(verification_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"Verification '{verification_id}' not found")
        return result.model_dump(mode="json")

    @app.post("/api/v1/impact/analyze")
    def impact_analyze(request: ImpactRequest):
        from traceimpact.impact import analyze_impact

        config = get_config()
        queries = resolve_queries(config, None)
        with get_store(config) as store:
            record = analyze_impact(
                config,
                queries,
                changed_files=request.changed_files,
                changed_migration_files=request.migration_files,
                base_ref=request.base_ref,
                include_code=request.include_code,
                store=store,
                persist=request.persist,
            )
        return JSONResponse(content=record.model_dump(mode="json"))

    # ---- operations ------------------------------------------------------
    @app.post("/api/v1/analyze")
    def analyze(request: AnalyzeRequest):
        config = get_config()
        if request.queries:
            queries = []
            for i, sql in enumerate(request.queries):
                parsed = parse_query_text(sql, source_file="<api>")
                for q in parsed:
                    if len(request.queries) > 1:
                        q.name = f"api_query_{i + 1}"
                        q.id = q.name
                    queries.append(q)
        else:
            queries = resolve_queries(config, None)
        options = make_executor_options(
            config, iterations=request.iterations, warmup=request.warmup, capture_plan=True
        )
        runs = run_benchmark(
            config,
            queries,
            use_isolation=request.use_isolation,
            options=options,
            kind="analyze",
            apply_seed_data=True,
        )
        run = runs[0]
        diagnostics = diagnostics_for_run(run, config)
        index_report = None
        if request.include_index:
            index_report = index_report_for_run(run, queries, config, adapter=None, use_hypopg=False)
        report = build_report(
            config=config,
            title=f"TraceImpact Analysis — {config.project}",
            kind="analysis",
            run=run,
            diagnostics=diagnostics,
            index_report=index_report,
        )
        with get_store(config) as store:
            store.save_run(run)
        return JSONResponse(content=report.model_dump(mode="json"))

    @app.post("/api/v1/compare")
    def compare(request: CompareRequest):
        config = get_config()
        queries = resolve_queries(config, None)
        options = make_executor_options(config, iterations=request.iterations, capture_plan=True)
        with get_store(config) as store:
            baselines, resolved_label = store.resolve_baselines(request.baseline)
            if not baselines:
                raise HTTPException(status_code=404, detail="No baselines available. Run 'traceimpact benchmark --label main' first.")
            runs = run_benchmark(
                config,
                queries,
                use_isolation=request.use_isolation,
                options=options,
                kind="compare",
            )
            run = runs[0]
            store.save_run(run)
            comparison = compare_run(
                baselines,
                run,
                thresholds=config.thresholds,
                regression_config=config.regression,
                baseline_label=resolved_label,
            )
            store.save_comparison(comparison)
        return JSONResponse(content=comparison.model_dump(mode="json"))

    @app.post("/api/v1/explain")
    def explain(request: ExplainRequest):
        """Ad-hoc read-only plan capture and diagnostics for one SQL statement."""
        config = get_config()
        dsn = config.database_url()
        if not dsn:
            raise HTTPException(status_code=400, detail="No database URL configured.")
        adapter = create_adapter(
            dsn,
            adapter=config.database.adapter,
            connect_timeout=config.database.connect_timeout,
            statement_timeout_ms=config.database.statement_timeout_ms,
        )
        adapter.connect()
        try:
            plan = adapter.explain(to_psycopg_sql(request.sql), request.params or None, analyze=True, buffers=True, rollback=True)
            stats = {}
            for node in plan.scan_nodes():
                if node.relation_name and node.relation_name not in stats:
                    try:
                        stats[node.relation_name] = adapter.relation_stats(node.relation_name)
                    except Exception:
                        continue
        finally:
            adapter.close()
        findings = analyze_plan(plan, sql=request.sql, relation_stats=stats, thresholds=config.thresholds)
        return {
            "plan": plan.model_dump(mode="json"),
            "plan_fingerprint": plan.plan_fingerprint(),
            "diagnostics": [f.model_dump(mode="json") for f in findings],
        }

    # ---- report rendering ------------------------------------------------
    @app.get("/api/v1/report/latest")
    def latest_report(format: str = Query(default="html", pattern="^(html|markdown|json)$")):
        config = get_config()
        with get_store(config) as store:
            runs = store.list_runs(limit=1)
            if not runs:
                raise HTTPException(status_code=404, detail="No stored runs.")
            run = store.get_run(runs[0]["id"])
            comparison = None
            comps = store.list_comparisons(limit=1)
            if comps:
                comparison = store.get_comparison(comps[0]["id"])
        report = build_report(
            config=config,
            title=f"TraceImpact Report — {config.project}",
            kind="report",
            run=run,
            comparison=comparison,
            diagnostics=diagnostics_for_run(run, config) if run else [],
        )
        if format == "json":
            return JSONResponse(content=report.model_dump(mode="json"))
        if format == "markdown":
            return PlainTextResponse(render_markdown(report))
        return HTMLResponse(render_html(report))

    return app


def __getattr__(name: str):
    """Lazily expose ``app`` for ASGI servers (``uvicorn traceimpact.api.app:app``)."""
    if name == "app":
        return create_app()
    raise AttributeError(name)
