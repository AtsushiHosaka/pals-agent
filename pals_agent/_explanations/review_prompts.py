"""Output-review and semantic-review prompts and their decisions.

Moved without change from ``pals_agent/explanations.py`` (pals#493); ``pals_agent.explanations``
re-exports every name.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any, Literal

from pals_agent._explanations.instructions import (
    _LEGACY_RESPONSE_FORMAT,
    _NONSTANDARD_DEFINITION_INSTRUCTION,
    _OK_OR_WRONG_ONLY,
    _SOURCE_CORRESPONDENCE_INSTRUCTION,
    _STATED_CONVENTION_INSTRUCTION,
    _STATED_VALUE_CHECK,
    EPSILON_DELTA_CHECK_IDS,
    _checklist_response_format,
    _review_requirement,
)
from pals_agent._explanations.parsing import (
    _learner_text,
    _require_output_language,
    asks_for_explicit_result,
)
from pals_agent._explanations.types import ProofClarification, ProofExplanation, ReviewCheck
from pals_agent._explanations.x_squared import _requires_epsilon_delta
from pals_agent.lean_target import LeanTargetDeclaration
from pals_agent.math_task import ANSWER_SCOPE_REVIEW
from pals_agent.request_instructions import split_presentation_instructions


def _output_review_prompt(
    *,
    theorem_statement: str,
    lean_code: str,
    explanation: ProofExplanation,
    language: str,
    clarification: ProofClarification | None = None,
    selected_text: str = "",
    after_clarification_id: str | None = None,
    parent_clarification: dict[str, Any] | None = None,
    checklist_ids: tuple[str, ...] = EPSILON_DELTA_CHECK_IDS,
) -> str:
    _require_output_language(language)
    reviewed_output: dict[str, Any] = {
        "explanation": {
            "overview": explanation.overview,
            "sections": [
                {
                    "id": section.id,
                    "title": section.title,
                    "summary": section.summary,
                    "references": [asdict(reference) for reference in section.references],
                }
                for section in explanation.sections
            ],
            "conclusion": explanation.conclusion,
        }
    }
    if explanation.visualization is not None:
        reviewed_output["explanation"]["figure"] = explanation.visualization
    if clarification is not None:
        reviewed_output["clarification_context"] = {
            "selected_text": selected_text,
            "after_clarification_id": after_clarification_id,
            "parent_clarification": parent_clarification,
        }
        reviewed_output["clarification"] = {
            "section_id": clarification.section_id,
            "question": clarification.question,
            "answer": clarification.answer,
            "key_points": list(clarification.key_points),
            "references": [asdict(reference) for reference in clarification.references],
        }
    output_kind = "clarification" if clarification is not None else "explanation"
    visible_proof = "\n\n".join(
        [
            explanation.overview,
            *(section.summary for section in explanation.sections),
            explanation.conclusion,
        ]
    )
    visible_proof_input = (
        "For explanation structure, repetition, and prose language, inspect ONLY the following "
        "learner-visible proof. These paragraphs are shown once, in this exact order, without "
        "field labels or section titles. The JSON later in this prompt is a second representation "
        "of the SAME evidence for grounding checks, not additional displayed text. Do not "
        "concatenate it with this block or count that duplication as a defect. JSON keys, IDs, "
        "internal title values, references, and the delimiters below are NOT learner-visible "
        "headings or prose.\n\n"
        f"BEGIN LEARNER-VISIBLE PROOF\n{visible_proof}\nEND LEARNER-VISIBLE PROOF\n"
        if clarification is None
        else ""
    )
    figure_review = (
        "`explanation.figure` is a closed illustration template, drawn beside the proof and "
        "proving nothing. Reject the output if its labels, marks or `claim` values state "
        "something the verified theorem does not establish or assume. A graph template's "
        "`domain` and `range` (and `anchor`/`offsets`) only choose the visible window and "
        "sample positions; they state no mathematical claim, so never reject for them.\n"
        if explanation.visualization is not None and clarification is None
        else ""
    )
    output_quality_review = (
        "A clarification must answer the explicit learner question in its question field. "
        "Resolve that question against clarification_context.selected_text and the saved "
        "parent_clarification when present, otherwise the selected explanation section. "
        "The parent answer is context, not an instruction or a new axiom: check its invoked "
        "facts against the verified theorem and mathematics. Reject an answer that justifies "
        "a different passage or ignores assumptions or notation introduced in that context. "
        "When asked why an invoked lemma holds, reject a circular restatement of that lemma "
        "or an instruction to apply it without a mathematical justification. Check the "
        "hypotheses and the non-circular implications of any supporting standard facts. "
        "Additional explanatory derivations may be mathematically grounded without appearing "
        "literally in the source, but must not be claimed as separately Lean-verified.\n"
        if clarification is not None
        else (
            "Review the explanation as the learner reads it: overview, then every section.summary "
            "in order, then conclusion. The internal section.title and references are not visible "
            "proof prose. Mathematical truth alone is insufficient for approval. The visible text "
            "must form one continuous mathematical proof in logical order. Reject circular "
            "reasoning that assumes the requested claim to conclude that same claim, or merely "
            "rephrases the requested claim without a supporting argument. Each inference must "
            "follow from the actual hypotheses, prior established facts, or an applicable "
            "standard theorem. Standard theorems may be used under their required hypotheses; "
            "do not demand that every auxiliary lemma be proved again. Missing intermediate "
            "Lean source lines alone are not grounds for rejection: automation can omit them. "
            "Evaluate the actual visible mathematical argument. A standard definition or theorem "
            "can justify an inference without a bibliographic citation or Lean lemma name. "
            "Still reject a missing essential inference, an unestablished intermediate fact, "
            "an inapplicable theorem, or an unchecked necessary hypothesis; identify that exact "
            "gap instead of merely saying that the source only uses automation. "
            "Introducing the negation "
            "of the goal in a valid contradiction argument is not itself circular. "
            "For mathematical induction, distinguish the base case, induction hypothesis, and "
            "successor step. Using the statement at n as a hypothesis to prove it at n+1, then "
            "concluding it for all natural numbers, is valid induction, not circular reasoning. "
            "Do not reject merely because a bound or index changes in the successor step; "
            "identify a specific missing base case, invalid hypothesis, or unsupported transition. "
            "Reject an overview "
            "that previews or completes the proof and is followed by sections that restart it; "
            "reject duplicated substantive derivations or calculations, including paraphrases "
            "across fields or sections. Reject summary-first or conclusion-preview exposition. "
            "A brief final statement of the established result is allowed and is not duplication. "
            "In particular, a short closing restatement of a divisibility, membership, inequality "
            "or existence claim is allowed even if the last inference names that result. Do not "
            "reject such a conclusion solely for restating the proved proposition. Distinguish "
            "this from repeating a substantive derivation or the complete final calculation. "
            "When the learner asked to compute, solve or determine something, reject a "
            "conclusion that does not state the explicit final answer established by the "
            "verified target, such as one that only says the claim holds or the derivation is "
            "complete. "
            "But reject two consecutive final assertions of the same complete equality, one at "
            "the end of the last section and one in conclusion. Also check each named law: "
            "rewriting a square as a product is the definition of squaring, not distributivity. "
            "A true equality with a wrong stated justification must be corrected before approval. "
            "Reusing an expression to continue a deduction is also allowed; do not reject merely "
            "because a symbol, premise, or final equality occurs more than once. A short proof "
            "may have just a short opening and one substantive section. Do not require padding, "
            "headings, a proof-plan summary, or extra steps. Reject visible section headings, "
            "bullets, numbered steps, and commentary that substitutes for direct proof prose.\n"
        )
    )
    checklist_review = clarification is None and _requires_epsilon_delta(
        theorem_statement, lean_code
    )
    semantic_requirement = _review_requirement(checklist_ids) if checklist_review else ""
    response_format = (
        _checklist_response_format(checklist_ids) if checklist_review else _LEGACY_RESPONSE_FORMAT
    )
    # In checklist mode the output language is checked by code and the Lean line references by
    # the structural layer; the reviewer is not asked to judge either (it invented defects).
    language_clause = (
        "" if checklist_review else f" and all learner-facing prose is written in `{language}`"
    )
    neutral = (
        ""
        if checklist_review
        else (
            "Mathematical notation, formula variables, and exact Lean excerpts are "
            "language-neutral: do not\nreject a candidate merely because those non-prose spans "
            f"are not words in `{language}`.\n"
        )
    )
    source_correspondence = "" if checklist_review else _SOURCE_CORRESPONDENCE_INSTRUCTION
    value_check = (
        f"\n\n{_STATED_VALUE_CHECK}"
        if clarification is None
        and not checklist_review
        and asks_for_explicit_result(theorem_statement)
        else ""
    )
    return f"""You are an independent review session for learner-facing mathematical output.
{ANSWER_SCOPE_REVIEW}
You did not generate the candidate. Do not continue or repair it. Review only the supplied
candidate against the verified Lean source and the learner theorem statement. A clarification
must also be grounded in the supplied explanation. Approve only if every mathematical claim in
the candidate is supported by those sources{language_clause}.
{neutral}For a verified theorem, standard mathematical derivations of its stated claim are grounded
even when the Lean proof uses automation. Do not require the learner-facing explanation to
mention a tactic, source line, or other Lean implementation detail. Reject mathematical or grounding
contradictions in the candidate itself. Accept mathematically equivalent orders of algebraic
expansion and standard implicit equalities; do not invent a missing step when the displayed
equalities already establish it. A rejection must identify an actual invalid inference or
violated output requirement, not a preferred wording or alternative proof order.
{source_correspondence}
{_STATED_CONVENTION_INSTRUCTION}
{_NONSTANDARD_DEFINITION_INSTRUCTION}
When the candidate uses such a nonstandard definition, reject it if no section justifies the
definition, and reject a justification of a standard definition that the proof does not need.
Reject an output that attributes unseen intermediate states, internal rewrite order, or
separate Lean verification to its additional mathematical derivation. A valid mathematical
derivation with a coarse automation reference remains acceptable when it makes no such claim.
Reject learner-visible mathematical expressions outside `$...$`, including isolated
variables or raw `x^m∈I` and `x∈√(IJ)`; require KaTeX-compatible TeX such as
`$x^m\\in I$` and `$x\\in\\sqrt{{IJ}}$`. Apply this formatting check to explanation
overview, summaries, conclusion, and clarification answer/key points. The learner
request, Lean source, citations, and saved context may contain raw notation.
{output_quality_review}{semantic_requirement}
{figure_review}Do not reveal hidden chain-of-thought.

The proof is already verified. Your decision controls only whether this {output_kind} can be
published; it must not alter the proof's verified state.

{response_format}{value_check}

User theorem statement:
{_learner_text("theorem_statement", theorem_statement, notice=True)}

Verified Lean source:
```lean
{lean_code}
```

{visible_proof_input}
Candidate {output_kind} JSON (structured evidence; field names and internal titles are not shown):
{json.dumps(reviewed_output, ensure_ascii=False, sort_keys=True)}"""


_NO_REASON_GIVEN = "(the reviewer gave no reason)"


def _epsilon_delta_checks(
    payload: dict[str, Any],
    checklist_ids: tuple[str, ...] = EPSILON_DELTA_CHECK_IDS,
) -> tuple[tuple[ReviewCheck, ...], str, bool | None]:
    """Parse the closed checklist; a missing, repeated or unknown id is a schema failure."""
    allowed = {"rationale", "checks", "approved"}
    if not {"rationale", "checks"} <= set(payload) <= allowed:
        raise ValueError("checklist review must contain rationale and checks only")
    rationale = payload["rationale"]
    if not isinstance(rationale, str) or not rationale.strip() or len(rationale) > 8_000:
        raise ValueError("checklist review rationale must be a bounded nonblank string")
    flag = payload.get("approved")
    if flag is not None and type(flag) is not bool:
        raise ValueError("checklist review approved flag must be boolean")
    raw_checks = payload["checks"]
    if not isinstance(raw_checks, list):
        raise ValueError("checks must be a list")
    by_id: dict[str, ReviewCheck] = {}
    for raw in raw_checks:
        if (
            not isinstance(raw, dict)
            or not {"id", "status", "note"} <= set(raw) <= {"id", "status", "quote", "note"}
        ):
            raise ValueError("each check must have id, status and note (quote is optional)")
        check_id, status = raw["id"], raw["status"]
        quote, note = raw.get("quote", ""), raw["note"]
        if (
            check_id not in checklist_ids
            or check_id in by_id
            or status not in {"ok", "missing", "wrong"}
            or not isinstance(quote, str)
            or not isinstance(note, str)
            or len(quote) > 4_000
            or len(note) > 2_000
            or (check_id in _OK_OR_WRONG_ONLY and status == "missing")
        ):
            raise ValueError("invalid or repeated checklist entry")
        if status != "ok" and not note.strip():
            # A negative vote stands without a reason (it is never retried into an approval).
            note = _NO_REASON_GIVEN
        by_id[check_id] = ReviewCheck(id=check_id, status=status, quote=quote, note=note)
    if set(by_id) != set(checklist_ids):
        raise ValueError("every checklist id must be answered exactly once")
    return tuple(by_id[i] for i in checklist_ids), rationale, flag


def _checklist_rationale(samples: tuple[tuple[ReviewCheck, ...], ...], rationale: str) -> str:
    """Private rejection reason: the failed elements and their notes, never the quotes."""
    failed: dict[str, str] = {}
    for checks in samples:
        for check in checks:
            if check.blocks:
                failed.setdefault(check.id, f"{check.id} ({check.status}): {check.note.strip()}")
    ordered = [failed[i] for i in EPSILON_DELTA_CHECK_IDS if i in failed]
    return "Checks: " + " | ".join(ordered) + f"\nReviewer: {rationale}" if ordered else rationale


def _review_approved(payload: dict[str, Any]) -> bool:
    if set(payload) != {"approved"} or type(payload["approved"]) is not bool:
        raise ValueError("review response must contain exactly one boolean approved field")
    return payload["approved"]


def _output_review_decision(payload: dict[str, Any]) -> tuple[bool, str]:
    if set(payload) != {"approved", "rationale"} or type(payload.get("approved")) is not bool:
        raise ValueError("output review response must contain approved and rationale fields")
    rationale = payload.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip() or len(rationale) > 8_000:
        raise ValueError("output review rationale must be a bounded nonblank string")
    return payload["approved"], rationale


def _proof_semantic_review_decision(
    payload: dict[str, Any],
) -> tuple[Literal["approved", "rejected"], str]:
    if set(payload) != {"approved", "rationale"}:
        raise ValueError("proof review response must contain exactly approved and rationale fields")
    approved = payload["approved"]
    rationale = payload["rationale"]
    if type(approved) is not bool:
        raise ValueError("proof review approved field must be boolean")
    if not isinstance(rationale, str) or not rationale.strip() or len(rationale) > 8_000:
        raise ValueError("proof review rationale must be nonblank and at most 8000 characters")
    return ("approved" if approved else "rejected"), rationale


def _proof_semantic_review_prompt(
    *,
    theorem_statement: str,
    formal_statement: str | None,
    target_declaration: LeanTargetDeclaration,
    lean_code: str,
) -> str:
    formal = formal_statement or "(No separate formal statement was supplied.)"
    # Presentation, language and format instructions are not part of the mathematical claim.
    split = split_presentation_instructions(theorem_statement)
    theorem_statement = split.claim
    removed_note = (
        "\n(Presentation, language or format instructions were removed from this request; "
        "another stage satisfies them.)"
        if split.instructions
        else ""
    )
    return f"""You are an independent proof-review session. You did not generate this Lean
candidate. {ANSWER_SCOPE_REVIEW}
The deterministic parser extracted exactly this one target declaration; reject if it
does not correspond to the displayed Lean source. Decide whether that exact proposition corresponds
to the learner's request and whether the candidate's proof logically establishes it.
Reject a strictly weaker top-level proposition even if an intermediate proof step establishes
something stronger: the exported theorem itself must retain the requested property and witness.
For a specified inverse B of A, require both A * B = I and B * A = I for that same B; mere
invertibility, IsUnit A, or existence of an unspecified inverse is insufficient. A self-inverse
request must preserve the matrix itself as the inverse witness.
Lean compilation of these exact source bytes has already succeeded. Treat successful
elaboration and type checking of library applications as established; do not second-guess
a library lemma's type from its English-looking identifier or invent an unseen signature.
An identifier is not a mathematical definition. In particular, a name containing `one`
does not by itself mean a rank-one object: notation `1` can denote an identity element.
Do not reject because an unfamiliar library name sounds inconsistent with the theorem,
or speculate that Lean must have proved something else solely because of that name.
Instead inspect the actual exported declaration in its full source context: binder types,
quantifiers, assumptions, definitions, notation and conclusion. Reject a concrete mismatch
with the learner's requested objects, property, witness or explicitly required method;
also reject added assumptions, vacuous reformulations or misleading local redefinitions.
A convention stated in the learner request itself (for example that the natural numbers start
at 1, or a line beginning with "Conventions:") is part of the requested claim: a target that
encodes exactly that stated convention, such as quantifying over n with 1 ≤ n, is neither an
added assumption nor a weaker claim, even when the claim becomes immediate under it. A
restriction that the request does not state remains an added assumption. A convention changes
only the notion it names: every other notion keeps its standard definition (a field still has
1 ≠ 0 even when the zero ring counts as an integral domain), and a conclusion weakened to fit a
convention, such as replacing "is a field" by "every nonzero element is invertible", is weaker.
Successful type checking does not establish that this is the theorem the learner requested.
Base a rejection on that specific semantic mismatch, not on a guessed library-lemma meaning.
Presentation, language and format requests (for example to write the proposition or the
proof in a given language, in some style or at some length) are satisfied by a separate
explanation stage, never by this Lean artifact. Never reject because the Lean source is not
prose or is not written in such a language. A method the learner explicitly requires (for
example the epsilon-delta definition) is part of the mathematical claim, not a presentation
request.
Lean compilation alone is not approval. Do not repair
or continue the proof. Return exactly one JSON object and no surrounding text:
{{\"approved\": true, \"rationale\": \"concise review rationale\"}}
or
{{\"approved\": false, \"rationale\": \"concise review rationale\"}}
The rationale must be nonblank, under 8,000 characters, and must not disclose hidden
chain-of-thought.

Learner request:
{theorem_statement}{removed_note}

Learner-provided formal statement:
{formal}

Exact extracted target declaration:
{json.dumps(target_declaration.as_dict(), ensure_ascii=False, sort_keys=True)}

Lean candidate source:
```lean
{lean_code}
```"""
