"""The extra tool cards: one module per group of related tools, registered automatically.

Every public module in this package (not starting with ``_``) is imported, and each :class:`~tooler.tools.base.BaseTool`
subclass it defines (not imported from elsewhere) becomes a built-in tool. A module that fails to import is skipped
and reported in :data:`LOAD_ERRORS`, so one broken module cannot take the server down.

The extra tools are opt-in (``load_with_all = False``), like the software engineering tools: a run uses them when
they are picked in the app, set as the admin's defaults, or named explicitly. With many tools picked, the solver's
tool router (``tooler/router.py``) shortlists the ones that fit the query before the planner reads their cards.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from typing import Dict, List, Type

from ..base import BaseTool

LOAD_ERRORS: Dict[str, str] = {}

# Modules still being written: their files are kept in the package but not loaded, and their tests are skipped
# (tests/conftest.py), until each is finished and removed from this set. See docs/EXTRA_TOOLS.md.
PENDING = frozenset({
    "data_tools", "math_calc", "pkg_meta", "research_scholarly", "se_debugging", "se_infra_lint",
    "se_network_calc", "se_sql", "sec_reference", "text_local", "web_archive",
})


def _discover() -> List[Type[BaseTool]]:
    found: List[Type[BaseTool]] = []
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda i: i.name):
        if info.name.startswith("_") or info.name in PENDING:
            continue
        name = f"{__name__}.{info.name}"
        try:
            module = importlib.import_module(name)
        except Exception as exc:  # a broken module must not break the toolbox
            LOAD_ERRORS[info.name] = f"{type(exc).__name__}: {exc}"
            continue
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, BaseTool) and cls is not BaseTool and cls.__module__ == name \
                    and cls.__name__.endswith("_Tool"):
                found.append(cls)
    return found


EXTRA_TOOLS: List[Type[BaseTool]] = _discover()

__all__ = ["EXTRA_TOOLS", "LOAD_ERRORS", "PENDING"]
