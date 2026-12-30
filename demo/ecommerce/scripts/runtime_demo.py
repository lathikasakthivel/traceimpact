#!/usr/bin/env python
"""Runtime demo: capture the ORM N+1 loop, apply the batched fix, compare.

Prerequisites (see README, "Runtime intelligence demo"):

    python scripts/setup_demo_db.py --recreate --orders 1000
    $env:DEMO_DATABASE_URL = "postgresql://postgres@localhost:5432/traceimpact_ecommerce_demo"

Then from ``demo/ecommerce/``:

    python scripts/runtime_demo.py --requests 5

The script attaches TraceImpact's opt-in SQLAlchemy instrumentation to the demo
engine, records request-scoped captures for
``ORMRepository.customer_orders_n_plus_one`` (before) and
``ORMRepository.customer_orders_batched`` (after), writes privacy-preserving
capture JSON files, analyzes both for N+1 patterns and compares them
endpoint-by-endpoint.

Structural measurements (queries per request, N+1 findings, redundant
executions) are deterministic for a given seeded database and request count.
Timings are illustrative local measurements and are printed exactly as
measured, never assumed.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from traceimpact.runtime import (  # noqa: E402
    RuntimeRecorder,
    analyze_capture,
    compare_captures,
    instrument_sqlalchemy,
    write_capture,
)
from repository import ORMRepository  # noqa: E402

ENDPOINT = "/api/customers/{id}/orders"
METHOD = "GET"
DEFAULT_OUTPUT = ROOT / "reports" / "runtime"


def _capture(
    engine: Any,
    session_factory: Any,
    method_name: str,
    *,
    backend: str,
    customer_id: int,
    requests: int,
) -> Any:
    recorder = RuntimeRecorder(
        project="demo-ecommerce-app",
        service="ecommerce-demo",
        environment="local",
        app_version="demo",
        framework=None,
        orm="sqlalchemy",
        driver="postgresql",
        capture_source=True,
        auto_git=False,
    )
    unsubscribe = instrument_sqlalchemy(recorder, engine, orm="sqlalchemy", driver="postgresql")
    try:
        for _ in range(requests):
            with recorder.request(
                endpoint=ENDPOINT,
                method=METHOD,
                endpoint_source="explicit",
                backend=backend,
            ) as handle:
                session = session_factory()
                try:
                    repository = ORMRepository(session)
                    getattr(repository, method_name)(customer_id)
                    handle.set_status(200)
                finally:
                    session.close()
    finally:
        unsubscribe()
    return recorder.finish()


def _pick_customer(connection: Any, requested: Optional[int]) -> tuple[int, int]:
    if requested is not None:
        count = int(
            connection.execute(
                text("SELECT COUNT(*) FROM orders WHERE customer_id = :cid"),
                {"cid": requested},
            ).scalar()
            or 0
        )
        return requested, count
    row = connection.execute(
        text(
            "SELECT customer_id, COUNT(*) AS c FROM orders "
            "GROUP BY customer_id ORDER BY c DESC, customer_id ASC LIMIT 1"
        )
    ).first()
    if row is None:
        raise SystemExit("No orders found. Seed the demo database first (scripts/setup_demo_db.py).")
    return int(row[0]), int(row[1])


def _endpoint_summary(analysis: Any) -> Any:
    for endpoint in analysis.endpoints:
        if endpoint.operation == f"{METHOD} {ENDPOINT}":
            return endpoint
    return None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dsn",
        default=os.environ.get("DEMO_DATABASE_URL")
        or os.environ.get("TRACEIMPACT_DATABASE_URL")
        or os.environ.get("DATABASE_URL"),
        help="Standalone demo database DSN (or DEMO_DATABASE_URL / TRACEIMPACT_DATABASE_URL).",
    )
    parser.add_argument("--customer-id", type=int, default=None, help="Customer to exercise (default: deterministic top customer).")
    parser.add_argument("--requests", type=int, default=5, help="Requests per capture (default: 5; >= 3 for timing comparison).")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT), help="Directory for before.json/after.json captures.")
    parser.add_argument(
        "--fail-on-non-improvement",
        action="store_true",
        help="Exit 10 unless the overall comparison verdict is 'improved' (timing noise can make this flaky).",
    )
    args = parser.parse_args(argv)
    if not args.dsn:
        parser.error("No DSN: pass --dsn or set DEMO_DATABASE_URL / TRACEIMPACT_DATABASE_URL.")
    if args.requests < 1:
        parser.error("--requests must be >= 1")

    engine = create_engine(args.dsn, future=True)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        with engine.connect() as connection:
            customer_id, order_count = _pick_customer(connection, args.customer_id)
        print(f"customer: {customer_id} ({order_count} orders, page limit 20)")
        if order_count < 5:
            print(
                "Not enough orders for this customer to reach the default N+1 threshold (5 executions). "
                "Pick another customer or seed more orders.",
                file=sys.stderr,
            )
            return 2

        # Warm up both code paths outside capture so connection/statement setup
        # is not counted in either measurement.
        for method_name in ("customer_orders_n_plus_one", "customer_orders_batched"):
            session = session_factory()
            try:
                getattr(ORMRepository(session), method_name)(customer_id)
            finally:
                session.close()

        before = _capture(
            engine,
            session_factory,
            "customer_orders_n_plus_one",
            backend="customer_orders_n_plus_one",
            customer_id=customer_id,
            requests=args.requests,
        )
        after = _capture(
            engine,
            session_factory,
            "customer_orders_batched",
            backend="customer_orders_batched",
            customer_id=customer_id,
            requests=args.requests,
        )
    finally:
        engine.dispose()

    output_dir = Path(args.output_dir)
    before_path = write_capture(before, output_dir / "before.json")
    after_path = write_capture(after, output_dir / "after.json")

    before_analysis = analyze_capture(before)
    after_analysis = analyze_capture(after)
    report = compare_captures(
        before,
        after,
        min_requests=3,
        latency_threshold_pct=20.0,
        before_label=str(before_path),
        after_label=str(after_path),
    )

    print(f"captures: {before_path} and {after_path}")
    for label, analysis in (("before", before_analysis), ("after", after_analysis)):
        ep = _endpoint_summary(analysis)
        print(
            f"{label}: requests={analysis.request_count} queries/request="
            f"{(ep.queries_per_request if ep else 0.0):.2f} "
            f"nplus1_findings={len(analysis.nplusone_findings)} "
            f"nplus1_occurrences={(ep.nplusone_occurrences if ep else 0)} "
            f"redundant_exec={(ep.redundant_executions if ep else 0)} "
            f"redundant_db_ms={(ep.redundant_db_time_ms if ep else 0.0):.3f}"
        )
        if ep is not None:
            print(
                f"  observed timing: latency median={ep.request_latency_median_ms} ms "
                f"p95={ep.request_latency_p95_ms} ms "
                f"db_ms/request={ep.db_time_per_request_ms} ms"
            )
    print(f"comparison: {report.verdict} - {report.summary}")
    for item in report.endpoints:
        print(f"  endpoint {item.operation}: {item.verdict}")
        for evidence in item.evidence:
            print(f"    - {evidence}")
        for warning in item.warnings:
            print(f"    ! {warning}")

    before_ep = _endpoint_summary(before_analysis)
    after_ep = _endpoint_summary(after_analysis)
    structural_ok = (
        before_ep is not None
        and after_ep is not None
        and len(before_analysis.nplusone_findings) >= 2
        and len(after_analysis.nplusone_findings) == 0
        and after_ep.queries_per_request < before_ep.queries_per_request
        and after_ep.nplusone_occurrences == 0
    )
    if not structural_ok:
        print(
            "Structural expectation failed: expected >= 2 N+1 findings before, 0 after, "
            "and fewer queries per request after.",
            file=sys.stderr,
        )
        return 1
    print("structural check: PASS (N+1 candidates removed and queries/request reduced)")
    print(
        "next: traceimpact runtime analyze "
        f"{before_path} --format json; traceimpact runtime compare {before_path} {after_path}"
    )
    if args.fail_on_non_improvement and report.verdict != "improved":
        return 10
    return 0


if __name__ == "__main__":
    sys.exit(main())
