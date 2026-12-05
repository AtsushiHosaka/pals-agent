"""Implementation of ``pals_agent.explanations``, split by responsibility (pals#493).

Import from ``pals_agent.explanations``: it re-exports every name. The moved code reads the name
tests replace (``_parse_json_object``) through ``facade``, so a replacement is seen at call time.
"""

import importlib
from typing import Any


class _Facade:
    """``pals_agent.explanations``, looked up when an attribute is read rather than at import.

    The moved code reads the names that stay on the facade, or that tests replace there, as
    ``_api.<name>``. Resolving the module at that moment keeps the submodules out of an import
    cycle with it, so the facade and any submodule can be imported first, from any thread.
    """

    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        return getattr(importlib.import_module("pals_agent.explanations"), name)


facade = _Facade()
