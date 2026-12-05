"""Staged generation: sketch, check and prove with repair.

Moved without change from ``pals_agent/pipeline.py`` (pals#493); ``pals_agent.pipeline`` re-exports
every name.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import asdict, replace
from typing import Any, cast

from pals_agent import step_timing, t2_lane
from pals_agent._pipeline.request_context import _draft_metadata
from pals_agent._pipeline.trace import _emit
from pals_agent._pipeline.types import (
    GeneratorPort,
    RepairableLeanGenerator,
    SketchVerifier,
    StagedLeanGenerator,
    StatusCallback,
    Verifier,
)
from pals_agent.lean_templates import template_proof_for_request, template_proof_for_sketch
from pals_agent.models import (
    Diagnostic,
    GeneratedDraft,
    GeneratedProof,
    GeneratedSketch,
    GenerationFeedback,
    ProofRequest,
    RepairRoute,
    VerificationResult,
)
from pals_agent.sketch_repair import repair_sketch


def _repair_generated(
    generator: GeneratorPort,
    request: ProofRequest,
    feedback: GenerationFeedback,
) -> GeneratedProof | None:
    if not callable(getattr(generator, "repair", None)):
        return None
    return cast(RepairableLeanGenerator, generator).repair(request, feedback)


def _staged_generator(generator: GeneratorPort) -> StagedLeanGenerator | None:
    stage_methods = ("generate_draft", "generate_sketch", "generate_proof")
    if not all(callable(getattr(generator, method, None)) for method in stage_methods):
        return None
    return cast(StagedLeanGenerator, generator)


def _generate_staged_attempt(
    *,
    generator: StagedLeanGenerator,
    request: ProofRequest,
    feedback: GenerationFeedback | None,
    repair_route: RepairRoute,
    diagnostics: list[Diagnostic],
    context: dict[str, Any],
    on_status: StatusCallback | None,
    verifier: Verifier | None,
    sketch_failure_proceeds_to_prove: bool = False,
    sketch_mechanical_repair: bool = False,
    sketch_parallel: int = 1,
    deterministic_templates: bool = False,
    race: Callable[[Callable[[], GeneratedProof]], GeneratedProof] | None = None,
    draft_beside_proof: bool = True,
) -> GeneratedProof:
    draft = feedback.previous_draft if feedback is not None else None
    sketch = feedback.previous_sketch if feedback is not None else None

    direct = getattr(generator, "generate_direct_proof", None)
    if (
        feedback is None
        and callable(direct)
        and t2_lane.no_draft_enabled()
        and not (deterministic_templates and template_proof_for_request(request) is not None)
    ):
        # T2 no-Draft: the proof is written from the request. A routine request never needs a
        # Draft; any other runs it beside the proof and keeps it only to seed a repair.
        # Only where this process compiles: under API reconciliation nothing here learns the
        # compile result, so waiting for a Draft that only a failed attempt would use would put
        # the Draft back on the answer's path. A repair after an API failure writes one then.
        draft_call = (
            None
            if request.routine or not draft_beside_proof
            else t2_lane.BackgroundCall(lambda: generator.generate_draft(request, None))
        )
        _emit(
            on_status,
            "proving",
            diagnostics,
            None,
            None,
            {**context, "dsp_stage": "prove", "t2_no_draft": True, "t2_routine": request.routine},
        )

        direct_proof = cast(Callable[[ProofRequest, None], GeneratedProof], direct)

        def direct_from_request() -> GeneratedProof:
            return direct_proof(request, None)

        proof = race(direct_from_request) if race is not None else direct_from_request()
        verified = t2_lane.peek_memoised(proof.lean_code)
        if draft_call is not None and not (verified is not None and verified.success):
            late_draft = draft_call.value()
            if late_draft is not None and late_draft.text.strip():
                proof = replace(proof, draft=late_draft)
        return proof

    if repair_route == "draft" or draft is None or not draft.text.strip():
        _emit(
            on_status,
            "drafting",
            diagnostics,
            None,
            None,
            {**context, "dsp_stage": "draft", "draft": _draft_metadata(request)},
        )
        draft = generator.generate_draft(request, feedback)
        sketch = None
        if not draft.text.strip():
            return _failed_staged_proof(draft=draft)

    direct = getattr(generator, "generate_direct_proof", None)
    if (
        feedback is None
        and callable(direct)
        and t2_lane.no_sketch_enabled()
        and not (deterministic_templates and template_proof_for_request(request) is not None)
    ):
        # T2: the Sketch stage is skipped; one call writes the whole proof from the Draft.
        _emit(
            on_status,
            "proving",
            diagnostics,
            None,
            None,
            {
                **context,
                "dsp_stage": "prove",
                "t2_no_sketch": True,
                "generated_draft": asdict(draft),
                "model": getattr(generator, "prove_model", None)
                or getattr(generator, "model", None),
            },
        )

        def direct_once() -> GeneratedProof:
            return cast(GeneratedProof, direct(request, draft))

        return race(direct_once) if race is not None else direct_once()

    if (
        repair_route in {"draft", "sketch"}
        or sketch is None
        or not sketch.lean_code.strip()
    ):
        _emit(
            on_status,
            "sketching",
            diagnostics,
            None,
            None,
            {
                **context,
                "dsp_stage": "sketch",
                "generated_draft": asdict(draft),
                "feedback_diagnostics": (
                    [diagnostic.to_api() for diagnostic in feedback.diagnostics]
                    if feedback is not None
                    else []
                ),
            },
        )
        sketch, sketch_verification = _sketch_and_check(
            generator,
            request,
            draft,
            feedback,
            verifier,
            mechanical_repair=sketch_mechanical_repair,
            parallel=sketch_parallel,
        )
        if not sketch.lean_code.strip():
            return _failed_staged_proof(draft=draft, sketch=sketch)
        if feedback is None and deterministic_templates:
            # The Sketch's Lean statement is language independent: when it is exactly the
            # continuity of x², the verified template replaces the prove stage.
            template = template_proof_for_sketch(request, sketch.lean_code)
            if template is not None:
                _emit(
                    on_status,
                    "proving",
                    diagnostics,
                    None,
                    None,
                    {
                        **context,
                        "dsp_stage": "prove",
                        "deterministic_template": template.prover_id,
                        "template_source": "sketch_statement",
                    },
                )
                return GeneratedProof(
                    lean_code=template.lean_code,
                    model=template.prover_id,
                    raw_model_output=f"[template] {template.prover_id}",
                    draft=draft,
                    provider="pals-template",
                )
        if (
            sketch.has_gaps
            and sketch_verification is not None
            and not sketch_verification.success
        ):
            if sketch_failure_proceeds_to_prove:
                feedback = GenerationFeedback(
                    attempt=feedback.attempt if feedback is not None else 0,
                    previous_lean_code=sketch.lean_code,
                    diagnostics=tuple(sketch_verification.diagnostics),
                    repair_route="prove",
                    repair_rationale=(
                        "The Sketch failed its Lean check; correct it while completing "
                        "the proof."
                    ),
                    previous_draft=draft,
                    previous_sketch=sketch,
                )
            else:
                diagnostic_text = "\n".join(
                    _format_diagnostic_for_trace(diagnostic)
                    for diagnostic in sketch_verification.diagnostics
                )
                return _failed_staged_proof(
                    draft=draft,
                    sketch=sketch,
                    error=(
                        "[generation-error] sketch Lean validation failed.\n"
                        f"{diagnostic_text}"
                    ),
                    stage_diagnostics=tuple(sketch_verification.diagnostics),
                )

    _emit(
        on_status,
        "proving",
        diagnostics,
        None,
        sketch.lean_code,
        {
            **context,
            "dsp_stage": "prove",
            "generated_draft": asdict(draft),
            "generated_sketch": asdict(sketch),
            "model": getattr(generator, "prove_model", None)
            or getattr(generator, "model", None),
        },
    )

    def prove_once() -> GeneratedProof:
        return generator.generate_proof(request, draft, sketch, feedback)

    if race is not None and feedback is None:
        return race(prove_once)
    return prove_once()


def _sketch_and_check(
    generator: StagedLeanGenerator,
    request: ProofRequest,
    draft: GeneratedDraft,
    feedback: GenerationFeedback | None,
    verifier: Verifier | None,
    *,
    mechanical_repair: bool,
    parallel: int,
) -> tuple[GeneratedSketch, VerificationResult | None]:
    """One Sketch with its Lean check, or the first usable one of ``parallel`` Sketches."""

    def one() -> tuple[GeneratedSketch, VerificationResult | None]:
        sketch = generator.generate_sketch(request, draft, feedback)
        if not sketch.lean_code.strip():
            return sketch, None
        verification = _verify_sketch(verifier, sketch.lean_code)
        if (
            mechanical_repair
            and sketch.has_gaps
            and verification is not None
            and not verification.success
        ):
            repaired = repair_sketch(
                sketch.lean_code,
                verification,
                lambda code: cast(SketchVerifier, verifier).verify_sketch(code),
            )
            if repaired is not None:
                return replace(sketch, lean_code=repaired.lean_code), repaired.verification
        return sketch, verification

    def usable(result: tuple[GeneratedSketch, VerificationResult | None]) -> bool:
        sketch, verification = result
        return bool(sketch.lean_code.strip()) and (
            not sketch.has_gaps or verification is None or verification.success
        )

    if parallel <= 1:
        return one()
    pool = ThreadPoolExecutor(max_workers=parallel)
    try:
        futures = [pool.submit(copy_context().run, one) for _ in range(parallel)]
        finished: list[tuple[GeneratedSketch, VerificationResult | None]] = []
        for future in as_completed(futures):
            result = future.result()
            if usable(result):
                return result
            finished.append(result)
        return next((r for r in finished if r[0].lean_code.strip()), finished[0])
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _failed_staged_proof(
    *,
    draft: GeneratedDraft,
    sketch: GeneratedSketch | None = None,
    error: str | None = None,
    stage_diagnostics: tuple[Diagnostic, ...] = (),
) -> GeneratedProof:
    failed_stage = sketch if sketch is not None else draft
    return GeneratedProof(
        lean_code="",
        model=failed_stage.model,
        raw_model_output=error or failed_stage.raw_model_output,
        draft=draft,
        sketch=sketch,
        prompt=failed_stage.prompt,
        provider=failed_stage.provider,
        elapsed_ms=failed_stage.elapsed_ms,
        stage_diagnostics=stage_diagnostics,
        reasoning_effort=failed_stage.reasoning_effort,
    )


def _verify_sketch(
    verifier: Verifier | None,
    lean_code: str,
) -> VerificationResult | None:
    if verifier is None:
        return None
    verify_sketch = getattr(verifier, "verify_sketch", None)
    if not callable(verify_sketch):
        return None
    with step_timing.step("lean_sketch_check") as timing:
        result = cast(SketchVerifier, verifier).verify_sketch(lean_code)
        if timing is not None:
            timing.set_lean(result.success, result.diagnostics)
    return result


def _format_diagnostic_for_trace(diagnostic: Diagnostic) -> str:
    location = f" line {diagnostic.line}" if diagnostic.line is not None else ""
    code = f" [{diagnostic.code}]" if diagnostic.code else ""
    return f"{diagnostic.severity}{location}{code}: {diagnostic.message}"
