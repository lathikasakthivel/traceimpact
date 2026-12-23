"""Persistent, version-aware database change-impact and verification engine."""

from planguard.impact.analyzer import MigrationPlan, analyze_impact, plan_migrations
from planguard.impact.candidates import assign_candidate_ids, generate_fix_candidates
from planguard.impact.catalog import (
    CatalogDelta,
    IndexDef,
    ParsedChange,
    SchemaCatalog,
    TableDef,
    build_catalog,
    diff_catalogs,
    parse_migration_text,
    schema_version,
)
from planguard.impact.selection import ChangeSelection, select_changed_queries
from planguard.impact.verify import verify_fix

__all__ = [
    "CatalogDelta",
    "ChangeSelection",
    "IndexDef",
    "MigrationPlan",
    "ParsedChange",
    "SchemaCatalog",
    "TableDef",
    "analyze_impact",
    "assign_candidate_ids",
    "build_catalog",
    "diff_catalogs",
    "generate_fix_candidates",
    "parse_migration_text",
    "plan_migrations",
    "schema_version",
    "select_changed_queries",
    "verify_fix",
]
