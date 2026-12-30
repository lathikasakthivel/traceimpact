"""Deprecated compatibility alias for the :mod:`traceimpact` package.

PlanGuard was renamed to TraceImpact in 0.5.0. This package maps legacy
``planguard`` imports onto the canonical :mod:`traceimpact` modules without
duplicating implementation code. New code must import ``traceimpact``.
The alias is scheduled for removal no earlier than 1.0.0.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys
import warnings

from traceimpact import __version__

_ALIAS_PREFIX = __name__ + "."
_TARGET_PREFIX = "traceimpact."
_warned = False


def _warn_legacy() -> None:
    global _warned
    if not _warned:
        _warned = True
        warnings.warn(
            "The 'planguard' Python package is deprecated; import 'traceimpact' instead.",
            DeprecationWarning,
            stacklevel=3,
        )


class _AliasLoader(importlib.abc.Loader):
    def __init__(self, target_name: str, module) -> None:  # noqa: ANN001
        self.target_name = target_name
        self.module = module

    def create_module(self, spec):  # noqa: ANN001
        sys.modules[spec.name] = self.module
        return self.module

    def exec_module(self, module):  # noqa: ANN001
        return None


class _AliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):  # noqa: ANN001
        if not fullname.startswith(_ALIAS_PREFIX):
            return None
        suffix = fullname[len(_ALIAS_PREFIX) :]
        target_name = _TARGET_PREFIX + suffix
        try:
            module = importlib.import_module(target_name)
        except ModuleNotFoundError:
            return None
        loader = _AliasLoader(target_name, module)
        is_package = hasattr(module, "__path__")
        return importlib.util.spec_from_loader(fullname, loader, is_package=is_package)


if not any(isinstance(finder, _AliasFinder) for finder in sys.meta_path):
    sys.meta_path.insert(0, _AliasFinder())


def __getattr__(name: str):
    if name.startswith("__"):
        raise AttributeError(name)
    try:
        module = importlib.import_module(_TARGET_PREFIX + name)
    except ModuleNotFoundError as exc:
        raise AttributeError(name) from exc
    _warn_legacy()
    return module


_warn_legacy()

__all__ = ["__version__"]
