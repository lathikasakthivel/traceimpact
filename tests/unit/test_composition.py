"""Multi-fix composition: duplicate detection, conflicts, ordering and metadata."""

from __future__ import annotations

from traceimpact.impact.composition import (
    compose_fix_candidates,
    compose_fix_sqls,
    find_candidate,
)
from traceimpact.models.impact import FixCandidate


def test_exact_duplicate_index_is_removed_with_warning():
    result = compose_fix_sqls(
        [
            ("a", "restore", "CREATE INDEX idx_a ON orders (customer_id);", ["q1"], "restore_index"),
            ("b", "again", "CREATE INDEX IF NOT EXISTS idx_a ON orders (customer_id);", ["q2"], "restore_index"),
        ]
    )
    assert result.compatible is True
    assert result.combined_sql == "CREATE INDEX idx_a ON orders (customer_id);\n"
    assert result.redundant_members == ["b"]
    assert [(i.severity, i.kind, i.identifier, i.member_ids) for i in result.issues] == [
        ("warning", "duplicate_index", "idx_a", ["a", "b"])
    ]
    assert result.target_queries == ["q1", "q2"]
    assert result.expected_effects == ["restore_index: restore"]
    assert result.interactions[0] == "2 member(s), 1 statement(s) (1 index creation(s))"
    assert any("Member b is fully redundant" in line for line in result.interactions)


def test_same_definition_under_different_name_is_deduplicated():
    result = compose_fix_sqls(
        [
            ("a", "a", "CREATE INDEX idx_a ON orders (customer_id);", ["q1"], "restore_index"),
            ("b", "b", "CREATE INDEX idx_b ON orders (customer_id);", ["q1"], "create_index"),
        ]
    )
    assert result.compatible is True
    assert result.combined_sql == "CREATE INDEX idx_a ON orders (customer_id);\n"
    assert result.redundant_members == ["b"]
    assert [(i.severity, i.kind, i.identifier, i.member_ids) for i in result.issues] == [
        ("warning", "duplicate_index_definition", "idx_b", ["b"])
    ]
    assert "duplicates the definition of 'idx_a'" in result.warnings[0]


def test_same_name_different_definitions_is_a_conflict():
    result = compose_fix_sqls(
        [
            ("a", "a", "CREATE INDEX idx_a ON orders (customer_id);", ["q1"], "restore_index"),
            ("b", "b", "CREATE UNIQUE INDEX idx_a ON orders (customer_id);", ["q1"], "create_index"),
        ]
    )
    assert result.compatible is False
    assert len(result.errors()) == 1
    issue = result.errors()[0]
    assert (issue.kind, issue.identifier, issue.member_ids) == ("index_name_conflict", "idx_a", ["a", "b"])
    assert not result.redundant_members
    # The raw SQL is preserved for inspection even when incompatible.
    assert "CREATE INDEX idx_a" in result.combined_sql
    assert "CREATE UNIQUE INDEX idx_a" in result.combined_sql
    assert any("1 conflict(s) make this composition incompatible" in line for line in result.interactions)


def test_create_then_drop_of_same_index_is_a_conflict():
    result = compose_fix_sqls(
        [
            ("a", "create", "CREATE INDEX idx_x ON orders (id);", [], "create_index"),
            ("b", "drop", "DROP INDEX idx_x;", [], "drop_index"),
        ]
    )
    assert result.compatible is False
    assert [i.kind for i in result.errors()] == ["create_drop_conflict"]
    assert result.errors()[0].identifier == "idx_x"
    assert result.errors()[0].member_ids == ["a", "b"]


def test_drop_then_recreate_is_a_compatible_replace_sequence():
    result = compose_fix_sqls(
        [
            ("a", "drop", "DROP INDEX idx_x;", [], "drop_index"),
            ("b", "create", "CREATE INDEX idx_x ON orders (id);", [], "restore_index"),
        ]
    )
    assert result.compatible is True
    assert result.combined_sql == "DROP INDEX idx_x;\nCREATE INDEX idx_x ON orders (id);\n"
    assert result.redundant_members == []
    assert [(i.severity, i.kind, i.identifier, i.member_ids) for i in result.issues] == [
        ("warning", "replace_sequence", "idx_x", ["a", "b"])
    ]
    assert "drop is ordered before create" in result.warnings[0]


def test_statements_are_ordered_drops_creates_analyze_other():
    result = compose_fix_sqls(
        [
            ("a", "analyze", "ANALYZE orders;", ["q1"], "analyze"),
            ("b", "create", "CREATE INDEX idx_b ON orders (status);", ["q2"], "create_index"),
            ("c", "drop", "DROP INDEX IF EXISTS idx_old;", ["q1"], "restore_index"),
            ("d", "other", "ALTER TABLE orders ADD COLUMN note text;", [], "other"),
        ]
    )
    assert result.compatible is True
    assert result.combined_sql == (
        "DROP INDEX IF EXISTS idx_old;\n"
        "CREATE INDEX idx_b ON orders (status);\n"
        "ANALYZE orders;\n"
        "ALTER TABLE orders ADD COLUMN note text;\n"
    )
    assert result.target_queries == ["q1", "q2"]
    member_c = result.members[2]
    assert member_c.candidate_id == "c"
    assert member_c.drops_indexes == ["idx_old"]
    member_b = result.members[1]
    assert member_b.creates_indexes == ["idx_b"]
    assert member_b.tables == ["orders"]


def test_duplicate_analyze_is_removed_but_single_member_not_marked_redundant():
    result = compose_fix_sqls([("a", "a", "ANALYZE orders;\nANALYZE orders;", ["q1"], "analyze")])
    assert result.compatible is True
    assert result.combined_sql == "ANALYZE orders;\n"
    assert result.redundant_members == []
    assert [(i.kind, i.severity, i.identifier) for i in result.issues] == [
        ("duplicate_analyze", "warning", "orders")
    ]


def test_duplicate_analyze_across_members_marks_second_member_redundant():
    result = compose_fix_sqls(
        [
            ("a", "a", "ANALYZE orders;", ["q1"], "analyze"),
            ("b", "b", "ANALYZE orders;", ["q2"], "analyze"),
        ]
    )
    assert result.compatible is True
    assert result.combined_sql == "ANALYZE orders;\n"
    assert result.redundant_members == ["b"]
    assert result.issues[0].kind == "duplicate_analyze"
    assert result.issues[0].member_ids == ["a", "b"]


def test_multi_statement_member_and_partial_index_metadata():
    result = compose_fix_sqls(
        [
            (
                "a",
                "combo",
                "DROP INDEX idx_old;\nCREATE INDEX idx_new ON orders (status);\nANALYZE orders;",
                ["q1"],
                "restore_index",
            ),
            (
                "b",
                "partial",
                "CREATE INDEX CONCURRENTLY idx_x ON orders USING gin (status) WHERE total > 0;",
                [],
                "create_index",
            ),
        ]
    )
    assert result.compatible is True
    assert result.combined_sql == (
        "DROP INDEX idx_old;\n"
        "CREATE INDEX idx_new ON orders (status);\n"
        "CREATE INDEX CONCURRENTLY idx_x ON orders USING gin (status) WHERE total > 0;\n"
        "ANALYZE orders;\n"
    )
    partial = result.members[1]
    assert partial.candidate_id == "b"
    assert partial.creates_indexes == ["idx_x"]
    assert partial.tables == ["orders"]
    assert partial.sql == "CREATE INDEX CONCURRENTLY idx_x ON orders USING gin (status) WHERE total > 0;"


def test_empty_and_blank_composition_is_incompatible():
    result = compose_fix_sqls([("a", "a", "   ", [], "x")])
    assert result.compatible is False
    assert result.combined_sql == ""
    assert result.members == []
    assert [(i.severity, i.kind) for i in result.issues] == [("error", "empty")]

    blank = compose_fix_sqls([])
    assert blank.compatible is False
    assert blank.errors()[0].kind == "empty"


def test_compose_fix_candidates_and_find_candidate():
    candidates = [
        FixCandidate(id="c1", kind="restore_index", title="T", sql="CREATE INDEX idx_a ON orders (id);", target_queries=["q1"]),
        FixCandidate(id="c2", kind="analyze", title="A", sql="ANALYZE orders;", target_queries=["q2"]),
    ]
    result = compose_fix_candidates(candidates)
    assert result.compatible is True
    assert result.combined_sql == "CREATE INDEX idx_a ON orders (id);\nANALYZE orders;\n"
    assert result.target_queries == ["q1", "q2"]
    assert [m.candidate_id for m in result.members] == ["c1", "c2"]
    assert result.id.startswith("composition-")
    assert len(result.id) == len("composition-") + 12

    # Deterministic id for the same member ids and SQL.
    assert compose_fix_candidates(candidates).id == result.id
    assert find_candidate(candidates, "c2") is candidates[1]
    assert find_candidate(candidates, "missing") is None
