"""Shared pytest fixtures for TraceImpact's test suite."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

import pytest

from traceimpact.adapters.postgres.plan_parser import parse_explain_json
from traceimpact.config import Config
from traceimpact.models.plan import PlanIR

FIXTURES = Path(__file__).parent / "fixtures"


def load_plan_fixture(name: str) -> PlanIR:
    """Load one of the captured EXPLAIN (FORMAT JSON) fixtures by file name."""
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return parse_explain_json(data)


@pytest.fixture
def plan_factory() -> Callable[[str], PlanIR]:
    return load_plan_fixture


@pytest.fixture
def config_factory(tmp_path: Path) -> Callable[..., Config]:
    """Create a :class:`Config` rooted in a temporary directory."""

    def _make(**overrides) -> Config:
        config = Config(**overrides)
        config.project_root = str(tmp_path)
        return config

    return _make
