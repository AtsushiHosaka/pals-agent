"""Recipe inputs of ``ProofReuseRuntime``: semantic, exact, stage 0, general and grammar.

Moved without change from ``pals_agent/proof_reuse.py`` (pals#493); ``pals_agent.proof_reuse`` re-
exports every name.
"""

from __future__ import annotations

import copy
import time
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

from pals_agent._proof_reuse.recipe_first import _RecipeFirstMixin
from pals_agent._proof_reuse.schemas import (
    INSTANCE_REVIEW_MIN_SECONDS,
    MAX_SECONDS,
    ProofReuseError,
    ProofReuseResult,
    RecipeSearch,
)
from pals_agent._proof_reuse.validation import _conversation_history, _request_input
from pals_agent.chat_images import current_chat_images
from pals_agent.model_roles import ModelRole
from pals_agent.recipe_search import validate_recipe_candidates
from pals_agent.recipe_semantic import RecipeBatch, SemanticAttempt, SemanticReuseError
from pals_agent.recipe_semantic import attempt as semantic_attempt
from pals_agent.request_proposition import deterministic_instance_proposal, parse_request
from pals_agent.token_meter import active_token_meter


class _RecipeInputsMixin(_RecipeFirstMixin):
    """Recipe inputs of ``ProofReuseRuntime``."""

    __slots__ = ()

    def semantic_recipe_input(
        self, request: dict[str, Any], *, recipe_batch: RecipeBatch | None,
        claim_id: str | None, deadline: float,
        on_dispatched: Callable[[], None] | None = None,
        on_pending: Callable[[Callable[[], dict[str, Any]]], None] | None = None,
    ) -> SemanticAttempt | None:
        if recipe_batch is None or claim_id is None:
            return None
        try:
            return semantic_attempt(
                self.client, request, claim_id, recipe_batch, deadline=deadline,
                on_dispatched=on_dispatched, on_pending=on_pending,
            )
        except SemanticReuseError as error:
            raise ProofReuseError(error.code) from error

    def exact_recipe_input(
        self, request: dict[str, Any], *, recipe_search: RecipeSearch | None,
        claim_id: str | None, deadline: float | None = None,
    ) -> ProofReuseResult | None:
        """A separate finite input contract, never a fabricated LLM correspondence."""
        from pals_agent.recipe_exact_input import (
            APPLIED,
            QUERY,
            candidate_matches,
            correspondence,
            eligible,
        )

        if recipe_search is None or not eligible(request):
            return None
        deadline = time.monotonic() + MAX_SECONDS if deadline is None else deadline
        if deadline <= time.monotonic():
            raise ProofReuseError("proof_reuse_deadline")
        _request_input(request)
        _conversation_history(request)
        if claim_id is None:
            raise ProofReuseError("proof_reuse_input_invalid")
        try:
            receipt = correspondence(request, claim_id)
            candidates = validate_recipe_candidates(
                recipe_search(QUERY, "ja"), language="ja",
            )
        except ValueError as error:
            raise ProofReuseError("proof_reuse_recipe_invalid") from error
        if deadline <= time.monotonic():
            raise ProofReuseError("proof_reuse_deadline")
        selected = next((item for item in candidates if candidate_matches(item)), None)
        if selected is None:
            # Missing/changed/unavailable registry entry does not authorize reuse.
            return None
        answer = {
            "text": selected["answer"], "evidence_kind": "lean_catalog", "sources": [],
            "lean": {"source": "catalog", **{key: selected[key] for key in (
                "recipe_id", "recipe_revision", "entry_sha256", "answer_sha256", "lean_sha256",
                "compiler_receipt_sha256", "toolchain_sha256",
            )}},
        }
        return ProofReuseResult("answered", None, answer, None, {
            "schema_version": "pals.proof-reuse-assessment.v1",
            "phase": "recipe_exact_input", "lean_route": "catalog_reuse_exact_input",
            "applied_conventions": copy.deepcopy(APPLIED),
            "recipe_exact_input_correspondence": receipt,
        })

    def stage0_input(self, request: dict[str, Any], *, deadline: float) -> ProofReuseResult | None:
        """Lean-automation stage 0 (gated, default off); a miss returns None, nothing is lost."""
        if self.stage0 is None:  # default path: nothing imported, nothing evaluated
            return None
        from pals_agent.stage0 import stage0_enabled

        if (
            not stage0_enabled()
            or request.get("context_turns") or request.get("chat_history")
            or request.get("attachment_ids") or request.get("chat_images")
            or request.get("material_context") or current_chat_images()
            or _conversation_history(request)
        ):
            return None
        statement, language, _ = _request_input(request)
        result = self.stage0.run(
            statement, language, budget_s=max(1.0, min(12.0, deadline - time.monotonic() - 30.0))
        )
        if result.outcome != "answered" or not result.answer_text:
            return None
        answer = {"text": result.answer_text, "evidence_kind": "lean_portfolio", "sources": []}
        return ProofReuseResult("answered", None, answer, None, result.evidence())

    def general_recipe_input(
        self, request: dict[str, Any], *, recipe_search: RecipeSearch | None,
        claim_id: str | None, deadline: float, started: float,
    ) -> ProofReuseResult | None:
        """A request that is a specialisation of a stored GENERAL Recipe, found by real Lean.

        The agent-local lane (zero model calls) only PROPOSES: it compiles ``theorem inst : P :=
        by first | exact G .. | (intros; apply G <;> closers)`` with the plain alternatives and
        names the Recipe whose instance Lean accepted.  Acceptance is the unchanged instantiation
        route: the same fixed wrapper is derived from the sealed bytes, an independent review
        confirms that its statement is the request, and the API re-derives and compiles it with
        its own verifier.  Default off (needs PALS_RECIPE_INSTANTIATION and
        PALS_GENERAL_RECIPE_LANE); every miss returns None and the request continues unchanged.
        """
        if self.general_lane is None:  # default path: nothing imported, nothing evaluated
            return None
        from pals_agent.general_recipe_stage import stage_enabled

        if (
            not stage_enabled() or not self.instantiation_enabled
            or recipe_search is None or claim_id is None
            or request.get("context_turns") or request.get("chat_history")
            or request.get("attachment_ids") or request.get("chat_images")
            or request.get("material_context") or current_chat_images()
            or _conversation_history(request)
        ):
            return None
        # Lean's import + compile, then the 30 s the independent review needs.
        if deadline - time.monotonic() < 40.0:
            return None
        statement, language, _ = _request_input(request)
        parsed = parse_request(statement)
        if parsed is None or not parsed.search_query:
            return None
        request_id, revision = request.get("id"), request.get("revision")
        try:
            if (
                not isinstance(request_id, str) or str(UUID(request_id)) != request_id
                or str(UUID(claim_id)) != claim_id
                or type(revision) is not int or revision < 1
            ):
                return None
            recipes = validate_recipe_candidates(
                recipe_search(parsed.search_query, language), language=language,
            )
        except ValueError:
            return None
        eligible = self._instance_candidates(recipes)
        budget = min(30.0, deadline - time.monotonic() - INSTANCE_REVIEW_MIN_SECONDS)
        if not eligible or budget < 10.0:
            return None
        if (
            self.grammar_instantiation
            and deterministic_instance_proposal(statement, eligible) is not None
        ):
            # The grammar stage already put this request to the independent review (and it did
            # not answer): a rejection is final, the review is never asked a second time.
            return None
        found = self.general_lane.run(
            parsed.proposition, eligible, language, budget_s=budget, bound=False,
        )
        if found.outcome != "answered" or found.chosen is None:
            return None
        chosen = found.chosen
        proposal = {
            "proposed": {
                "instance_recipe_id": chosen["recipe_id"],
                "instance_recipe_revision": chosen["recipe_revision"],
                "bindings": [],
                "requested_proposition": parsed.proposition,
                "rationale": "General-Recipe lane: Lean unified the request with the Recipe.",
            },
            "chosen": chosen, "proposal_id": str(uuid4()), "shown": [],
        }
        meter = active_token_meter()
        qa_role = "token_answer_qa" if meter is not None else str(ModelRole.PROOF_REVIEW)
        evidence: dict[str, Any] = {
            "schema_version": "pals.proof-reuse-assessment.v1",
            "phase": "general_recipe_instantiation",
            "grammar": {"function": parsed.function_id, "property": parsed.property_id,
                        "slots": dict(parsed.slots)},
            "general_recipe_lane": found.evidence(),
        }
        context = {"original_statement": statement, "clarifications": [],
                   "output_language": language}
        return self._recipe_instantiation(
            request, context, {"statement": statement}, proposal, evidence,
            request_id=request_id, claim_id=claim_id, revision=revision,
            deadline=deadline, started=started, qa_role=qa_role, meter=meter,
        )

    def grammar_recipe_input(
        self, request: dict[str, Any], *, recipe_search: RecipeSearch | None,
        claim_id: str | None, deadline: float, started: float,
    ) -> ProofReuseResult | None:
        """Specialize a stored universal Recipe for a request the vocabulary covers completely.

        No model proposes anything here: the Lean proposition comes from the vocabulary table, the
        Recipe from the deterministic search words of that table, the arguments from a syntactic
        match that Lean's elaborator re-checks. The independent review of the derived instance and
        the API's re-derivation and compile are unchanged. Every miss returns None (the request
        then takes the established route); this stage never fails a request.
        """
        if (
            not self.instantiation_enabled or not self.grammar_instantiation
            or recipe_search is None or claim_id is None
            or request.get("context_turns") or request.get("chat_history")
            or request.get("attachment_ids") or request.get("chat_images")
            or request.get("material_context") or current_chat_images()
            or _conversation_history(request)
        ):
            return None
        statement, language, _ = _request_input(request)
        parsed = parse_request(statement)
        if parsed is None or not parsed.search_query:
            return None
        request_id, revision = request.get("id"), request.get("revision")
        try:
            if (
                not isinstance(request_id, str) or str(UUID(request_id)) != request_id
                or str(UUID(claim_id)) != claim_id
                or type(revision) is not int or revision < 1
            ):
                return None
            recipes = validate_recipe_candidates(
                recipe_search(parsed.search_query, language), language=language,
            )
        except ValueError:
            return None
        eligible = self._instance_candidates(recipes)
        direct = deterministic_instance_proposal(statement, eligible)
        if direct is None or deadline - time.monotonic() <= INSTANCE_REVIEW_MIN_SECONDS:
            return None
        chosen = direct.pop("chosen")
        proposal = {"proposed": direct, "chosen": chosen, "proposal_id": str(uuid4()),
                    "shown": []}
        meter = active_token_meter()
        qa_role = "token_answer_qa" if meter is not None else str(ModelRole.PROOF_REVIEW)
        evidence: dict[str, Any] = {
            "schema_version": "pals.proof-reuse-assessment.v1",
            "phase": "recipe_grammar_instantiation",
            "grammar": {"function": parsed.function_id, "property": parsed.property_id,
                        "slots": dict(parsed.slots)},
        }
        context = {"original_statement": statement, "clarifications": [],
                   "output_language": language}
        return self._recipe_instantiation(
            request, context, {"statement": statement}, proposal, evidence,
            request_id=request_id, claim_id=claim_id, revision=revision,
            deadline=deadline, started=started, qa_role=qa_role, meter=meter,
        )
