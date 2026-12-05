"""Field declarations of ``SqsProofWorker`` for the type checker of its mixins.

Declarations only (pals#493): under ``TYPE_CHECKING`` they give the mixins the field types and the
two methods that stay in ``pals_agent.worker``; at run time the class is empty.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from pals_agent._worker.constants import VisibilityExtender, WorkerLane
from pals_agent._worker.ports import ProofExplainer, ProofJobApi, StatementPipeline
from pals_agent.explanations import ProofOutputReviewer, ProofSemanticReviewer
from pals_agent.proof_request_worker import ProofRequestProcessor
from pals_agent.recipe_attempt import RecipeAttemptPlannerV1
from pals_agent.recipe_review_dispatch import RecipeReviewDispatcher
from pals_agent.settings import AgentSettings


class _SqsProofWorkerFields:
    """The fields of ``SqsProofWorker`` and the two methods it keeps, for the type checker only."""

    __slots__ = ()

    if TYPE_CHECKING:
        settings: AgentSettings
        api_client: ProofJobApi
        pipeline: StatementPipeline | None
        explainer: ProofExplainer | None
        output_reviewer: ProofOutputReviewer | None
        proof_reviewer: ProofSemanticReviewer | None
        pipeline_factory: Callable[[], StatementPipeline] | None
        recipe_attempt_planner: RecipeAttemptPlannerV1 | None
        recipe_review_dispatcher: RecipeReviewDispatcher | None
        proof_request_processor: ProofRequestProcessor | None
        monotonic: Callable[[], float]
        sleep: Callable[[float], None]
        uuid4_factory: Callable[[], uuid.UUID]
        stop_requested: Callable[[], bool]
        lane: WorkerLane

        def run_once(self, *, on_received: Callable[[], None] | None = None) -> bool: ...

        def _process_proof_job(
            self, proof_job_id: str, *, proof_job: dict[str, Any],
            claim_id: str | None, extend_visibility: VisibilityExtender | None,
        ) -> bool: ...
