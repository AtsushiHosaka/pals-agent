"""``ProofPipeline``: its fields, construction and public entry points.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, replace
from typing import Any, Literal, cast

from pals_agent import step_timing, t2_lane
from pals_agent._pipeline.request_context import _request_for_statement
from pals_agent._pipeline.steps import _StepsMixin
from pals_agent._pipeline.types import (
    ApiRepairSeed,
    GeneratorPort,
    ProofFlowRetriever,
    StatusCallback,
    Verifier,
)
from pals_agent._pipeline.validation import _speculative_review_call, validate_generated_lean
from pals_agent.artifacts import ArtifactStore
from pals_agent.draft_catalog import DraftCatalog
from pals_agent.lean_profiles import LibraryProfileNotEnabled, ProfileRoutedVerifier
from pals_agent.lean_templates import template_proof_for_request
from pals_agent.lemma_repair import LemmaAliasTable
from pals_agent.models import (
    DEFAULT_MAX_REPAIR_ATTEMPTS,
    BenchmarkProblem,
    Diagnostic,
    ProofRequest,
    ProofRunResult,
)
from pals_agent.profile_selection import select_library_profile


@dataclass(frozen=True, slots=True)
class ProofPipeline(_StepsMixin):
    generator: GeneratorPort
    verifier: Verifier | None
    artifact_store: ArtifactStore
    draft_catalog: DraftCatalog | None = None
    proof_flow_retriever: ProofFlowRetriever | None = None
    max_repair_attempts: int = DEFAULT_MAX_REPAIR_ATTEMPTS
    verification_mode: Literal["local", "api_reconcile"] = "local"
    natural_draft_retriever: ProofFlowRetriever | None = None
    request_linked_typed_retriever: ProofFlowRetriever | None = None
    # Local mode only. Absent, a request can only be verified by ``verifier`` (the default profile).
    profile_verifiers: ProfileRoutedVerifier | None = None
    # Local mode only, off by default: pick ``library_profile`` from the request text when the
    # caller gave none (``profile_selection.select_library_profile``). A profile that is needed
    # but not served raises ``LibraryProfileNotEnabled``; the default library never stands in.
    route_library_profile: bool = False
    # Opt-in latency shortcuts, both off by default; see pals_agent/proof_fastpaths.py.
    # ``harness_splice`` restores a fixed formal statement the model re-typed with only
    # layout differences instead of paying for a model-driven restart.
    harness_splice: bool = False
    # ``deterministic_repair_route`` skips the route-selection model call when the user
    # fixed the statement, and never restarts the prose Draft for a statement mismatch.
    deterministic_repair_route: bool = False
    # ``sketch_failure_proceeds_to_prove`` keeps a Sketch that fails its Lean check inside
    # the same attempt: Prove receives the Sketch and its diagnostics at once, instead of
    # the attempt failing, consuming a repair, and the next attempt resuming at Prove.
    sketch_failure_proceeds_to_prove: bool = False
    # ``sketch_mechanical_repair`` repairs a Sketch that failed its Lean check without a model:
    # focused imports become ``import Mathlib``, scoped notation gets its ``open``, and failing
    # proof blocks become ``sorry`` gaps (pals_agent/sketch_repair.py). The repaired Sketch is
    # re-checked by Lean before Prove sees it; a failure keeps the existing path.
    sketch_mechanical_repair: bool = False
    # ``sketch_parallel`` > 1 asks for that many Sketches at once and keeps the first one that
    # passes its Lean check (or the first to finish when none does). It costs the extra Sketch
    # tokens and, on the same wall clock, raises the chance that one Sketch is usable.
    sketch_parallel: int = 1
    # ``stop_on_repeated_harness_mismatch`` ends a run whose last two attempts both failed only
    # with ``lean.formal_harness_mismatch``. ``stop_on_repeated_statement_mismatch`` widens the
    # same rule to ``lean.statement_mismatch`` (mixed pairs count) and subsumes the first when
    # both are on. A stop ends the run with the dedicated ``EARLY_STOP_REASON`` and
    # ``EARLY_STOP_DIAGNOSTIC_CODE`` (never ``repair_budget_exhausted``, which means the whole
    # budget was used). Both flags are off by default.
    stop_on_repeated_harness_mismatch: bool = False
    stop_on_repeated_statement_mismatch: bool = False
    # ``observe_repeated_statement_mismatch`` evaluates the widened rule but never stops: it only
    # emits a ``repair_early_stop`` quality event (mode ``observed``) and the run goes on. Joined
    # with the job's final outcome by ``request_hash``, it counts the runs a stop would have
    # wrongly ended (those that still verified). Ignored where a stop flag already fires.
    observe_repeated_statement_mismatch: bool = False
    # Consecutive failing attempts the rule needs. The API hands a resumed worker at most the
    # two previous failures, so 3 is the largest window that works in api_reconcile mode.
    repeated_mismatch_window: int = 2
    # First attempts for requests that exactly match a verified template (the continuity of x²)
    # are rendered without a model call. The result is compiled like any candidate; a failure
    # repairs through the model as usual.
    deterministic_templates: bool = False
    # ``signature_layout_normalisation`` joins a line-leading ``|`` of a theorem conclusion (an
    # absolute value) to the line before it, in every source the model or a repair produces. The
    # deployed verifier's statement audit reads such a bar as a pattern-matching alternative and
    # rejects the whole file. Whitespace only (pals_agent/lean_layout.py); False is the old layout.
    signature_layout_normalisation: bool = True
    # A request-linked first attempt whose wording alone selects such a template does not need the
    # Draft retrieval (three sequential model/API steps) that would only feed a model prompt the
    # template replaces. The template, its compile, the semantic review and the explanation
    # review are unchanged; a request the wording does not select still retrieves.
    template_skips_retrieval: bool = False
    # When Lean reports a name from the lemma-alias table as unknown, the source is patched with
    # the right name and recompiled before any model repair (see pals_agent.lemma_repair). The
    # table defaults to the packaged one.
    lemma_alias_repair: bool = False
    lemma_alias_table: LemmaAliasTable | None = None
    # T2 lane (pals_agent/t2_lane.py; each part has its own default-off environment switch).
    # ``explainer`` is only used by the parallel-explanation switch: an object with the
    # ``LeanProofExplainer.explain`` signature, called beside verification.
    explainer: Any = None
    explanation_language: str = "ja"
    # Used only by PALS_T2_PARALLEL_REVIEW_ENABLED: an object with the
    # ``LeanProofSemanticReviewer.review_proof`` signature.
    reviewer: Any = None
    # Seconds ``_run_request`` waits, after the result is ready, for calls the T2 lane left running
    # (a race loser's model call, an unused Draft). Default 0: the answer must not wait for work
    # nobody uses. The caller then MUST call ``result.background.drain(...)`` after the answer is
    # released and before its usage scope ends; a positive value makes the pipeline wait instead
    # (and delays the answer by up to that long).
    accounting_wait_seconds: float = 0.0
    # Default None: nothing changes.  An object with ``propose(statement, formal_statement=...)``
    # (pals_agent.fast_first_attempt.FastFirstAttempt) that may supply the FIRST candidate source.
    # The source goes through the same preflight and the API's compile as any generated one; when
    # it proposes nothing, or fails the preflight, the first attempt is generated as before.
    fast_first_attempt: Any = None

    def __post_init__(self) -> None:
        t2_lane.validate_flags()  # a malformed T2 switch fails here, not mid-job after spend
        if (
            t2_lane.lean_process_slots() > 0
            and self.verifier is not None
            and not isinstance(self.verifier, t2_lane.SlottedVerifier)
        ):
            # Every compile this pipeline makes (final, Sketch check, lemma repair, race) shares
            # the process-wide cap; a pipeline derived with ``replace`` re-wraps a raw verifier.
            object.__setattr__(self, "verifier", t2_lane.SlottedVerifier(self.verifier))
        if self.request_linked_typed_retriever is not None and self.natural_draft_retriever is None:
            raise ValueError("Request-linked typed retrieval must retain the natural Draft route")
        if (
            type(self.max_repair_attempts) is not int
            or not 1 <= self.max_repair_attempts <= 64
        ):
            raise ValueError("max_repair_attempts must be between 1 and 64")
        if (
            type(self.repeated_mismatch_window) is not int
            or not 2 <= self.repeated_mismatch_window <= 3
        ):
            raise ValueError("repeated_mismatch_window must be 2 or 3")
        if self.verification_mode == "local" and self.verifier is None:
            raise ValueError("local verification requires a verifier")
        if self.verification_mode == "api_reconcile" and self.verifier is not None:
            raise ValueError("API reconciliation mode forbids a worker verifier")

    def for_library_profile(self, name: str | None) -> ProofPipeline:
        """This pipeline bound to the verifier of one library profile.

        ``None`` is this pipeline unchanged. A named profile needs local verification with that
        profile served; otherwise ``LibraryProfileNotEnabled`` is raised and nothing is verified
        against the default library instead.
        """
        if name is None:
            return self
        if self.verification_mode != "local" or self.profile_verifiers is None:
            raise LibraryProfileNotEnabled("this pipeline does not route library profiles")
        return replace(
            self,
            verifier=self.profile_verifiers.verifier_for(name),
            profile_verifiers=None,
            route_library_profile=False,  # already routed: the bound pipeline must not route again
        )

    def run_problem(
        self,
        *,
        problem: BenchmarkProblem,
        proof_job_id: str | None = None,
        on_status: StatusCallback | None = None,
        library_profile: str | None = None,
    ) -> ProofRunResult:
        if library_profile is not None:
            return self.for_library_profile(library_profile).run_problem(
                problem=problem, proof_job_id=proof_job_id, on_status=on_status
            )
        request = self._request_for_statement(problem.prompt, problem_id=problem.id)
        return self._run_request(
            request=request,
            verification_harness=None,
            verification_harness_source=None,
            proof_job_id=proof_job_id,
            run_id=proof_job_id or problem.id,
            problem_id=problem.id,
            on_status=on_status,
        )

    def run_statement(
        self,
        *,
        statement: str,
        formal_statement: str | None = None,
        proof_job_id: str,
        on_status: StatusCallback | None = None,
        api_repair_seed: ApiRepairSeed | None = None,
        prepared_request: ProofRequest | None = None,
        request_linked: bool = False,
        library_profile: str | None = None,
        routine: bool = False,
    ) -> ProofRunResult:
        if (
            library_profile is None
            and self.route_library_profile
            and self.verification_mode == "local"
        ):
            library_profile = select_library_profile(statement)
        if library_profile is not None:
            return self.for_library_profile(library_profile).run_statement(
                statement=statement,
                formal_statement=formal_statement,
                proof_job_id=proof_job_id,
                on_status=on_status,
                api_repair_seed=api_repair_seed,
                prepared_request=prepared_request,
                request_linked=request_linked,
                routine=routine,
            )
        if prepared_request is not None:
            request = prepared_request
        elif request_linked:
            if self.natural_draft_retriever is None:
                from pals_agent.proof_flow_runtime import ProofFlowRetrievalError

                raise ProofFlowRetrievalError("retrieval_unavailable")
            # API repairs already have the durable generated Draft/Sketch/Lean; never
            # re-query a mutable catalog over that compiler failure and its repair seed.
            retriever = (
                (self.request_linked_typed_retriever or self.natural_draft_retriever)
                if api_repair_seed is None else None
            )
            bare: ProofRequest | None = None
            if (
                retriever is not None
                and self.deterministic_templates
                and self.template_skips_retrieval
            ):
                bare = _request_for_statement(
                    statement, formal_statement=formal_statement, proof_flow_retriever=None,
                )
                # The same function decides the first attempt, so a request it accepts here is
                # rendered from the template there whatever retrieval would have returned.
                if template_proof_for_request(bare) is None:
                    bare = None
            request = bare if bare is not None else _request_for_statement(
                statement, formal_statement=formal_statement, proof_flow_retriever=retriever,
            )
        else:
            request = self.prepare_statement(statement=statement, formal_statement=formal_statement)
        if request.prompt != statement.strip() or request.formal_statement != (
            formal_statement.strip() if formal_statement else None
        ):
            raise ValueError("Prepared proof request does not match the submitted statement")
        if routine and not request.routine:
            request = replace(request, routine=True)  # the assessment's routine signal
        return self._run_request(
            request=request,
            verification_harness=request.formal_statement,
            verification_harness_source=request.formal_statement_source,
            proof_job_id=proof_job_id,
            run_id=(
                f"{proof_job_id}.repair-{api_repair_seed.attempt + 1}"
                if api_repair_seed is not None
                else proof_job_id
            ),
            problem_id="custom_statement",
            on_status=on_status,
            api_repair_seed=api_repair_seed,
        )

    def prepare_statement(
        self, *, statement: str, formal_statement: str | None = None
    ) -> ProofRequest:
        """Retrieve once before Recipe selection; model generation consumes this same result."""
        return self._request_for_statement(statement, formal_statement=formal_statement)

    def _run_request(self, **arguments: Any) -> ProofRunResult:
        explain = getattr(self.explainer, "explain", None)
        run_request = cast(ProofRequest, arguments["request"])
        review = _speculative_review_call(self.reviewer, run_request.formal_statement)
        harness = arguments.get("verification_harness")

        def preflight(lean_code: str) -> list[Diagnostic]:
            # The race's candidates are checked exactly as the main loop checks them.
            return validate_generated_lean(
                run_request,
                lean_code,
                verification_harness=harness,
                require_single_target=self.verification_mode == "api_reconcile",
            )

        with (
            step_timing.run_scope(arguments.get("proof_job_id")),
            t2_lane.preflight_scope(preflight),
            t2_lane.t2_run_scope(explain, self.explanation_language, review) as (
                _memo,
                explanation_run,
            ),
        ):
            try:
                result = self._run_request_steps(**arguments)
            except BaseException as exc:
                # Calls this run left running (a race loser, an unused Draft, speculative
                # explanation/review) still bill: discard the speculative ones, wait the bounded
                # time, and hand the caller the rest so it can drain before its usage scope ends.
                review_on_error = t2_lane.current_review_run()
                for speculative_run in (explanation_run, review_on_error):
                    if speculative_run is not None and speculative_run.active:
                        speculative_run.finish(verified=False, statement="", lean_code="")
                background = t2_lane.current_background()
                if background is not None:
                    background.drain(self.accounting_wait_seconds)
                    with contextlib.suppress(Exception):
                        exc.t2_background = background  # type: ignore[attr-defined]
                raise
            review_run = t2_lane.current_review_run()
            explanation = review_handle = None
            for run, setter in ((explanation_run, "explanation"), (review_run, "review")):
                if run is None or not run.active:
                    continue
                handle = run.finish(
                    # A candidate waiting for the API's compile is the one to keep: the worker
                    # adopts the handle only when the API accepts exactly this source.
                    verified=result.verification.success or result.verification_pending,
                    statement=result.prompt,
                    lean_code=result.generated.lean_code,
                )
                if setter == "explanation":
                    explanation = handle
                else:
                    review_handle = handle
            background = t2_lane.current_background()
            if background is not None:
                background.drain(self.accounting_wait_seconds)
            return replace(
                result,
                speculative_explanation=explanation,
                speculative_review=review_handle,
                background=background,
            )

    def _request_for_statement(
        self,
        statement: str,
        *,
        problem_id: str | None = None,
        formal_statement: str | None = None,
    ) -> ProofRequest:
        return _request_for_statement(
            statement,
            problem_id=problem_id,
            formal_statement=formal_statement,
            draft_catalog=self.draft_catalog,
            proof_flow_retriever=self.proof_flow_retriever,
        )
