# The prompt text lives in ``pals_agent._generator``; every name it defines is re-exported here.
# The generator, its parsers and the output checks stay here.
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from pals_agent import lean_stream
from pals_agent._generator.blocks import (  # noqa: F401
    _catalog_block,
    _diagnostics_for_prompt,
    _draft_block,
    _format_diagnostic_for_prompt,
    _lean_block,
    _plain_block,
    _previous_sketch_block,
    _problem_section,
    _prompt_list,
    _repair_rationale_block,
)
from pals_agent._generator.flags import (  # noqa: F401
    CONDITIONAL_GUIDANCE_ENV,
    DRAFT_STRUCTURED_FIELDS_ENV,
    FULL_MATHLIB_IMPORT_ENV,
    PROMPT_STATIC_PREFIX_ENV,
    _flag,
    conditional_guidance_enabled,
    draft_structured_fields_enabled,
    full_mathlib_import_enabled,
    static_prefix_enabled,
)
from pals_agent._generator.guidance import (  # noqa: F401
    _ALGEBRA_CUES,
    _ARITHMETIC_EXPRESSION,
    _SCALAR_CUES,
    _draft_guidance,
    _formal_statement_guidance,
    _generated_target_name,
    _guidance_cue_text,
    _guidance_slots,
    _lean_import_guidance,
    _lean_reliability_guidance,
    _lean_scalar_guidance,
    _learner_algebra_guidance,
    _matrix_literal_guidance,
    _real_power_exponent,
    _related_context_guidance,
    _scheme_block,
    _target_declaration_guidance,
    needs_algebra_guidance,
    needs_scalar_guidance,
)
from pals_agent._generator.prompts import (  # noqa: F401
    _DRAFT_FIELDS_INSTRUCTION,
    _direct_prove_prompt_for,
    _draft_prompt_for,
    _patch_prompt_for,
    _prompt_for,
    _prove_prompt_for,
    _repair_instruction_prompt_for,
    _repair_route_prompt_for,
    _sketch_prompt_for,
)
from pals_agent._generator.repair_guidance import (  # noqa: F401
    _repair_guidance,
    _repair_location_guidance,
    _unknown_identifiers,
)
from pals_agent.failure_brief import sanitised_failure_brief
from pals_agent.lean_stream import partial_lean_code
from pals_agent.linked_chat import selected_generation_model, selected_generation_reasoning_effort
from pals_agent.mlx import MlxError
from pals_agent.model_roles import RELEASE_MODEL, ModelRole, fixed_model_default
from pals_agent.models import (
    DraftFields,
    GeneratedDraft,
    GeneratedProof,
    GeneratedSketch,
    GenerationFeedback,
    ProofRequest,
    RepairRoute,
    RepairRouteAttemptEvidence,
    RepairRouteDecision,
    RepairRouteSelectionError,
)
from pals_agent.ollama import OllamaClient, OllamaError
from pals_agent.openai import OpenAIError, OpenAIResponsesClient
from pals_agent.patch_repair import apply_patch
from pals_agent.prompt_safety import inspect_output, isolation_enabled, record_output_inspection
from pals_agent.proof_reuse_usage import model_role
from pals_agent.sketch_repair import normalize_header
from pals_agent.statement_template import TEMPLATE_INSTRUCTION, assemble
from pals_agent.t2_lane import (
    HETERO_EFFORTS,
    candidate_variant,
    variant_effort,
    variant_instruction,
)

_LEAN_BLOCK_RE = re.compile(r"```(?:lean4?|Lean)?\s*(.*?)```", re.DOTALL)

_MAX_REPAIR_INSTRUCTION_BYTES = 8_192
_ROUTE_TIMEOUT_SECONDS = 15.0


class TextGenerationClient(Protocol):
    def generate(self, *, model: str, prompt: str) -> str: ...


class RepairInstructionError(RuntimeError):
    """A repair-role response could not be parsed as the required typed input."""


@dataclass(frozen=True, slots=True)
class RepairInstruction:
    instruction: str
    raw_model_output: str


@dataclass(frozen=True, slots=True)
class HybridLeanGenerator:
    model: str
    provider: str = "ollama"
    client: TextGenerationClient | None = None
    ollama: OllamaClient | None = None
    openai: OpenAIResponsesClient | None = None
    prove_model: str | None = None
    prove_provider: str | None = None
    prove_client: TextGenerationClient | None = None
    use_release_role_bindings: bool = False
    # Opt-in: the model writes only the proof body; the fixed statement is inserted verbatim.
    fixed_statement_template: bool = False

    def generate(self, request: ProofRequest) -> GeneratedProof:
        return self._generate_staged(request=request, feedback=None, start_stage="draft")

    def repair(self, request: ProofRequest, feedback: GenerationFeedback) -> GeneratedProof:
        try:
            repair_instruction = self._generate_repair_instruction(request, feedback)
        except RepairInstructionError as exc:
            return self._failed_proof(
                f"[generation-error] repair stage returned invalid typed output: {exc}",
                draft=feedback.previous_draft,
                sketch=feedback.previous_sketch,
            )
        except (OllamaError, OpenAIError, MlxError) as exc:
            return self._failed_proof(
                _provider_error_output(self.provider, "repair generation", exc),
                draft=feedback.previous_draft,
                sketch=feedback.previous_sketch,
            )

        feedback = replace(
            feedback,
            repair_rationale=repair_instruction.instruction,
        )
        start_stage: RepairRoute = feedback.repair_route
        if feedback.previous_draft is None:
            start_stage = "draft"
        elif (
            start_stage == "prove"
            and (
                feedback.previous_sketch is None
                or not feedback.previous_sketch.lean_code.strip()
            )
        ):
            start_stage = "sketch"

        return self._generate_staged(
            request=request,
            feedback=feedback,
            start_stage=start_stage,
        )

    def _generate_repair_instruction(
        self,
        request: ProofRequest,
        feedback: GenerationFeedback,
    ) -> RepairInstruction:
        client, model, _provider, _effort = self._stage_endpoint(ModelRole.REPAIR)
        if client is None:
            raise RepairInstructionError("repair client is not configured")
        with model_role(ModelRole.REPAIR):
            raw_model_output = client.generate(
                model=model,
                prompt=_repair_instruction_prompt_for(request, feedback),
            )
        instruction = parse_repair_instruction(raw_model_output)
        if rejection := _output_rejection(
            ModelRole.REPAIR, instruction.instruction, kind="prose"
        ):
            raise RepairInstructionError(
                f"repair instruction rejected by prompt safety ({rejection})"
            )
        return instruction

    def select_repair_route(
        self,
        request: ProofRequest,
        feedback: GenerationFeedback,
    ) -> RepairRouteDecision:
        client, model, provider, effort = self._stage_endpoint(ModelRole.ROUTE)
        prompt = _repair_route_prompt_for(request, feedback)
        if client is None:
            raise RepairRouteSelectionError(
                f"{self.provider} client is not configured for DSP repair route selection.",
                prompt=prompt,
                model=model,
                provider=provider,
            )

        last_error: Exception | None = None
        attempt_outputs: list[str] = []
        selector_attempts: list[RepairRouteAttemptEvidence] = []
        started_at = time.monotonic()
        current_prompt = prompt
        for attempt in range(1, 4):
            try:
                with model_role(ModelRole.ROUTE):
                    # A short classification: do not wait for the client's generation timeout.
                    # Other clients (MLX, local Ollama) keep their own.
                    raw_model_output = (
                        client.generate(
                            model=model, prompt=current_prompt,
                            timeout_seconds=_ROUTE_TIMEOUT_SECONDS,
                        )
                        if isinstance(client, OpenAIResponsesClient)
                        else client.generate(model=model, prompt=current_prompt)
                    )
                attempt_outputs.append(raw_model_output)
                parsed = parse_repair_route_decision(raw_model_output)
                selector_attempts.append(
                    RepairRouteAttemptEvidence(
                        attempt=attempt,
                        outcome="selected",
                        diagnostic_code=None,
                        route=parsed.route,
                    )
                )
                return RepairRouteDecision(
                    route=parsed.route,
                    rationale=parsed.rationale,
                    raw_model_output=parsed.raw_model_output,
                    prompt=current_prompt,
                    model=model,
                    provider=provider,
                    elapsed_ms=_elapsed_ms(started_at),
                    attempt_outputs=tuple(attempt_outputs),
                    selector_attempts=tuple(selector_attempts),
                    reasoning_effort=effort,
                )
            except (OllamaError, OpenAIError, MlxError) as exc:
                last_error = exc
                attempt_outputs.append(f"[{provider}-transport-error]")
                selector_attempts.append(
                    RepairRouteAttemptEvidence(
                        attempt=attempt,
                        outcome="transport_error",
                        diagnostic_code="pals.repair_route_transport_error",
                        route=None,
                    )
                )
                if kind := _failure_kind(exc):
                    raise RepairRouteSelectionError(
                        f"{provider} failed during DSP repair route selection.",
                        prompt=current_prompt,
                        model=model,
                        provider=provider,
                        elapsed_ms=_elapsed_ms(started_at),
                        attempt_outputs=tuple(attempt_outputs),
                        selector_attempts=tuple(selector_attempts),
                        provider_failure=kind,
                    ) from exc
                if attempt < 3:
                    time.sleep(float(attempt))
            except RepairRouteSelectionError as exc:
                last_error = exc
                selector_attempts.append(
                    RepairRouteAttemptEvidence(
                        attempt=attempt,
                        outcome="invalid_response",
                        diagnostic_code="pals.repair_route_invalid_response",
                        route=None,
                    )
                )
                if attempt < 3:
                    current_prompt = (
                        f"{prompt}\n\n"
                        f"The previous route response was invalid: {exc}\n"
                        "Return corrected strict JSON only with exactly the keys "
                        '`route` and `rationale`; route must be `draft`, `sketch`, '
                        "or `prove`."
                    )

        raise RepairRouteSelectionError(
            f"{provider} DSP repair route selection failed after 3 attempts.",
            prompt=current_prompt,
            model=model,
            provider=provider,
            elapsed_ms=_elapsed_ms(started_at),
            attempt_outputs=tuple(attempt_outputs),
            selector_attempts=tuple(selector_attempts),
        ) from last_error

    def _generate_staged(
        self,
        *,
        request: ProofRequest,
        feedback: GenerationFeedback | None,
        start_stage: RepairRoute,
    ) -> GeneratedProof:
        draft = feedback.previous_draft if feedback is not None else None
        sketch = feedback.previous_sketch if feedback is not None else None

        if start_stage == "draft":
            draft = self.generate_draft(request, feedback)
            sketch = None
            if not draft.text:
                return self._failed_proof(draft.raw_model_output, draft=draft)

        if start_stage in {"draft", "sketch"}:
            if draft is None:
                draft = self.generate_draft(request, feedback)
                if not draft.text:
                    return self._failed_proof(draft.raw_model_output, draft=draft)
            sketch = self.generate_sketch(request, draft, feedback)
            if not sketch.lean_code:
                return self._failed_proof(
                    sketch.raw_model_output,
                    draft=draft,
                    sketch=sketch,
                )

        if draft is None:
            draft = self.generate_draft(request, feedback)
            if not draft.text:
                return self._failed_proof(draft.raw_model_output, draft=draft)
        if sketch is None:
            sketch = self.generate_sketch(request, draft, feedback)
            if not sketch.lean_code:
                return self._failed_proof(
                    sketch.raw_model_output,
                    draft=draft,
                    sketch=sketch,
                )

        return self.generate_proof(request, draft, sketch, feedback)

    def generate_draft(
        self,
        request: ProofRequest,
        feedback: GenerationFeedback | None = None,
    ) -> GeneratedDraft:
        client, model, provider, effort = self._stage_endpoint(ModelRole.DRAFT)
        if client is None:
            error = f"[generation-error] {provider} client is not configured for draft stage."
            return GeneratedDraft(
                text="",
                model=model,
                raw_model_output=error,
                provider=provider,
                reasoning_effort=effort,
            )

        prompt = _draft_prompt_for(request, feedback=feedback)
        started_at = time.monotonic()
        try:
            with model_role(ModelRole.DRAFT):
                raw_model_output = client.generate(model=model, prompt=prompt)
        except (OllamaError, OpenAIError, MlxError) as exc:
            return GeneratedDraft(
                text="",
                model=model,
                raw_model_output=_provider_error_output(provider, "draft generation", exc),
                prompt=prompt,
                provider=provider,
                reasoning_effort=effort,
                elapsed_ms=_elapsed_ms(started_at),
            )

        text = raw_model_output.strip()
        if not text:
            raw_model_output = (
                f"[generation-error] draft stage returned empty output from {provider}."
            )
        elif rejection := _output_rejection(ModelRole.DRAFT, text, kind="prose"):
            text = ""
            raw_model_output = (
                f"[generation-error] draft output rejected by prompt safety ({rejection})."
            )
        return GeneratedDraft(
            text=text,
            model=model,
            raw_model_output=raw_model_output,
            prompt=prompt,
            provider=provider,
            reasoning_effort=effort,
            elapsed_ms=_elapsed_ms(started_at),
            fields=parse_draft_fields(text) if text and draft_structured_fields_enabled() else None,
        )

    def generate_sketch(
        self,
        request: ProofRequest,
        draft: GeneratedDraft,
        feedback: GenerationFeedback | None = None,
    ) -> GeneratedSketch:
        client, model, provider, effort = self._stage_endpoint(ModelRole.SKETCH)
        if client is None:
            error = f"[generation-error] {provider} client is not configured for sketch stage."
            return GeneratedSketch(
                lean_code="",
                model=model,
                raw_model_output=error,
                provider=provider,
                reasoning_effort=effort,
            )

        prompt = _sketch_prompt_for(request, draft, feedback=feedback)
        template = self.fixed_statement_template and bool(request.formal_statement)
        if template:
            prompt += TEMPLATE_INSTRUCTION
        started_at = time.monotonic()
        try:
            with model_role(ModelRole.SKETCH):
                raw_model_output = client.generate(model=model, prompt=prompt)
        except (OllamaError, OpenAIError, MlxError) as exc:
            return GeneratedSketch(
                lean_code="",
                model=model,
                raw_model_output=_provider_error_output(provider, "sketch generation", exc),
                prompt=prompt,
                provider=provider,
                reasoning_effort=effort,
                elapsed_ms=_elapsed_ms(started_at),
            )

        lean_code = _with_full_mathlib_import(extract_lean_code(raw_model_output) or "")
        if template and lean_code:
            lean_code = assemble(lean_code, str(request.formal_statement))
        if lean_code and (
            rejection := _output_rejection(
                ModelRole.SKETCH,
                raw_model_output,
                kind="prose",
                lean_code=lean_code,
                allow_sorry=True,
            )
        ):
            return GeneratedSketch(
                lean_code="",
                model=model,
                raw_model_output=(
                    f"[generation-error] sketch output rejected by prompt safety ({rejection})."
                ),
                prompt=prompt,
                provider=provider,
                reasoning_effort=effort,
                elapsed_ms=_elapsed_ms(started_at),
            )
        if not lean_code:
            error = f"[generation-error] sketch stage did not return Lean code from {provider}."
            return GeneratedSketch(
                lean_code="",
                model=model,
                raw_model_output=_generation_error_with_raw_output(
                    error,
                    raw_model_output,
                ),
                prompt=prompt,
                provider=provider,
                reasoning_effort=effort,
                elapsed_ms=_elapsed_ms(started_at),
            )
        return GeneratedSketch(
            lean_code=lean_code,
            model=model,
            raw_model_output=raw_model_output,
            has_gaps=_has_sorry_gap(lean_code),
            prompt=prompt,
            provider=provider,
            reasoning_effort=effort,
            elapsed_ms=_elapsed_ms(started_at),
        )

    def generate_proof(
        self,
        request: ProofRequest,
        draft: GeneratedDraft,
        sketch: GeneratedSketch,
        feedback: GenerationFeedback | None = None,
    ) -> GeneratedProof:
        return self._prove(
            request,
            draft,
            sketch,
            lambda: _prove_prompt_for(request, draft, sketch, feedback=feedback),
        )

    def generate_direct_proof(
        self,
        request: ProofRequest,
        draft: GeneratedDraft | None,
    ) -> GeneratedProof:
        """T2 no-Sketch lane: the full proof in one call from the Draft (no Sketch exists)."""
        with lean_stream.lean_call(lambda text: self._streamed_lean(request, text)):
            return self._prove(
                request, draft, None, lambda: _direct_prove_prompt_for(request, draft)
            )

    def _streamed_lean(self, request: ProofRequest, text: str) -> str:
        """The unfinished answer as the Lean to show, laid out and screened like a final one."""
        lean_code = partial_lean_code(text)
        if not lean_code:
            return ""
        lean_code = _with_full_mathlib_import(lean_code)
        if self.fixed_statement_template and request.formal_statement:
            lean_code = assemble(lean_code, str(request.formal_statement))
        blocked = isolation_enabled() and (
            inspect_output(text, kind="prose").blocking_codes
            or inspect_output(lean_code, kind="lean", allow_sorry=True).blocking_codes
        )
        return "" if blocked else lean_code

    def generate_patch(
        self,
        request: ProofRequest,
        feedback: GenerationFeedback,
    ) -> GeneratedProof | None:
        """T2 patch repair: a minimal edit of the failed source, from a sanitised failure summary.

        ``None`` means the lane does not apply (nothing to patch, no client, a call error, or a
        patch that is malformed or rejected by the output checks); the caller then uses the full
        repair path, so a failed patch never costs a repair attempt.
        """
        client, model, provider, effort = self._stage_endpoint(ModelRole.PROVE)
        previous = feedback.previous_lean_code
        if client is None or not previous.strip():
            return None
        # One string for everything that names a line: the diagnostics (Lean numbered the exact
        # source it compiled), the listing the model sees, and the patch application.
        brief = sanitised_failure_brief(previous, feedback.diagnostics)
        prompt = _patch_prompt_for(request, previous, brief, attempt=feedback.attempt)
        started_at = time.monotonic()
        try:
            with model_role(ModelRole.PROVE):
                raw_model_output = client.generate(model=model, prompt=prompt)
        except (OllamaError, OpenAIError, MlxError):
            return None
        patched = apply_patch(previous, raw_model_output)
        if patched is None or not patched.strip() or patched.strip() == previous.strip():
            return None
        patched = _with_full_mathlib_import(patched)
        if self.fixed_statement_template and request.formal_statement:
            patched = assemble(patched, str(request.formal_statement))
        if _output_rejection(
            ModelRole.PROVE, raw_model_output, kind="prose", lean_code=patched
        ) or re.search(r"\b(?:sorry|admit)\b", _lean_code_only(patched)):
            return None
        return GeneratedProof(
            lean_code=patched,
            model=model,
            raw_model_output=raw_model_output,
            draft=feedback.previous_draft,
            sketch=feedback.previous_sketch,
            prompt=prompt,
            provider=provider,
            reasoning_effort=effort,
            elapsed_ms=_elapsed_ms(started_at),
        )

    def _prove(
        self,
        request: ProofRequest,
        draft: GeneratedDraft | None,
        sketch: GeneratedSketch | None,
        build_prompt: Callable[[], str],
    ) -> GeneratedProof:
        client, model, provider, effort = self._stage_endpoint(ModelRole.PROVE)
        if client is None:
            return self._failed_proof(
                f"[generation-error] {provider} client is not configured for prove stage.",
                draft=draft,
                sketch=sketch,
                model=model,
                provider=provider,
                reasoning_effort=effort,
            )

        prompt = build_prompt()
        if variant := variant_instruction():
            prompt += f"\n{variant}\n"
        template = self.fixed_statement_template and bool(request.formal_statement)
        if template:
            prompt += TEMPLATE_INSTRUCTION
        started_at = time.monotonic()
        try:
            with model_role(ModelRole.PROVE):
                raw_model_output = client.generate(model=model, prompt=prompt)
        except (OllamaError, OpenAIError, MlxError) as exc:
            return self._failed_proof(
                _provider_error_output(provider, "prove generation", exc),
                draft=draft,
                sketch=sketch,
                model=model,
                prompt=prompt,
                provider=provider,
                reasoning_effort=effort,
                elapsed_ms=_elapsed_ms(started_at),
            )

        lean_code = _with_full_mathlib_import(extract_lean_code(raw_model_output) or "")
        if template and lean_code:
            lean_code = assemble(lean_code, str(request.formal_statement))
        if lean_code and (
            rejection := _output_rejection(
                ModelRole.PROVE, raw_model_output, kind="prose", lean_code=lean_code
            )
        ):
            lean_code = ""
            raw_model_output = (
                f"[generation-error] prove output rejected by prompt safety ({rejection})."
            )
        elif not lean_code:
            raw_model_output = _generation_error_with_raw_output(
                f"[generation-error] prove stage did not return Lean code from {provider}.",
                raw_model_output,
            )
        elif re.search(r"\b(?:sorry|admit)\b", _lean_code_only(lean_code)):
            lean_code = ""
            raw_model_output = _generation_error_with_raw_output(
                f"[generation-error] prove stage left sorry or admit in Lean code from {provider}.",
                raw_model_output,
            )

        return GeneratedProof(
            lean_code=lean_code,
            model=model,
            raw_model_output=raw_model_output,
            draft=draft,
            sketch=sketch,
            prompt=prompt,
            provider=provider,
            reasoning_effort=effort,
            elapsed_ms=_elapsed_ms(started_at),
        )

    def _failed_proof(
        self,
        error: str,
        *,
        draft: GeneratedDraft | None = None,
        sketch: GeneratedSketch | None = None,
        model: str | None = None,
        prompt: str = "",
        provider: str = "",
        elapsed_ms: int = 0,
        reasoning_effort: str | None = None,
    ) -> GeneratedProof:
        failed_stage = sketch or draft
        return GeneratedProof(
            lean_code="",
            model=model or (
                failed_stage.model if failed_stage is not None
                else selected_generation_model(self.prove_model or self.model)
            ),
            raw_model_output=error,
            draft=draft,
            sketch=sketch,
            prompt=prompt,
            provider=provider or (failed_stage.provider if failed_stage is not None else ""),
            elapsed_ms=elapsed_ms,
            reasoning_effort=reasoning_effort or (
                failed_stage.reasoning_effort if failed_stage is not None else None
            ),
        )

    def _default_endpoint(
        self, *, selected: bool = True
    ) -> tuple[TextGenerationClient | None, str, str]:
        model = selected_generation_model(self.model) if selected else self.model
        return self.client or self.openai or self.ollama, model, self.provider

    def _prove_endpoint(self) -> tuple[TextGenerationClient | None, str, str]:
        client = self.prove_client or self.client or self.openai or self.ollama
        model = selected_generation_model(self.prove_model or self.model)
        provider = self.prove_provider or self.provider
        return client, model, provider

    def hetero_prove_efforts(self) -> tuple[str | None, ...]:
        """The reasoning effort each heterogeneous-race candidate would really run with.

        Resolved through the same binding as the call itself, so a request's fixed effort, the
        release model's own effort, or a generator without role bindings show up as equal values.
        """
        efforts: list[str | None] = []
        for index in range(len(HETERO_EFFORTS)):
            with candidate_variant(index):
                efforts.append(self._stage_endpoint(ModelRole.PROVE)[3])
        return tuple(efforts)

    def _stage_endpoint(
        self, role: ModelRole
    ) -> tuple[TextGenerationClient | None, str, str, str | None]:
        if role == ModelRole.PROVE:
            client, model, provider = self._prove_endpoint()
        else:
            client, model, provider = self._default_endpoint(selected=role != ModelRole.ROUTE)
        selected_effort = (
            selected_generation_reasoning_effort(None) if role != ModelRole.ROUTE else None
        )
        if not self.use_release_role_bindings:
            if selected_effort is None:
                return client, model, provider, None
            if not isinstance(client, OpenAIResponsesClient):
                raise ValueError("Selected reasoning requires an OpenAI generation client")
            return (
                replace(client, reasoning_effort=selected_effort), model, provider, selected_effort
            )
        # An explicit request choice is fixed for its entire lifetime. Retry count
        # and compiler errors never select another model or raise the effort.
        binding = fixed_model_default(role)
        if role == ModelRole.ROUTE:
            model = binding.model
        effort = "low" if model == RELEASE_MODEL else binding.reasoning_effort
        if isinstance(client, OpenAIResponsesClient):
            # A constructed benchmark/client can pin another effort once for the
            # whole run. It never changes in response to failures or retry count.
            if role != ModelRole.ROUTE and model != RELEASE_MODEL:
                effort = client.reasoning_effort or effort
            # T2 heterogeneous race: this candidate's own effort (never over a request's choice).
            race_effort = variant_effort() if role == ModelRole.PROVE else None
            if race_effort is not None and model != RELEASE_MODEL:
                effort = race_effort
            effort = selected_effort or effort
            client = replace(client, reasoning_effort=effort)
        elif selected_effort is not None:
            raise ValueError("Selected reasoning requires an OpenAI generation client")
        return client, model, binding.provider, effort


def _with_full_mathlib_import(lean_code: str) -> str:
    """Under PALS_PROMPT_FULL_MATHLIB_IMPORT_ENABLED, the header is exactly `import Mathlib`.

    Reuses sketch_repair.normalize_header (the same rewrite the opt-in mechanical Sketch
    repair applies after a failure): a model that still picks its own imports is corrected
    before Lean runs. Without the flag the code is returned unchanged.
    """
    if not lean_code or not full_mathlib_import_enabled():
        return lean_code
    return normalize_header(lean_code) or lean_code


_FIELD_FINAL = re.compile(r"^[ \t]*FINAL_ANSWER:[ \t]*(.*?)[ \t]*$", re.MULTILINE)

_FIELD_HARD = re.compile(r"^[ \t]*HARD_STEPS:[ \t]*(.*?)[ \t]*$", re.MULTILINE)


def parse_draft_fields(text: str) -> DraftFields | None:
    """Read the trailing FINAL_ANSWER / HARD_STEPS fields; None when absent or malformed.

    Strict: both fields exactly once, FINAL_ANSWER before HARD_STEPS, a non-empty single-line
    answer, and at most 3 non-empty step lines after HARD_STEPS (a `- ` bullet marker is
    optional; "none" means no step), with nothing else after them. Anything else is None, which
    is the same as not asking for the fields.
    """
    finals = list(_FIELD_FINAL.finditer(text))
    hards = list(_FIELD_HARD.finditer(text))
    if len(finals) != 1 or len(hards) != 1 or finals[0].start() > hards[0].start():
        return None
    answer = finals[0].group(1).strip()
    between = text[finals[0].end() : hards[0].start()].strip()
    if not answer or between:
        return None
    raw_steps = [hards[0].group(1), *text[hards[0].end() :].split("\n")]
    steps: list[str] = []
    for raw in raw_steps:
        step = raw.strip()
        if not step:
            continue
        step = step.removeprefix("- ").removeprefix("-").strip()
        if not step:
            return None
        steps.append(step)
    if len(steps) == 1 and steps[0].lower() == "none":
        steps = []
    if len(steps) > 3:
        return None
    return DraftFields(final_answer=answer, hard_steps=tuple(steps))


def extract_lean_code(text: str) -> str | None:
    match = _LEAN_BLOCK_RE.search(text)
    if match:
        return match.group(1).strip()

    stripped = text.strip()
    if (
        stripped.startswith("import ")
        or stripped.startswith("theorem ")
        or stripped.startswith("example ")
    ):
        return stripped
    return None


def _has_sorry_gap(lean_code: str) -> bool:
    return re.search(r"\bsorry\b", _lean_code_only(lean_code)) is not None


def _generation_error_with_raw_output(error: str, raw_model_output: str) -> str:
    return f"{error}\n\n[raw-model-output]\n{raw_model_output}"


def _failure_kind(exc: Exception) -> str | None:
    return exc.failure_kind if isinstance(exc, OpenAIError) else None


def _provider_error_output(provider: str, action: str, exc: Exception) -> str:
    """The `[provider-error]` text of a failed call; the pipeline reads the closed tag."""
    kind = _failure_kind(exc)
    tag = f"[provider-failure:{kind}] " if kind else ""
    return f"[{provider}-error] {tag}{action} failed: {exc}"


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


def _lean_code_only(lean_code: str) -> str:
    """Remove comments and strings before checking for a proof-hole token."""
    code: list[str] = []
    index = 0
    length = len(lean_code)
    while index < length:
        if lean_code.startswith("--", index):
            newline = lean_code.find("\n", index + 2)
            if newline == -1:
                break
            code.append("\n")
            index = newline + 1
            continue

        if lean_code.startswith("/-", index):
            depth = 1
            index += 2
            while index < length and depth:
                if lean_code.startswith("/-", index):
                    depth += 1
                    index += 2
                elif lean_code.startswith("-/", index):
                    depth -= 1
                    index += 2
                else:
                    if lean_code[index] == "\n":
                        code.append("\n")
                    index += 1
            continue

        if lean_code[index] == '"':
            index += 1
            while index < length:
                if lean_code[index] == "\\":
                    index += 2
                elif lean_code[index] == '"':
                    index += 1
                    break
                else:
                    if lean_code[index] == "\n":
                        code.append("\n")
                    index += 1
            continue

        code.append(lean_code[index])
        index += 1
    return "".join(code)


def parse_repair_route_decision(text: str) -> RepairRouteDecision:
    stripped = text.strip()
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise RepairRouteSelectionError(
            "DSP repair route selector returned invalid JSON."
        ) from exc

    if not isinstance(payload, dict):
        raise RepairRouteSelectionError(
            "DSP repair route selector returned JSON that is not an object."
        )

    route = payload.get("route")
    rationale = payload.get("rationale")
    if route not in {"draft", "sketch", "prove"}:
        raise RepairRouteSelectionError(
            "DSP repair route selector returned an invalid route."
        )

    return RepairRouteDecision(
        route=_repair_route_from_string(str(route)),
        rationale=str(rationale or "").strip(),
        raw_model_output=text,
    )


def parse_repair_instruction(text: str) -> RepairInstruction:
    """Accept exactly the closed repair-role handoff object."""

    try:
        payload = json.loads(text.strip())
    except json.JSONDecodeError as exc:
        raise RepairInstructionError("repair role returned invalid JSON") from exc
    if not isinstance(payload, dict) or set(payload) != {"instruction"}:
        raise RepairInstructionError("repair role output has an invalid shape")
    instruction = payload["instruction"]
    if (
        not isinstance(instruction, str)
        or not instruction.strip()
        or len(instruction.encode("utf-8")) > _MAX_REPAIR_INSTRUCTION_BYTES
    ):
        raise RepairInstructionError("repair role instruction is invalid")
    return RepairInstruction(instruction=instruction, raw_model_output=text)


def _repair_route_from_string(value: str) -> RepairRoute:
    route = value.strip().lower()
    if route == "sketch":
        return "sketch"
    if route == "prove":
        return "prove"
    if route == "draft":
        return "draft"
    raise RepairRouteSelectionError(f"Unsupported DSP repair route: {value}")


def _output_rejection(
    role: ModelRole,
    text: str,
    *,
    kind: str,
    lean_code: str | None = None,
    allow_sorry: bool = False,
) -> str | None:
    """Log output findings; with isolation on, return the codes that make the output unusable.

    ``text`` is the whole answer (length, repetition, prompt echo); ``lean_code`` is the extracted
    Lean, checked for constructs the verifier rejects. Only codes are logged, never content.
    """
    inspections = [inspect_output(text, kind=kind)]  # type: ignore[arg-type]
    if lean_code is not None:
        inspections.append(inspect_output(lean_code, kind="lean", allow_sorry=allow_sorry))
    blocking: list[str] = []
    for inspection in inspections:
        record_output_inspection(role.value, inspection)
        blocking.extend(inspection.blocking_codes)
    if blocking and isolation_enabled():
        return ",".join(dict.fromkeys(blocking))
    return None
