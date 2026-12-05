"""Field declarations of ``ProofReuseRuntime`` for the type checker of its mixins.

Declarations only (pals#493): under ``TYPE_CHECKING`` they give the mixins the field types; at run
time the class is empty.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pals_agent._proof_reuse.schemas import ProofReuseCatalog
from pals_agent.openai import OpenAIResponsesClient


class _ProofReuseRuntimeFields:
    """The fields of ``ProofReuseRuntime``, declared for the type checker only."""

    __slots__ = ()

    if TYPE_CHECKING:
        client: OpenAIResponsesClient
        catalog: ProofReuseCatalog
        instantiation_enabled: bool
        grammar_instantiation: bool
        stage0: Any
        general_lane: Any
