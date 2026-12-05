"""Implementation of ``pals_agent.worker``, split by responsibility (pals#493).

Import from ``pals_agent.worker``: it re-exports every name. The moved code reads the names tests
replace there (``_has_pending_api_candidate``, ``linked_chat_scope``, ``parse_sqs_agent_message``,
``report_latency``, ``worker_queue_url``) and the module logger through ``facade``, at call time.
"""

import importlib
from typing import Any


class _Facade:
    """``pals_agent.worker``, looked up when an attribute is read rather than at import.

    The moved code reads the names that stay on the facade, or that tests replace there, as
    ``_api.<name>``. Resolving the module at that moment keeps the submodules out of an import
    cycle with it, so the facade and any submodule can be imported first, from any thread.
    """

    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        return getattr(importlib.import_module("pals_agent.worker"), name)


facade = _Facade()
