"""Implementation of ``pals_agent.pipeline``, split by responsibility (pals#493).

Import from ``pals_agent.pipeline``: it re-exports every name. The module logger stays there, so
the logger name ``pals_agent.pipeline`` is unchanged; the moved code reads it as ``_api._logger``.
Importing it here first keeps a direct import of a submodule from seeing it half-initialised.
"""

import pals_agent.pipeline  # noqa: F401
