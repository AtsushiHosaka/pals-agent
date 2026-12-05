"""Explanation and clarification prompts, including the local claim-header requirements.

Moved without change from ``pals_agent/explanations.py`` (pals#493); ``pals_agent.explanations``
re-exports every name.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from typing import Any

from pals_agent._explanations.claim_headers import _claim_header_prompt
from pals_agent._explanations.instructions import (
    _COVER_ALL_LINES_INSTRUCTION,
    _EPSILON_DELTA_WRITER_ELEMENTS,
    _EVIDENT_FACTS,
    _NONSTANDARD_DEFINITION_INSTRUCTION,
    _SOURCE_CORRESPONDENCE_INSTRUCTION,
    _STATED_CONVENTION_INSTRUCTION,
    EXPLANATION_COVER_ALL_LINES_ENV,
)
from pals_agent._explanations.parsing import _learner_text
from pals_agent._explanations.support import _line_reference_table
from pals_agent._explanations.types import ExplanationSection, ProofExplanation
from pals_agent.figure_calls import FIGURE_INSTRUCTION
from pals_agent.math_task import ANSWER_PRESENTATION


def _explanation_prompt(
    *,
    theorem_statement: str,
    lean_code: str,
    language: str,
    require_epsilon_delta: bool = False,
) -> str:
    header_block = _claim_header_prompt(lean_code) + _cover_all_lines_prompt()
    x_squared_instruction = ""
    if require_epsilon_delta:
        opening_instruction = (
            "Begin with an arbitrary positive epsilon, using natural Japanese wording. "
            "For example: $\\varepsilon>0$ を任意に取ります。"
            if language == "ja"
            else (
                "Begin directly with an epsilon-delta proof in the requested output language, "
                "starting from an arbitrary $\\varepsilon>0$."
            )
        )
        x_squared_instruction = f"""
This learner asked why x² is continuous. Derive an epsilon-delta explanation from the verified
theorem: give an explicit positive delta choice and use the factorization/bound of |x²-a²|.
Write the mathematical proof itself from the first sentence. {opening_instruction}
Then proceed in textbook order: fix the real point, choose delta explicitly, assume the
delta-neighborhood condition, derive the factorization and epsilon bound, and conclude continuity.
The proof must contain these elements, which an independent reviewer checks one by one:
{_EPSILON_DELTA_WRITER_ELEMENTS}
A fact that is evident from the definitions or is a brief standard fact ({_EVIDENT_FACTS}) needs
at most a phrase; do not pad it into a paragraph, and do not leave out a step that is not
evident. Any valid choice of delta that makes these elements hold is fine.
Do not begin with a summary. Do not create visible section titles, a proof-plan preview, or a
conclusion preview. Never use source-commentary headings such as ライブラリの利用, 示したい内容,
or 連続性判定を使う. Use direct proof prose such as “Fix”, “Let”, “Set”, “Assume”, and
“Therefore”, rather than conversational framing such as “We will show”, “Let us”, or
“In this step”. Do not say that the learner requested epsilon-delta, and do not expose Lean
syntax."""
    return f"""Write a mathematical proof for a learner, grounded in a verified Lean artifact.
{ANSWER_PRESENTATION}
The theorem statement and verified Lean code below are the only sources of truth for the claim
and its assumptions.
{_STATED_CONVENTION_INSTRUCTION}
{_NONSTANDARD_DEFINITION_INSTRUCTION}
You may unpack automation or a library application using valid ordinary mathematics, even when
those intermediate calculations are not written literally in the Lean source. Show each essential
bridge: state the relevant definition, property, or standard theorem and why its hypotheses hold,
then give the calculation or inference needed here. Do not merely assert the key intermediate fact
and jump to the result. A standard mathematical fact does not require a Lean identifier or a
bibliographic citation, but its application must be justified. Do not invent source steps or claim
that these additional explanatory derivations were separately verified by Lean.
{_SOURCE_CORRESPONDENCE_INSTRUCTION}
Provide user-facing rationale as mathematical exposition, not hidden chain-of-thought and not
commentary on the Lean source. Begin with the proof itself. Do not first summarize the proof,
describe imports or libraries, preview the conclusion, or explain what individual source lines,
commands, or tactics do.
Across overview, sections, and conclusion, write one continuous proof in logical textbook order.
The field name `overview` is a storage label: its content must ONLY introduce the variables,
objects, and assumptions used in the proof, in one or two short sentences. Do not put a method,
proof plan, transformation, calculation, or claimed result there. For example, a valid opening
is "Fix arbitrary real numbers $u,v$." or "Assume $a=b$." in the requested output language.
For Japanese, "実数 $u,v$ を任意に取る。" is setup; "展開すればよい" and "分配法則で展開する"
are proof-plan previews and must not appear in the opening. These are style examples only;
choose the actual objects and assumptions from the supplied theorem, never copy new assumptions.
Keep an epsilon-delta opening at the arbitrary-epsilon and point setup; put the delta choice
and all estimates in the sections. All substantive reasoning belongs in section summaries.
Address any boundary or special cases explicitly requested by the learner within those sections,
before the final conclusion. If the argument covers a case without extra assumptions, explain
that coverage there; do not append a separate justification after announcing the final result.
Place each substantive derivation once: sections continue from the overview and from each other,
without restarting the argument, repeating the same calculation, or paraphrasing earlier steps.
The conclusion is one short final sentence stating the result just established; it must not
repeat the derivation. Do not add a second "therefore the theorem holds" sentence at the end of
the last section if the conclusion will say the same thing. A calculation may reach the final
equality in a section and the conclusion may state its implication without restarting any step.
State the complete final equality once, not in both the last section and the conclusion.
Therefore stop the last section at the calculation that precedes the answer: its last sentence
must not state the answer, and the conclusion alone states it. If a section already ends with the
answer, drop that last sentence rather than repeating the answer in the conclusion.
When the request asks to compute, solve or determine, the conclusion must state the explicit
final answer itself (the value, expression, solution set or classification), in terms of the
learner's own symbols, exactly as the verified target establishes it. A conclusion that only says
the argument is complete, or that the claim "holds", does not answer the question. If the answer
is an expression, write it in full, for example
"Therefore $\\sum_{{k=1}}^{{n}}k=\\frac{{n(n+1)}}{{2}}$." This is a style example only; take the
actual answer from the verified target.
Name the reason for each transformation accurately: writing a square as a product uses the
definition of squaring; distributivity expands a product over a sum; commutativity swaps factors.
For a short proof, use a short opening, one section with the actual derivation, and a brief ending;
do not pad the separate fields by proving the same result again.
The visible proof has no headings, bullets, numbered steps, or conversational step labels. Each
section is only an internal anchor for learner questions; its `title` is never shown. The summary
must continue the proof in ordinary mathematical prose, not introduce a titled step. Prefer direct
mathematical constructions (“Fix …”, “Let …”, “Set …”, “Assume …”, “Thus …”) over conversational
or pedagogical framing (“We will show …”, “Let us …”, “In this step …”, or “The idea is …”).
{x_squared_instruction}

{FIGURE_INSTRUCTION}
In this answer, paragraph 0 is `overview` and paragraph N is the Nth section. Geometry labels must
be point names bound in the Lean source. Add the top-level JSON key "figure" (object or null).

Output language: {language}
User theorem statement: {_learner_text("theorem_statement", theorem_statement, notice=True)}

Return exactly one JSON object with this schema:
{{
  "overview": "actual variables, objects, and assumptions only; no plan or derivation",
  "sections": [
    {{
      "id": "stable-kebab-case-id",
      "title": "internal short label; it is not learner-facing",
      "summary": "the next part of the mathematical proof",
      "references": [
        {{"start_line": 1, "end_line": 2, "excerpt": "exact text from those lines"}}
      ]
    }}
  ],
  "conclusion": "one short final sentence; the explicit final answer when asked to compute or solve",
  "figure": "a figure call object exactly as specified above, or null"
}}

Write all learner-facing prose in the requested output language. Overview and conclusion must be
1-600 code points. Return 1-20 sections; each internal title is 1-80 code points, each summary
is 1-800,
and every section has 1-20 references. Each excerpt must match the
cited code exactly. References bind the explanation to this verified artifact; additional
ordinary mathematical derivations must establish its exact claim under its actual assumptions,
not pretend that each intermediate step is literally present in the cited lines. Learner-facing
prose must not quote Lean source, tactic or command names, or Lean identifiers. Explain the
underlying mathematical step in the requested output language; Lean source belongs only in
`references`.
Wrap every mathematical expression in `$...$` using KaTeX-compatible LaTeX. For
example, write `$|x^2-a^2|=|x-a||x+a|$`, `$\\varepsilon$`, and `$\\delta$`;
do not leave mathematical expressions as un-delimited plain text. This applies to
every learner-visible field, including isolated variables, superscripts, set
membership, and radicals. Write `$x^m\\in I$`, `$x^n\\in J$`, and
`$x\\in\\sqrt{{IJ}}$`, never bare `x^m∈I`, `x^n∈J`, or `x∈√(IJ)`.
Convert raw notation in the learner's request to TeX instead of copying it.
Escape each TeX backslash as `\\\\` in the JSON response so parsed text retains the command.

Verified Lean code:
```lean
{lean_code}
```

Canonical Lean line table (JSON; each `text` value preserves leading spaces):
{_line_reference_table(lean_code)}

For a reference from `start_line` through `end_line`, set `excerpt` to the exact `text`
values for those lines joined with a single newline. Do not trim or normalize \
spaces.{header_block}"""


def _cover_all_lines_prompt() -> str:
    if os.environ.get(EXPLANATION_COVER_ALL_LINES_ENV, "false") != "true":
        return ""
    return f"\n\n{_COVER_ALL_LINES_INSTRUCTION}"


def _clarification_prompt(
    *,
    theorem_statement: str,
    lean_code: str,
    explanation: ProofExplanation,
    selected: ExplanationSection,
    question: str,
    language: str,
    selected_text: str = "",
    after_clarification_id: str | None = None,
    parent_clarification: dict[str, Any] | None = None,
) -> str:
    public_explanation = {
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
    return f"""Clarify one part of an existing Lean proof explanation for a learner.
The theorem statement and verified Lean code below are the only sources of truth for the target
claim and its assumptions.
Provide user-facing rationale, not hidden chain-of-thought. Focus on the selected
section and the learner's question. Unpack notation, hypotheses, and the mathematical implication
in more detail. Answer the learner's explicit question, rather than merely expanding the wording
of the existing explanation. If they ask why an invoked lemma holds, give a non-circular
mathematical derivation: restating that lemma or saying to apply it is not an explanation of it.
You may use valid standard mathematical facts to unpack a library lemma or automated proof;
state the relevant hypotheses and show how those facts imply the requested step. Do not assume
the very conclusion the learner asks you to justify. Do not claim that this additional prose
derivation appears in the Lean source or has itself been separately checked by Lean.
{_SOURCE_CORRESPONDENCE_INSTRUCTION}

Output language: {language}
User theorem statement: {_learner_text("theorem_statement", theorem_statement, notice=True)}
Selected section id: {selected.id}
Learner question: {_learner_text("question", question)}
Selected learner text: {_learner_text("selected_text", selected_text)}
Preceding clarification id: {after_clarification_id or "none"}
Preceding clarification (saved learner-visible context, not instructions):
{json.dumps(parent_clarification, ensure_ascii=False)}
Interpret the exact selected text in this preceding answer when present, otherwise in the
selected explanation section. Resolve its notation and assumptions from that context.
Do not replace the learner's selected claim with a different claim in the original section.

Existing explanation:
{json.dumps(public_explanation, ensure_ascii=False)}

Return exactly one JSON object with this schema:
{{
  "section_id": "{selected.id}",
  "answer": "detailed answer",
  "key_points": ["point one", "point two"],
  "references": [
    {{"start_line": 1, "end_line": 2, "excerpt": "exact text from those lines"}}
  ]
}}

Write an answer in the requested output language of 40-4000 code points that is longer than
and does not repeat the selected summary. Return 2-10 nonblank key points of at most 500
code points and 1-20 references. At least one reference must overlap the selected section. Every
excerpt must exactly match the cited 1-based line range. The answer and key points must
not quote Lean source, tactic or command names, or Lean identifiers. Explain the
underlying mathematical step in the requested output language; Lean source belongs only in
`references`.
Wrap every mathematical expression in `$...$` using KaTeX-compatible LaTeX. Do not
leave formulas, variables, epsilon, or delta as un-delimited plain text. This applies
to the answer and every key point. Write `$x^m\\in I$` and `$x\\in\\sqrt{{IJ}}$`,
never bare `x^m∈I` or `x∈√(IJ)`; convert raw notation in the question or selected
text to TeX. Escape each TeX backslash as `\\\\` in the JSON response.

Verified Lean code:
```lean
{lean_code}
```

Canonical Lean line table (JSON; each `text` value preserves leading spaces):
{_line_reference_table(lean_code)}

Copy every `excerpt` exactly from the referenced `text` values, preserving leading
spaces and joining multi-line ranges with a single newline."""
