"""Implementation of ``pals_agent.pipeline``, split by responsibility (pals#493).

Import from ``pals_agent.pipeline``: it re-exports every name. The module logger stays there, so
the logger name ``pals_agent.pipeline`` is unchanged; the moved code reads it through ``facade``.
"""

import importlib
from typing import Any


class _Facade:
    """``pals_agent.pipeline``, looked up when an attribute is read rather than at import.

    The moved code reads the names that stay on the facade, or that tests replace there, as
    ``_api.<name>``. Resolving the module at that moment keeps the submodules out of an import
    cycle with it, so the facade and any submodule can be imported first, from any thread.
    """

    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        return getattr(importlib.import_module("pals_agent.pipeline"), name)


facade = _Facade()
