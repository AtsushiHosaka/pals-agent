"""Implementation of ``pals_agent.explanations``, split by responsibility (pals#493).

Import from ``pals_agent.explanations``: it re-exports every name, and the names tests replace
(``_parse_json_object``) are looked up on it at call time. Importing it here first keeps a direct
import of a submodule from seeing that module half-initialised.
"""

import pals_agent.explanations  # noqa: F401
