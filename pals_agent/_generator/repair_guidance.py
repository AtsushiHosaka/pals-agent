"""The repair paragraph appended to prompts after a failed attempt.

Moved without change from ``pals_agent/generator.py``; ``pals_agent.generator``
re-exports every name.
"""

from __future__ import annotations

import re

from pals_agent._generator.blocks import (
    _diagnostics_for_prompt,
    _lean_block,
    _repair_rationale_block,
)
from pals_agent._generator.flags import full_mathlib_import_enabled, static_prefix_enabled
from pals_agent.decl_existence import declaration_existence_block, declaration_index_from_env
from pals_agent.models import GenerationFeedback


def _repair_guidance(feedback: GenerationFeedback | None) -> str:
    if feedback is None:
        return ""

    diagnostics = _diagnostics_for_prompt(feedback.diagnostics)
    unknown_identifiers = sorted(
        {
            identifier
            for diagnostic in feedback.diagnostics
            if diagnostic.severity == "error"
            for identifier in _unknown_identifiers(diagnostic)
        }
    )
    unknown_identifier_guidance = ""
    if unknown_identifiers and full_mathlib_import_enabled():
        unknown_identifier_guidance = (
            "\nIdentifiers unresolved in the failed attempt:\n"
            + "\n".join(f"- `{identifier}`" for identifier in unknown_identifiers)
            + "\nDo not change the import line (it stays `import Mathlib`). Treat each name "
            "above as nonexistent and replace it with an actual declaration or an automation "
            "tactic; do not invent a replacement name. Never add axioms, weaken assumptions "
            "or change the requested claim to silence the error.\n"
        )
    elif unknown_identifiers:
        unknown_identifier_guidance = (
            "\nIdentifiers unresolved in the failed import environment:\n"
            + "\n".join(f"- `{identifier}`" for identifier in unknown_identifiers)
            + "\nA fully-qualified declaration may exist in a Mathlib module that was not "
            "imported. "
            + (
                ""
                if static_prefix_enabled()  # the model cannot look at the pinned source
                else "Check its owning module in the active pinned source when available. "
            )
            + "First repair only the imports while preserving the theorem and proof body "
            "when this resolves the diagnostic. If module ownership is uncertain and the "
            "failed code lacks `import Mathlib`, try `import Mathlib` once and recompile. "
            "If the identifier is still unknown with the full import, treat it as "
            "unavailable and use an actual verified declaration; do not repeat the same "
            "import-only attempt or invent a replacement name. An import change alone "
            "does not establish success: the ordinary Lean verifier must accept the "
            "complete candidate. Never add axioms, weaken assumptions or change the "
            "requested claim to silence an import error.\n"
        )
    # Off by default; with the flag unset the prompt is exactly what it was before (pals#381).
    unknown_identifier_guidance += declaration_existence_block(
        unknown_identifiers, declaration_index_from_env()
    )
    return f"""
Previous attempt failed Lean validation or compilation.
The selected DSP repair route is `{feedback.repair_route}`.
Route rationale:
{_repair_rationale_block(feedback)}

At the current DSP stage, correct the identified failure while keeping any user-supplied
exact theorem harness and the requested mathematical claim.
Every error diagnostic below is mandatory to fix. Produce materially corrected Lean code,
not a paraphrase of the same failing term. Do not reuse a failing
proof term, tactic sequence, or unknown identifier unless the diagnostic is explicitly
addressed. Warnings do not excuse any remaining error.
{_repair_location_guidance()}

Failed attempt number:
{feedback.attempt}

Failed Lean code:
{_lean_block("failed_lean", feedback.previous_lean_code.strip())}

Lean diagnostics to fix:
{diagnostics or "- no diagnostics returned"}
{unknown_identifier_guidance}
"""


def _repair_location_guidance() -> str:
    return """
Locate each diagnostic's line and column in the actual Failed Lean code, including
the declaration header, binders, proposition, and proof body. Inspect surrounding and
preceding syntax too: a parser error may be reported after the broken construct.
Do not infer the repair stage from the diagnostic code alone. In the route rationale
or repair plan, identify the failing source region and explain why that stage can fix it.
A model-generated Sketch is not evidence that its declaration or proposition is valid.
If malformed generated target syntax survives a proof-body repair, revisit the upstream
formalization at `draft`; repeating `prove` while preserving that malformed target cannot
fix it. If only the proof plan is wrong, consider `sketch`; a local proof-body error can
still use `prove`. Repeated syntax failure requires rechecking this distinction, not
automatically repeating the previous route. Preserve any user-supplied exact harness;
upstream regeneration may correct the model's formalization but must not weaken the
requested claim, add assumptions, or substitute a different theorem.
"""


def _unknown_identifiers(diagnostic: object) -> tuple[str, ...]:
    """Read both direct Lean and the API's closed, sanitized repair vocabulary."""
    code = getattr(diagnostic, "code", None)
    message = getattr(diagnostic, "message", "")
    symbol = r"[A-Za-z_][A-Za-z0-9_'.]{0,127}"
    if code == "lean.unknown_identifier":
        match = re.fullmatch(
            rf"Unknown identifier ({symbol}); use an available declaration\.", message
        )
        return (match.group(1),) if match else ()
    if code == "lean.unknownIdentifier":
        return tuple(re.findall(rf"`({symbol})`", message))
    return ()
