"""PostgreSQL adapter implementation (psycopg2)."""

from __future__ import annotations

import time
from typing import Any, Optional

import psycopg2
from psycopg2 import errors as pg_errors

from traceimpact.adapters.base import DatabaseAdapter, ExecutionMeasurement, RelationStats
from traceimpact.adapters.postgres.plan_parser import parse_explain_json
from traceimpact.errors import AdapterError, ConnectionError
from traceimpact.models.index import ExistingIndex
from traceimpact.models.plan import PlanIR
from traceimpact.sql.parser import split_sql_statements, to_psycopg_sql


class PostgresAdapter(DatabaseAdapter):
    """PostgreSQL database adapter.

    Safety: EXPLAIN ANALYZE on DML statements is executed inside a transaction
    that is always rolled back, so benchmarking never leaves data changes behind
    on a target database.
    """

    name = "postgres"
    dialect = "postgres"

    def __init__(
        self,
        dsn: str,
        *,
        connect_timeout: int = 5,
        statement_timeout_ms: int = 120_000,
        application_name: str = "traceimpact",
    ) -> None:
        if not dsn:
            raise ConnectionError("No PostgreSQL connection string provided.")
        self.dsn = dsn
        self.connect_timeout = connect_timeout
        self.statement_timeout_ms = statement_timeout_ms
        self.application_name = application_name
        self._conn: Optional[psycopg2.extensions.connection] = None
        self._server_version: Optional[str] = None
        self._server_version_num: Optional[int] = None

    # -- lifecycle ---------------------------------------------------------
    def connect(self) -> None:
        if self._conn is not None and not self._conn.closed:
            return
        try:
            self._conn = psycopg2.connect(
                self.dsn,
                connect_timeout=self.connect_timeout,
                application_name=self.application_name,
            )
            self._conn.autocommit = False
            with self._conn.cursor() as cur:
                cur.execute("SET statement_timeout = %s", (int(self.statement_timeout_ms),))
                cur.execute("SELECT current_setting('server_version'), current_setting('server_version_num')")
                version, version_num = cur.fetchone()
                self._server_version = version
                self._server_version_num = int(version_num)
            self._conn.commit()
        except psycopg2.OperationalError as exc:
            raise ConnectionError(
                f"Could not connect to PostgreSQL: {exc}",
                hint="Check the database URL, that the server is running and accepts connections.",
            ) from exc
        except Exception as exc:
            raise ConnectionError(f"Could not initialise PostgreSQL connection: {exc}") from exc

    def close(self) -> None:
        if self._conn is not None and not self._conn.closed:
            try:
                self._conn.rollback()
            except Exception:
                pass
            self._conn.close()
        self._conn = None

    def __enter__(self) -> "PostgresAdapter":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is not None and self._conn is not None:
            try:
                self._conn.rollback()
            except Exception:
                pass
        self.close()

    def _require_conn(self):
        if self._conn is None or self._conn.closed:
            self.connect()
        return self._conn

    # -- server info -------------------------------------------------------
    def server_version(self) -> str:
        self._require_conn()
        return self._server_version or "unknown"

    @property
    def server_version_num(self) -> int:
        self._require_conn()
        return self._server_version_num or 0

    # -- execution ---------------------------------------------------------
    def _explain_sql(self, sql: str, *, analyze: bool, buffers: bool, verbose: bool) -> str:
        options = ["FORMAT JSON"]
        if analyze:
            options.append("ANALYZE")
        if buffers:
            options.append("BUFFERS")
        if verbose:
            options.append("VERBOSE")
        return f"EXPLAIN ({', '.join(options)}) {sql}"

    def explain(
        self,
        sql: str,
        params: Optional[dict[str, Any]] = None,
        *,
        analyze: bool = True,
        buffers: bool = True,
        verbose: bool = False,
        rollback: bool = True,
    ) -> PlanIR:
        conn = self._require_conn()
        explain_sql = self._explain_sql(sql, analyze=analyze, buffers=buffers, verbose=verbose)
        try:
            with conn.cursor() as cur:
                if params:
                    cur.execute(explain_sql, params)
                else:
                    cur.execute(explain_sql)
                row = cur.fetchone()
            if rollback:
                conn.rollback()
            if row is None:
                raise AdapterError("EXPLAIN returned no rows")
            plan = parse_explain_json(
                row[0],
                pg_version=self._server_version,
                source=sql,
            )
            return plan
        except (pg_errors.QueryCanceled,) as exc:
            conn.rollback()
            raise AdapterError(
                "Query timed out while capturing the execution plan.",
                hint="Increase database.statement_timeout_ms or benchmark.timeout_ms.",
            ) from exc
        except psycopg2.Error as exc:
            conn.rollback()
            raise AdapterError(f"EXPLAIN failed: {_format_pg_error(exc)}") from exc

    def measure(self, sql: str, params: Optional[dict[str, Any]] = None) -> ExecutionMeasurement:
        conn = self._require_conn()
        try:
            with conn.cursor() as cur:
                start = time.perf_counter()
                if params:
                    cur.execute(sql, params)
                else:
                    cur.execute(sql)
                rows = cur.fetchall() if cur.description is not None else []
                elapsed = (time.perf_counter() - start) * 1000.0
                rowcount = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else len(rows)
            conn.rollback()
            return ExecutionMeasurement(latency_ms=elapsed, rows_returned=len(rows), rowcount=rowcount)
        except psycopg2.Error as exc:
            conn.rollback()
            raise AdapterError(f"Query execution failed: {_format_pg_error(exc)}") from exc

    def execute(self, sql: str, params: Optional[dict[str, Any]] = None) -> list[tuple]:
        conn = self._require_conn()
        try:
            with conn.cursor() as cur:
                if params:
                    cur.execute(sql, params)
                else:
                    cur.execute(sql)
                rows = cur.fetchall() if cur.description is not None else []
            conn.commit()
            return rows
        except psycopg2.Error as exc:
            conn.rollback()
            raise AdapterError(f"SQL execution failed: {_format_pg_error(exc)}") from exc

    def execute_script(self, sql_text: str) -> None:
        conn = self._require_conn()
        statements = split_sql_statements(sql_text)
        try:
            with conn.cursor() as cur:
                for stmt in statements:
                    cur.execute(stmt.sql)
            conn.commit()
        except psycopg2.Error as exc:
            conn.rollback()
            raise AdapterError(f"SQL script failed: {_format_pg_error(exc)}") from exc

    def execute_raw(self, sql: str, params: Optional[dict[str, Any]] = None) -> None:
        """Execute without committing (for multi-step transactional flows)."""
        conn = self._require_conn()
        with conn.cursor() as cur:
            if params:
                cur.execute(sql, params)
            else:
                cur.execute(sql)

    # -- introspection -----------------------------------------------------
    def list_indexes(self, table: Optional[str] = None) -> list[ExistingIndex]:
        query = """
            SELECT
                ci.relname AS index_name,
                ct.relname AS table_name,
                am.amname AS method,
                i.indisunique,
                i.indisprimary,
                pg_get_indexdef(i.indexrelid) AS definition,
                pg_get_expr(i.indpred, i.indrelid) AS predicate,
                ARRAY(
                    SELECT a.attname
                    FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
                    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                    WHERE k.attnum > 0
                    ORDER BY k.ord
                ) AS columns
            FROM pg_index i
            JOIN pg_class ci ON ci.oid = i.indexrelid
            JOIN pg_class ct ON ct.oid = i.indrelid
            JOIN pg_am am ON am.oid = ci.relam
            JOIN pg_namespace n ON n.oid = ct.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND ct.relkind IN ('r', 'p', 'm')
        """
        params: Optional[dict[str, Any]] = None
        if table:
            query += " AND ct.relname = %(table)s"
            params = {"table": table}
        query += " ORDER BY ct.relname, ci.relname"
        rows = self.execute(query, params)
        indexes: list[ExistingIndex] = []
        for row in rows:
            index_name, table_name, method, is_unique, is_primary, definition, predicate, columns = row
            indexes.append(
                ExistingIndex(
                    name=index_name,
                    table=table_name,
                    columns=list(columns or []),
                    definition=definition or "",
                    method=method or "btree",
                    is_unique=bool(is_unique),
                    is_primary=bool(is_primary),
                    predicate=predicate,
                )
            )
        return indexes

    def relation_stats(self, table: str) -> RelationStats:
        query = """
            SELECT
                c.relname,
                c.reltuples::float8,
                c.relpages::int,
                pg_total_relation_size(c.oid)::bigint,
                ARRAY(
                    SELECT a.attname
                    FROM pg_attribute a
                    WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                    ORDER BY a.attnum
                )
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relname = %(table)s
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
            LIMIT 1
        """
        rows = self.execute(query, {"table": table})
        if not rows:
            return RelationStats(table=table)
        name, reltuples, relpages, total_size, columns = rows[0]
        return RelationStats(
            table=name,
            estimated_rows=float(reltuples or 0),
            relation_pages=int(relpages or 0),
            total_size_bytes=int(total_size or 0),
            columns=list(columns or []),
        )

    def table_exists(self, table: str) -> bool:
        rows = self.execute(
            """
            SELECT 1 FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relname = %(table)s AND c.relkind IN ('r','p','m')
              AND n.nspname NOT IN ('pg_catalog','information_schema')
            LIMIT 1
            """,
            {"table": table},
        )
        return bool(rows)

    def has_extension(self, name: str) -> bool:
        try:
            rows = self.execute("SELECT 1 FROM pg_extension WHERE extname = %(name)s", {"name": name})
            return bool(rows)
        except AdapterError:
            return False

    def has_pg_stat_statements(self) -> bool:
        return self.has_extension("pg_stat_statements")

    def has_hypopg(self) -> bool:
        return self.has_extension("hypopg")

    def relation_size(self, table: str) -> int:
        rows = self.execute(
            "SELECT pg_total_relation_size(%(table)s::regclass)",
            {"table": table},
        )
        return int(rows[0][0]) if rows else 0

    def list_tables(self) -> list[str]:
        rows = self.execute(
            """
            SELECT c.relname FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r','p') AND n.nspname = 'public'
            ORDER BY c.relname
            """
        )
        return [r[0] for r in rows]

    def introspect_catalog(self, *, schemas: Optional[list[str]] = None):
        """Read tables, columns, constraints, indexes and advanced objects.

        Read-only: only catalog queries are executed. By default the current
        schema is inspected; pass ``schemas`` to inspect named schemas. Newer
        PostgreSQL objects (views, matviews, sequences, enums, partitioning)
        are introspected best-effort; failures are recorded in
        ``catalog.notes`` instead of aborting drift detection.
        """
        import re

        from traceimpact.impact.catalog import (
            IndexDef,
            SchemaCatalog,
            SequenceDef,
            TableDef,
            TypeDef,
            ViewDef,
        )

        if schemas is None:
            rows = self.execute("SELECT current_schema()")
            schema_name = rows[0][0] if rows and rows[0] else "public"
            schema_list = [schema_name or "public"]
        else:
            schema_list = [str(name) for name in schemas if str(name).strip()]
            if not schema_list:
                return SchemaCatalog()

        catalog = SchemaCatalog()

        column_rows = self.execute(
            """
            SELECT c.relname, a.attname,
                   pg_catalog.format_type(a.atttypid, a.atttypmod),
                   a.attnotnull,
                   pg_get_expr(ad.adbin, ad.adrelid) AS default_expr,
                   a.attgenerated,
                   a.attidentity
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_attribute a
              ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
            LEFT JOIN pg_attrdef ad
              ON ad.adrelid = c.oid AND ad.adnum = a.attnum
            WHERE c.relkind IN ('r', 'p')
              AND n.nspname = ANY(%(schemas)s)
            ORDER BY n.nspname, c.relname, a.attnum
            """,
            {"schemas": schema_list},
        )
        for relname, attname, data_type, attnotnull, default_expr, attgenerated, attidentity in column_rows:
            table_name = str(relname).lower()
            table = catalog.tables.setdefault(table_name, TableDef(name=table_name))
            if attname:
                col_name = str(attname).lower()
                type_text = str(data_type or "").lower()
                table.columns[col_name] = type_text
                generated = None
                if attgenerated:
                    generated = default_expr
                table.column_details[col_name] = {
                    "type": type_text,
                    "not_null": bool(attnotnull),
                    "default": None if attgenerated else default_expr,
                    "generated": generated,
                    "identity": (
                        "always" if str(attidentity) == "a" else ("by_default" if str(attidentity) == "d" else None)
                    ),
                }
            if attnotnull:
                table.constraints.add("not_null")

        constraint_rows = self.execute(
            """
            SELECT c.relname, con.conname, con.contype,
                   pg_get_constraintdef(con.oid) AS definition,
                   ARRAY(
                       SELECT a.attname
                       FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
                       JOIN pg_attribute a
                         ON a.attrelid = con.conrelid AND a.attnum = k.attnum
                       ORDER BY k.ord
                   ) AS columns,
                   rc.relname AS ref_table
            FROM pg_constraint con
            JOIN pg_class c ON c.oid = con.conrelid
            LEFT JOIN pg_class rc ON rc.oid = con.confrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p')
              AND n.nspname = ANY(%(schemas)s)
            ORDER BY c.relname, con.conname
            """,
            {"schemas": schema_list},
        )
        kind_map = {
            "p": "primary_key",
            "u": "unique",
            "f": "foreign_key",
            "c": "check",
            "x": "exclusion",
        }
        for relname, conname, contype, definition, columns, ref_table in constraint_rows:
            table_name = str(relname).lower()
            table = catalog.tables.setdefault(table_name, TableDef(name=table_name))
            kind = kind_map.get(str(contype))
            if kind:
                table.constraints.add(kind)
            if conname:
                table.constraints.add(str(conname).lower())
            detail: dict[str, Any] = {
                "kind": kind or str(contype or ""),
                "name": str(conname).lower() if conname else None,
                "columns": [str(c).lower() for c in (columns or [])],
                "definition": str(definition or ""),
            }
            if ref_table:
                detail["references_table"] = str(ref_table).lower()
                definition_text = str(definition or "")
                delete_match = re.search(r"ON DELETE ([A-Z ]+?)(?: ON UPDATE| DEFERRABLE| NOT DEFERRABLE|$)", definition_text)
                if delete_match:
                    detail["on_delete"] = delete_match.group(1).strip()
                update_match = re.search(r"ON UPDATE ([A-Z ]+?)(?: DEFERRABLE| NOT DEFERRABLE|$)", definition_text)
                if update_match:
                    detail["on_update"] = update_match.group(1).strip()
            table.constraint_details.append(detail)

        # ---- partitioning / inheritance ---------------------------------
        try:
            partition_rows = self.execute(
                """
                SELECT c.relname,
                       pg_get_partkeydef(c.oid) AS partkey,
                       c.relispartition,
                       CASE WHEN c.relispartition
                            THEN pg_get_expr(c.relpartbound, c.oid)
                       END AS partbound
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p')
                  AND n.nspname = ANY(%(schemas)s)
                """,
                {"schemas": schema_list},
            )
            for relname, partkey, is_partition, partbound in partition_rows:
                table = catalog.tables.setdefault(str(relname).lower(), TableDef(name=str(relname).lower()))
                if partkey:
                    table.partition_by = str(partkey)
                if is_partition and partbound:
                    table.partition_bound = str(partbound)
            parent_rows = self.execute(
                """
                SELECT c.relname, pc.relname AS parent_name
                FROM pg_class c
                JOIN pg_inherits inh ON inh.inhrelid = c.oid
                JOIN pg_class pc ON pc.oid = inh.inhparent
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = ANY(%(schemas)s)
                  AND c.relkind IN ('r', 'p')
                  AND pc.relkind IN ('r', 'p')
                """,
                {"schemas": schema_list},
            )
            for relname, parent_name in parent_rows:
                table_name = str(relname).lower()
                table = catalog.tables.setdefault(table_name, TableDef(name=table_name))
                parent_key = str(parent_name).lower()
                if table.partition_of is None and table.partition_bound is not None:
                    table.partition_of = parent_key
                elif parent_key not in table.inherits:
                    table.inherits.append(parent_key)
        except Exception as exc:  # pragma: no cover - defensive for older servers
            catalog.notes.append(f"Partition metadata could not be introspected: {exc}")

        # ---- indexes ------------------------------------------------------
        index_rows = self.execute(
            """
            SELECT
                ci.relname AS index_name,
                ct.relname AS table_name,
                am.amname AS method,
                i.indisunique,
                pg_get_indexdef(i.indexrelid) AS definition,
                pg_get_expr(i.indpred, i.indrelid) AS predicate,
                ARRAY(
                    SELECT a.attname
                    FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
                    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                    WHERE k.attnum > 0 AND k.ord <= i.indnkeyatts
                    ORDER BY k.ord
                ) AS columns,
                ARRAY(
                    SELECT a.attname
                    FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
                    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                    WHERE k.attnum > 0 AND k.ord > i.indnkeyatts
                    ORDER BY k.ord
                ) AS include_columns
            FROM pg_index i
            JOIN pg_class ci ON ci.oid = i.indexrelid
            JOIN pg_class ct ON ct.oid = i.indrelid
            JOIN pg_am am ON am.oid = ci.relam
            JOIN pg_namespace n ON n.oid = ct.relnamespace
            WHERE n.nspname = ANY(%(schemas)s)
              AND ct.relkind IN ('r', 'p')
              AND NOT EXISTS (
                  SELECT 1 FROM pg_constraint con WHERE con.conindid = i.indexrelid
              )
            ORDER BY ct.relname, ci.relname
            """,
            {"schemas": schema_list},
        )
        key_terms: dict[str, list[tuple[int, str]]] = {}
        try:
            key_rows = self.execute(
                """
                SELECT ci.relname, k.ord, pg_get_indexdef(i.indexrelid, k.ord::int, true)
                FROM pg_index i
                JOIN pg_class ci ON ci.oid = i.indexrelid
                JOIN pg_class ct ON ct.oid = i.indrelid
                JOIN pg_namespace n ON n.oid = ct.relnamespace
                CROSS JOIN LATERAL generate_series(1, i.indnkeyatts) AS k(ord)
                WHERE n.nspname = ANY(%(schemas)s)
                  AND ct.relkind IN ('r', 'p')
                ORDER BY ci.relname, k.ord
                """,
                {"schemas": schema_list},
            )
            for index_name, ord_value, term_text in key_rows:
                key_terms.setdefault(str(index_name).lower(), []).append((int(ord_value), str(term_text)))
        except Exception as exc:  # pragma: no cover
            catalog.notes.append(f"Index key expressions could not be introspected: {exc}")

        plain_column_re = re.compile(
            r'^"?([A-Za-z_][A-Za-z0-9_$]*)"?(?:\s+(?:ASC|DESC))?(?:\s+NULLS\s+(?:FIRST|LAST))?(?:\s+[A-Za-z_][A-Za-z0-9_.]*)?$'
        )
        for row in index_rows:
            name, table_name, method, is_unique, definition, predicate, columns, include_columns = row
            index_name = str(name).lower()
            table_key = str(table_name).lower()
            terms: list[dict[str, Any]] = []
            ordered_terms = sorted(key_terms.get(index_name, []))
            expression_terms: list[str] = []
            plain_columns: list[str] = []
            for _ord, raw_term in ordered_terms:
                term_text = raw_term.strip()
                upper_term = term_text.upper()
                desc = bool(re.search(r"\sDESC(?:\s+NULLS\s+(?:FIRST|LAST))?(?:\s+[A-Za-z_][A-Za-z0-9_.]*)?$", upper_term))
                plain = plain_column_re.match(term_text)
                if plain and "(" not in term_text:
                    col_name = plain.group(1).lower()
                    plain_columns.append(col_name)
                    terms.append(
                        {
                            "kind": "column",
                            "column": col_name,
                            "expression": col_name,
                            "desc": desc,
                            "nulls_first": desc,
                            "opclass": None,
                        }
                    )
                else:
                    stripped = re.sub(
                        r"\s+(?:ASC|DESC)(?:\s+NULLS\s+(?:FIRST|LAST))?(?:\s+[A-Za-z_][A-Za-z0-9_.]*)?$",
                        "",
                        term_text,
                        flags=re.IGNORECASE,
                    )
                    expression_terms.append(stripped)
                    terms.append(
                        {
                            "kind": "expression",
                            "column": None,
                            "expression": stripped,
                            "desc": desc,
                            "nulls_first": desc,
                            "opclass": None,
                        }
                    )
            if not plain_columns and columns:
                plain_columns = [str(c).lower() for c in columns]
            index_def = IndexDef(
                name=index_name,
                table=table_key,
                columns=plain_columns,
                unique=bool(is_unique),
                using=str(method or "btree").lower(),
                where=predicate,
                raw=definition or "",
                include=[str(c).lower() for c in (include_columns or [])],
                expressions=expression_terms,
                terms=terms,
            )
            catalog.indexes[index_name] = index_def
            catalog.tables.setdefault(table_key, TableDef(name=table_key)).indexes.add(index_name)

        # ---- views and materialized views --------------------------------
        try:
            view_rows = self.execute(
                """
                SELECT c.relname, c.relkind, pg_get_viewdef(c.oid, true) AS definition
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('v', 'm')
                  AND n.nspname = ANY(%(schemas)s)
                ORDER BY c.relname
                """,
                {"schemas": schema_list},
            )
            for relname, relkind, definition in view_rows:
                name = str(relname).lower()
                materialized = str(relkind) == "m"
                view_def = ViewDef(
                    name=name,
                    definition=str(definition or "").strip(),
                    materialized=materialized,
                    depends_on=[],
                    raw="",
                )
                target = catalog.materialized_views if materialized else catalog.views
                target[name] = view_def
        except Exception as exc:  # pragma: no cover
            catalog.notes.append(f"Views could not be introspected: {exc}")

        # ---- sequences ----------------------------------------------------
        try:
            sequence_rows = self.execute(
                """
                SELECT s.sequencename, s.start_value, s.increment_by, s.min_value, s.max_value, s.cycle
                FROM pg_sequences s
                JOIN pg_class c ON c.relname = s.sequencename
                JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = s.schemaname
                WHERE s.schemaname = ANY(%(schemas)s)
                  AND NOT EXISTS (
                      SELECT 1 FROM pg_depend d
                      WHERE d.classid = 'pg_class'::regclass
                        AND d.objid = c.oid
                        AND d.deptype IN ('i', 'a')
                  )
                ORDER BY s.sequencename
                """,
                {"schemas": schema_list},
            )
            for seq_name, start_value, increment_by, min_value, max_value, cycle in sequence_rows:
                name = str(seq_name).lower()
                catalog.sequences[name] = SequenceDef(
                    name=name,
                    start=str(start_value) if start_value is not None else None,
                    increment=str(increment_by) if increment_by is not None else None,
                    minvalue=str(min_value) if min_value is not None else None,
                    maxvalue=str(max_value) if max_value is not None else None,
                    cycle=bool(cycle),
                )
        except Exception as exc:  # pragma: no cover
            catalog.notes.append(f"Sequences could not be introspected: {exc}")

        # ---- enum types ---------------------------------------------------
        try:
            type_rows = self.execute(
                """
                SELECT t.typname, array_agg(e.enumlabel ORDER BY e.enumsortorder)
                FROM pg_type t
                JOIN pg_enum e ON e.enumtypid = t.oid
                JOIN pg_namespace n ON n.oid = t.typnamespace
                WHERE n.nspname = ANY(%(schemas)s)
                GROUP BY t.typname
                ORDER BY t.typname
                """,
                {"schemas": schema_list},
            )
            for type_name, values in type_rows:
                name = str(type_name).lower()
                labels = [str(v) for v in (values or [])]
                catalog.types[name] = TypeDef(
                    name=name,
                    kind="enum",
                    values=labels,
                    definition=f"ENUM ({', '.join(repr(v) for v in labels)})",
                )
        except Exception as exc:  # pragma: no cover
            catalog.notes.append(f"Enum types could not be introspected: {exc}")

        return catalog

    def measure_write_cost(
        self,
        write_sql: str,
        index_sql: str,
        *,
        iterations: int = 5,
        params: Optional[dict[str, Any]] = None,
    ) -> tuple[float, float]:
        """Measure average write latency before and after creating ``index_sql``.

        Everything runs inside one transaction that is always rolled back, so
        neither the index nor any data modifications persist.
        """
        conn = self._require_conn()
        iterations = max(1, int(iterations))
        try:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("BEGIN")
                start = time.perf_counter()
                for _ in range(iterations):
                    if params:
                        cur.execute(write_sql, params)
                    else:
                        cur.execute(write_sql)
                before_ms = (time.perf_counter() - start) * 1000.0 / iterations
                cur.execute(index_sql)
                start = time.perf_counter()
                for _ in range(iterations):
                    if params:
                        cur.execute(write_sql, params)
                    else:
                        cur.execute(write_sql)
                after_ms = (time.perf_counter() - start) * 1000.0 / iterations
            conn.rollback()
            return before_ms, after_ms
        except psycopg2.Error as exc:
            conn.rollback()
            raise AdapterError(f"Write-cost measurement failed: {_format_pg_error(exc)}") from exc

    def explain_with_hypothetical(self, sql: str, index_ddl: str, params: Optional[dict[str, Any]] = None) -> PlanIR:
        """Create a hypothetical index (HypoPG), EXPLAIN, and clean up.

        Raises :class:`AdapterError` if HypoPG is not installed.
        """
        conn = self._require_conn()
        if not self.has_hypopg():
            raise AdapterError(
                "HypoPG extension is not installed on this database.",
                hint="Install it with: CREATE EXTENSION hypopg;",
            )
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT hypopg_reset()")
                cur.execute(index_ddl.replace("CREATE INDEX", "CREATE HYPOTHETICAL INDEX", 1)
                            .replace("CREATE UNIQUE INDEX", "CREATE HYPOTHETICAL INDEX", 1))
                cur.execute(
                    self._explain_sql(to_psycopg_sql(sql), analyze=False, buffers=True, verbose=False),
                    params or None,
                )
                row = cur.fetchone()
            conn.rollback()
            return parse_explain_json(row[0], pg_version=self._server_version, source=sql)
        except psycopg2.Error as exc:
            conn.rollback()
            raise AdapterError(f"HypoPG EXPLAIN failed: {_format_pg_error(exc)}") from exc
        finally:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT hypopg_reset()")
                conn.commit()
            except Exception:
                conn.rollback()


def _format_pg_error(exc: psycopg2.Error) -> str:
    diag = getattr(exc, "diag", None)
    if diag is not None and getattr(diag, "message_primary", None):
        detail = getattr(diag, "message_detail", None)
        return f"{diag.message_primary} ({detail})" if detail else diag.message_primary
    return str(exc).strip()


def convert_sql_params(sql: str) -> str:
    """Convert ``:name`` placeholders to psycopg2 ``%(name)s`` format."""
    return to_psycopg_sql(sql)
