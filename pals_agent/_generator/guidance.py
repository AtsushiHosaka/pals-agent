"""Static and request-dependent guidance paragraphs of the generation prompts.

Moved without change from ``pals_agent/generator.py``; ``pals_agent.generator``
re-exports every name.
"""

from __future__ import annotations

import hashlib
import json
import re

from pals_agent._generator.blocks import _catalog_block, _lean_block, _prompt_list
from pals_agent._generator.flags import (
    conditional_guidance_enabled,
    full_mathlib_import_enabled,
    static_prefix_enabled,
)
from pals_agent.models import GenerationFeedback, ProofRequest, RelatedDraftContext
from pals_agent.scheme_guidance import scheme_guidance
from pals_agent.stacks_tags import stacks_tag_guidance

_SCALAR_CUES = (
    "ℝ", "ℕ", "ℤ", "ℚ", "ℂ", "real", "実数", "nat", "自然数", "integer", "整数", "rational",
    "有理", "abs", "|", "絶対値", "≤", "≥", "<", "inequal", "不等", "bound", "上界", "下界",
    "max", "min", "sup", "inf", "最大", "最小", "polynomial", "多項式", "sqrt", "√", "^", "²",
    "³", "root", "解", "subtract", "引き算",
)

_ALGEBRA_CUES = (
    "identity", "恒等", "expand", "展開", "factor", "因数", "polynomial", "多項式", "binomial",
    "二項", "simplif", "整理", "ring", "^", "²", "³", "√", "sqrt", "equation", "方程式",
    "calc", "sum", "和", "product", "積",
)

_ARITHMETIC_EXPRESSION = re.compile(r"[\w)]\s*[*+/]\s*[\w(]")


def _guidance_cue_text(
    request: ProofRequest,
    draft_text: str | None = None,
    feedback: GenerationFeedback | None = None,
) -> str:
    parts = [request.prompt, request.formal_statement or "", draft_text or ""]
    if feedback is not None:
        parts.append(feedback.previous_lean_code)
        if feedback.previous_draft is not None:
            parts.append(feedback.previous_draft.text)
    return "\n".join(parts).lower()


def needs_scalar_guidance(cue_text: str) -> bool:
    """Deterministic cue test (lower-cased text); errs toward True. Empty text counts as a hit."""
    return not cue_text.strip() or any(cue.lower() in cue_text for cue in _SCALAR_CUES)


def needs_algebra_guidance(cue_text: str) -> bool:
    """Deterministic cue test (lower-cased text); errs toward True. Empty text counts as a hit."""
    return (
        not cue_text.strip()
        or any(cue.lower() in cue_text for cue in _ALGEBRA_CUES)
        or _ARITHMETIC_EXPRESSION.search(cue_text) is not None
    )


def _guidance_slots(
    request: ProofRequest,
    draft_text: str | None = None,
    feedback: GenerationFeedback | None = None,
    *,
    scalar: bool = True,
) -> tuple[str, str, str]:
    """(early scalar, early algebra, late) guidance.

    Flag off: both blocks, in their original position, as before. Flag on: only the blocks
    whose cues match. With the static-prefix flag also on, they move to the late slot, after
    the byte-identical static guidance.
    """
    algebra_text, scalar_text = _learner_algebra_guidance(), _lean_scalar_guidance()
    if not conditional_guidance_enabled():
        return scalar_text, algebra_text, ""
    cues = _guidance_cue_text(request, draft_text, feedback)
    chosen_scalar = scalar_text if scalar and needs_scalar_guidance(cues) else ""
    chosen_algebra = algebra_text if needs_algebra_guidance(cues) else ""
    if static_prefix_enabled():
        return "", "", chosen_scalar + chosen_algebra
    return chosen_scalar, chosen_algebra, ""


def _lean_import_guidance() -> str:
    if full_mathlib_import_enabled():
        return (
            "Start the file with exactly one import line, `import Mathlib`, and no other "
            "import line; do not choose individual modules. Keep every theorem assumption and "
            "substantive Draft proof step. A compiler deadline failure requires simplifying "
            "expensive tactic search, not repeating the same code."
        )
    if static_prefix_enabled():
        # The model has no source or compiler access, so it cannot verify module ownership or
        # recompile with `import Mathlib` itself; those two instructions are omitted.
        return (
            "Start with Mathlib imports. Prefer the specific modules needed for the theorem "
            "and proof, including individual tactic modules, instead of loading the entire "
            "library with `import Mathlib`. Do not infer a module path from "
            "a declaration name or assume a nearby module exports it. Unknown identifiers "
            "can mean missing imports, not nonexistent declarations. "
            "Keep every theorem assumption and substantive "
            "Draft proof step. Prefer focused imports once their declarations are verified. "
            "A compiler deadline failure requires simplifying the "
            "imports and expensive tactic search, not repeating the same code."
        )
    return (
        "Start with Mathlib imports. Prefer the specific modules needed for the theorem "
        "and proof, including individual tactic modules, instead of loading the entire "
        "library with `import Mathlib`. Verify the owning modules in the active pinned "
        "Mathlib when source information is available; do not infer a module path from "
        "a declaration name or assume a nearby module exports it. Unknown identifiers "
        "can mean missing imports, not nonexistent declarations. If the required module "
        "cannot be established, try `import Mathlib` once and recompile before changing "
        "an otherwise valid proof body. Keep every theorem assumption and substantive "
        "Draft proof step. Prefer focused imports once their declarations are verified. "
        "A compiler deadline failure requires simplifying the "
        "imports and expensive tactic search, not repeating the same code."
    )


def _lean_scalar_guidance() -> str:
    return """
Lean scalar formalization and case discipline:
Keep the requested scalar carrier explicit in EVERY independent subclaim, including
closed numerical attainment equalities inside conjunctions. A neighboring binder
`x : ℝ` does not type an unrelated numeral-only conjunct: unannotated arithmetic may
default to Nat, where subtraction truncates. Define a typed function `g : ℝ → ℝ`
and state its attained value as `g c = m`, or annotate the numerical expression in
the requested field. Correct the model-generated target if its carrier is wrong;
do not try to prove a false Nat equality with tactics. Preserve any user harness.

For real polynomial bounds, derive a square's nonnegativity with `sq_nonneg`,
then use `nlinarith` with that fact; use `ring` for polynomial equalities.
Avoid a redundant single-step `calc` that repeats the whole current goal: prove
that equality directly with `rw`, `simpa`, or `ring`. Retain genuine multi-step
calculations. Check layout and preceding local declarations before treating an
unknown local fact or `exact` as a missing library theorem.
Keep local facts self-contained: use either `have h (x : ℝ) : P x := by ...`
or `have h : ∀ x : ℝ, P x := by intro x; ...`, without introducing x twice.

For absolute values, split exhaustively on the sign of each argument with
`by_cases h : 0 ≤ t`. In the positive branch use `abs_of_nonneg h`; in the
other derive `t ≤ 0` from `le_of_not_ge h` and use `abs_of_nonpos`.
Equivalently use `le_total t 0` and keep both inequalities non-strict.
A proof of `a ≤ x` is NOT a proof of `a < x`. Never build a strict interval
conjunction from weak inequalities returned by `le_total`. Either use the weak
inequalities to rewrite the absolute values directly (including boundary cases),
or derive a strict bound from an actual negated weak bound. Keep every branch,
and verify each proposed root in the original equation after proving completeness.
"""


def _learner_algebra_guidance() -> str:
    return """
Learner-facing algebra proof structure:
For nontrivial algebraic identities, expose the main transformations as `calc`
equalities or named `have` facts. Prefer explicit rewrites using supported lemmas
such as `pow_two`, `add_mul`, and `mul_add` for power expansion and distribution.
Do not replace the whole mathematical argument with a single `by ring` or
`ring_nf`. These tactics remain allowed for a small local arithmetic obligation,
for example collecting like terms after distribution has been shown explicitly.
Do not add vacuous intermediate equalities merely to hide a whole-proof `ring`.
Repair invalid steps locally while retaining valid intermediate reasoning.
"""


def _scheme_block(request: ProofRequest) -> str:
    """Scheme-theory API guidance (``scheme_guidance``), empty and byte-neutral otherwise."""
    guidance = scheme_guidance(request.prompt, request.formal_statement) + stacks_tag_guidance(
        request.prompt, request.formal_statement
    )
    return f"\n{guidance}" if guidance else ""


def _matrix_literal_guidance(request: ProofRequest) -> str:
    normalized = request.prompt.lower()
    if not (
        "matrix" in normalized or "matrices" in normalized
        or ("[[" in normalized and "field" in normalized)
    ):
        return ""
    return """
Lean matrix syntax and carrier discipline:
A scalar 2-by-2 matrix over K uses semicolons between rows:
`(!![1, 2; 3, 4] : Matrix (Fin 2) (Fin 2) K)`.
Do not write `!![![1, 2], ![3, 4]]`: that is one row of vector-valued entries,
not the required scalar 2-by-2 matrix. Explicitly bind the matrix element type to
K; declaring `[Field K]` alone does not prevent unannotated numerals from being
inferred in another carrier. Preserve the exact requested dimensions and field.
For finite matrix products, expand `Matrix.mul_apply` and finite sums before
closing entrywise arithmetic with `norm_num` or `ring`. A tactic-only edit cannot
repair a wrong matrix shape or carrier in the generated proposition. Correct that
formalization while preserving the user's mathematical statement and any exact
user-supplied Lean harness. These are syntax examples, not a replacement theorem.
In Lean 4, a local let in a target uses `let E : T := value; property E`, or the
property on the next correctly indented line. Do not emit Lean 3's
`let E : T := value in property E`: `in` is not the Lean 4 let-body delimiter.
Parenthesize a complex initializer (for example `let E : T := (by ...); property E`)
so its local assignments cannot be confused with the theorem's final `:= by`.
When the request names a specific inverse B of A, the target must establish both
A * B = I and B * A = I for those exact matrices. Mere invertibility, IsUnit A,
or existence of some inverse is insufficient: preserve the supplied witness's
identity. In particular, self-inverse means that the specified matrix itself is
the inverse; do not replace that property with the weaker statement IsUnit A.
For the rank of a matrix value M, use `Matrix.rank M` (equivalently `M.rank`),
which is a natural number. `Module.rank K V` instead takes a module TYPE V and
returns a Cardinal; never pass a matrix value as its V argument. Preserve the
requested matrix in the target rather than replacing it with the dimension of
an unrelated ambient space. For example, the 2-by-2 identity target is
`(1 : Matrix (Fin 2) (Fin 2) K).rank = 2`; with `[Field K]`, `simp` proves it.
"""


def _lean_reliability_guidance(request: ProofRequest) -> str:
    normalized = request.prompt.lower().replace(" ", "")
    is_continuity = "連続" in normalized or "continuous" in normalized
    exponent = _real_power_exponent(normalized)
    if not (is_continuity and exponent is not None):
        return ""

    return f"""
This request is the continuity of the real power function $x^{exponent}$. Use a
syntactically valid parenthesized function proposition. The following is the
preferred reliable shape (the theorem name may differ):

```lean
import Mathlib

theorem power_continuous : Continuous (fun x : ℝ => x ^ {exponent}) := by
  fun_prop
```

Never emit `Continuous fun x : ℝ => ...`; Lean requires parentheses around the
function expression in this proposition.
"""


def _real_power_exponent(normalized_statement: str) -> str | None:
    match = re.search(r"x(?:\^|\*\*)([2-9][0-9]*)", normalized_statement)
    if match is not None:
        return match.group(1)
    for glyph, exponent in (("²", "2"), ("³", "3")):
        if f"x{glyph}" in normalized_statement:
            return exponent
    return None


def _draft_guidance(request: ProofRequest) -> str:
    draft = request.draft
    if request.related_draft_contexts:
        required_contexts = tuple(
            context
            for context in request.related_draft_contexts
            if (
                context.exact_equivalence
                and context.selected_proof_method == "epsilon_delta"
            )
        )
        contexts = "\n\n".join(
            _related_context_guidance(context)
            for context in request.related_draft_contexts
        )
        if required_contexts:
            return f"""
Required ε–δ proof method from exact retrieved Draft (not a target or verification harness):
The user's Problem remains the only theorem target. The generated Draft, Sketch, and Proof must
follow the ε–δ strategy and steps below; do not close it with a continuity shortcut.

{contexts}
"""
        return f"""
Reranked related Draft contexts (advisory only, never targets or harnesses):
Each candidate is contextual evidence only. Derive every target-specific detail
from the user's Problem and approved harness only.

{contexts}
"""
    if draft is None:
        return (
            "\nNo reusable draft was found. Formalize the statement conservatively and "
            "avoid claiming success unless the Lean code proves the requested theorem.\n"
        )

    if not request.exact_equivalence:
        related = request.related_draft_context
        strategy_notes = _prompt_list(
            related.strategy_notes if related is not None else (),
        )
        sketch_steps = _prompt_list(
            related.sketch_steps if related is not None else (),
        )
        return f"""
Target-agnostic related Draft context (advisory only, never the target or a harness):
The retrieved candidate is only approximate. Target-specific mathematical expressions
are excluded.
Derive every target-specific detail from the user's Problem and approved harness only.

Related strategy notes after target redaction:
{_catalog_block(strategy_notes)}

Related sketch pattern after target redaction:
{_catalog_block(sketch_steps)}
"""

    sketch = "\n".join(f"- {step}" for step in draft.sketch_steps)
    return f"""
Required proof method from exact-match Draft (not a verification harness):
The approved harness above, when present, is the only target that may be verified.
The generated Draft, Sketch, and Proof must follow this proof strategy and these steps.

Draft proof strategy:
{_catalog_block(draft.proof_strategy)}

Sketch:
{_catalog_block(sketch)}
"""


def _related_context_guidance(context: RelatedDraftContext) -> str:
    return f"""Candidate `{context.source_draft_id}` strategy notes:
{_catalog_block(_prompt_list(context.strategy_notes))}

Candidate `{context.source_draft_id}` sketch pattern:
{_catalog_block(_prompt_list(context.sketch_steps))}"""


def _generated_target_name(request: ProofRequest) -> str:
    # Some callers reuse a generic ID, so include the unchanged user problem too.
    # JSON preserves the field boundary; arbitrary input becomes a valid Lean identifier.
    identity = json.dumps([request.id, request.prompt], ensure_ascii=False)
    suffix = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    return f"pals_target_{suffix}"


def _target_declaration_guidance(request: ProofRequest) -> str:
    if request.formal_statement and request.formal_statement.strip():
        return """
The exact supplied target harness takes precedence over generated naming conventions.
Preserve its declaration name, namespace, binders, types, and proposition. Do not silently rename
or namespace a user-specified target to avoid a collision. Generated helper lemmas should be local
`have` statements, not new global declarations with Mathlib names.
"""
    return f"""
Target declaration naming for this request:
For a newly generated target with no user-specified declaration name or exact harness, use the
request-specific name `{_generated_target_name(request)}`. This name is stable across Sketch,
Prove, and Repair. Do not redeclare an imported Mathlib theorem name (for example `add_sq`,
`sq_add`, or `mul_comm`) as your new target. Use local `have` statements for helper lemmas.
If the Problem itself explicitly supplies an exact target harness or declaration name, preserve
that user's name and namespace instead; do not rename or wrap that supplied target in a namespace.
When diagnostics report that a generated target name is already declared, repair that identifier
and any references to your own declaration, preserving its binders, types, and exact proposition.
This is a naming repair, not a reason to weaken the claim or change its mathematical meaning.
Keep references to existing Mathlib lemmas unchanged; do not globally replace a library name
inside proof terms. Earlier generated Drafts or Sketches do not override this naming rule.
"""


def _formal_statement_guidance(formal_statement: str | None) -> str:
    if not formal_statement:
        return ""
    return f"""
Exact Lean formal statement or harness to prove:
{_lean_block("formal_statement", formal_statement.strip())}
"""
