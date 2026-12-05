"""Implementation of ``pals_agent.proof_reuse``, split by responsibility (pals#493).

Import from ``pals_agent.proof_reuse``: it re-exports every name. The moved code reads the name
tests replace there (``INSTANCE_LATEST_START_SECONDS``) through ``facade``, at call time.
"""

import importlib
from typing import Any


class _Facade:
    """``pals_agent.proof_reuse``, looked up when an attribute is read rather than at import.

    The moved code reads the names that stay on the facade, or that tests replace there, as
    ``_api.<name>``. Resolving the module at that moment keeps the submodules out of an import
    cycle with it, so the facade and any submodule can be imported first, from any thread.
    """

    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        return getattr(importlib.import_module("pals_agent.proof_reuse"), name)


facade = _Facade()
