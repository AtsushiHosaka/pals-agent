"""Prompt instruction texts and the epsilon-delta checklist table shared by writer and reviewer.

Moved without change from ``pals_agent/explanations.py`` (pals#493); ``pals_agent.explanations``
re-exports every name.
"""

from __future__ import annotations

import re

_LEAN_SOURCE_TERM_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_\\])(?:"
    # Keep only terms that are recognisably Lean-specific in ordinary learner prose.
    # English mathematical explanations legitimately use words such as "let", "left",
    # "right", "continuity", and "theorem". A preceding backslash is a TeX command: `\\omega`
    # is a Greek letter, not the Lean tactic.
    r"aesop|all_goals|field_simp|gcongr|infer_instance|linarith|native_decide|"
    r"nlinarith|norm_cast|norm_num|omega|rcases|rfl|ring_nf|rw|simpa|simp|subst|tauto"
    r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_LEAN_QUALIFIED_IDENTIFIER_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+(?![A-Za-z0-9_])"
)
_LATIN_ABBREVIATIONS = frozenset({"e.g", "i.e"})
_BARE_LATEX_JSON_BACKSLASH_PATTERN = re.compile(
    r'(?<!\\)\\(?=(?:[A-Za-z]{2,}|(?!["\\\\/bfnrt]|u[0-9A-Fa-f]{4})))'
)
_EXCERPT_MEMBER_PATTERN = re.compile(r'"excerpt"\s*:\s*"(?:[^"\\]|\\.)*"', re.S)
_STATED_CONVENTION_INSTRUCTION = """A convention stated in the user theorem statement (for
example a line beginning with "Conventions:", or that the natural numbers start at 1, or that
0^0 = 1) is a premise of the claim. The proof may use it directly, and justifying a step by that
convention or by the corresponding definition is valid, not a wrong reason. A convention changes
only the notion it names; every other definition keeps its standard meaning. Apply a convention
exactly to the case it governs: for example, 0^0 = 1 settles only the base 0. When standard texts
differ on whether a fact is a definition or a theorem (for example a^0 = 1 for a nonzero base),
citing either is valid and is not a wrong justification."""
_NONSTANDARD_DEFINITION_INSTRUCTION = """A definition or notation that is not standard in the
learner's setting, and that the user theorem statement does not itself define, must be
justified in the first section: say why it is the right definition, starting from the standard
object it comes from. For example, when an exponent is defined by exp(x ln k), derive that from
the power series of the exponential and show where a stated relation such as a square being zero
truncates the series; when a product on a new kind of number is used, state its rule before
using it. Give the justification once, in a sentence or two, and use the definition afterwards.
Do not explain a standard definition or fact that the learner's course already uses (for example
the epsilon-delta definition of continuity, the definition of a limit, or the group axioms), and
do not add a definition step when the proof uses only standard notation."""
_SOURCE_CORRESPONDENCE_INSTRUCTION = """Source correspondence has two different granularities.
When the source explicitly contains intermediate equalities or facts in calc, have, or rewrite
steps, organize the mathematical paragraphs around those actual steps and cite the narrowest
line ranges that establish them. Explain each step's mathematical justification accurately.
When a single automated command establishes a whole equality, its line is a coarse anchor for
that result, not evidence that the prose's intermediate calculations occurred in that order.
For example, ring establishes a polynomial equality by normalization of both sides. Ordinary
expansion and collection of terms can explain why the equality is true, but they are a
mathematical derivation for the learner, not a recorded trace of that command's internals.
No tactic execution trace or intermediate tactic states are supplied here. Do not infer them,
or multiply references to one automated line into claims of separately verified source steps.
Group a short mathematical derivation supported by one automated line into one section when
possible. Longer mathematical exposition may share that coarse reference without implying a
finer correspondence. Do not fabricate intermediate Lean lines or replace the verified code.
Mathematical prose need not name the command or discuss implementation details; distinguish
the derivation from an execution trace by making no claims about unseen internal operations.
Keep each argument in its stated number domain. If integer coefficients (for example Bezout
coefficients) are introduced for a claim about natural-number divisibility, first derive an
integer quotient, then justify that it is nonnegative before calling it a natural quotient.
Do not apply closure of natural-number divisibility under multiplication by a negative integer.
"""
# Default off (pals#232): when PALS_EXPLANATION_COVER_ALL_LINES_ENABLED=true the explanation prompt
# also asks that no block of the proof body is left out of every section's references. Prompt only:
# nothing is validated or rejected differently, and with the flag off the prompt is unchanged.
EXPLANATION_COVER_ALL_LINES_ENV = "PALS_EXPLANATION_COVER_ALL_LINES_ENABLED"
_COVER_ALL_LINES_INSTRUCTION = (
    "Coverage of the proof body: the references of all sections together should reach every\n"
    "non-blank line of the proof after the theorem statement (imports and the statement itself\n"
    "need no reference). Do not leave an entire step, calc chain, or tactic block between two\n"
    "cited ranges uncited. When a section explains a step, cite that step from its first line to\n"
    "its last line, including the calc steps and nested tactic lines that belong to it; the\n"
    "narrowest range instruction applies within a step, not to skipping steps. If a block has no\n"
    "mathematical content to explain, such as a routine simplification, cite it together with the\n"
    "adjacent step it supports instead of dropping it. Never invent an explanation for a line\n"
    "only to cite it, and never attach a reference to prose that does not discuss those lines."
)
# Added to explanation prompts only, and only when the source has such a header (pals#232).
_CLAIM_HEADER_INSTRUCTION = (
    """For every multi-line local have declaration, include its complete claim
header in one section's references, together with the lines supporting that section. Do not cite
only the final tactic while omitting the claim it establishes. The required header ranges are
listed below the source line table. Use the smallest faithful ranges that include those headers;
do not fabricate prose for an unrelated line or claim that one automated line records unseen
intermediate states."""
)


# Required elements of an epsilon-delta proof that x² is continuous. This table is the single
# source: the review prompt and its response format, the decision, and the generation prompt
# all read it, so what is asked of the writer and of the reviewer cannot drift apart.
# (id, requirement, how the element fails). A requirement is what must hold; the reviewer
# alone also gets the failure text. The two catch-alls at the end have no requirement for the
# writer and take status ok or wrong only.
_EPSILON_DELTA_ELEMENTS: tuple[tuple[str, str, str], ...] = (
    (
        "epsilon_arbitrary",
        "an arbitrary positive epsilon is introduced.",
        "",
    ),
    (
        "point_fixed",
        "an arbitrary real point a is fixed (not one particular number), and x with "
        "|x-a|<delta is taken.",
        "",
    ),
    (
        "delta_positive_justified",
        "delta>0 is stated, or is evident from the definition of delta (a minimum of positive "
        "quantities, a quotient of positive quantities, ...).",
        "Only a definition whose positivity is not evident (for example delta=epsilon-|a| or "
        "delta=1-epsilon), given with no reason, is missing.",
    ),
    (
        "delta_bounded_by_one",
        "|x-a|<1 follows from |x-a|<delta: delta is defined as a minimum with 1 (then delta<=1 "
        "is evident and needs no further word), or the proof uses an equivalent mechanism, or a "
        "construction that needs no bound by 1 (for example delta=sqrt(a²+epsilon)-|a| with "
        "|x+a|<=|x-a|+2|a|).",
        "If delta is not defined with a minimum with 1 and there is no equivalent mechanism, a "
        "claim such as |x-a|<1 or |x|<|a|+1 has no basis: missing. A delta that is enlarged "
        "(delta plus 1, twice delta) while still claimed to be at most 1, or an extra "
        "assumption on x that delta does not imply, is wrong.",
    ),
    (
        "delta_depends_on_point_and_epsilon",
        "delta is an explicit formula in epsilon and a (a named constant standing for such an "
        "expression counts).",
        "A delta that ignores a (for example min(1, epsilon)) or is a fixed number fails.",
    ),
    (
        "factorization",
        "|x²-a²| is factored as |x-a||x+a|.",
        "A sum instead of a product, or another function such as x³, fails.",
    ),
    (
        "sum_bound",
        "an upper bound for |x+a| that the final estimate uses (for example |x+a|<2|a|+1, "
        "|x+a|<=2(|a|+1), or |x+a|<=|x-a|+2|a|; any constant that is large enough for the "
        "estimate is fine) is derived: its basis (the triangle inequality, with |x-a|<1 or "
        "|x|<|a|+1) is in the text, or is one evident step because the text has just stated "
        "|x|<|a|+1 (or |x-a|<1) or writes |x+a|=|2a+(x-a)|. The bound that is derived must "
        "imply the bound the final estimate uses. If that bound is written through a named "
        "constant (C=2|a|+1), the definition of C must be large enough for it.",
        "A bound asserted with no basis at all, where the step to it is not evident, is missing. "
        "Deriving a weaker bound but concluding a stronger one is wrong (|x+a|<1+2|a| does not "
        "give |x+a|<|a|+1, so it does not give |x+a|<C for C=|a|+1).",
    ),
    (
        "final_inequality",
        "the chain of inequalities ends at epsilon (or a fixed multiple of epsilon such as 2 "
        "epsilon; it may end in an equality such as `= ε`), and every inequality the text "
        "asserts anywhere, about delta or about any other quantity, is true. The step from "
        "delta to epsilon (delta*K<=epsilon when delta<=epsilon/K, where K is the constant that "
        "multiplies |x-a| in the estimate, for example K=2|a|+1, K=2(|a|+1) or K=2|a|+3) is "
        "evident from the definition of the minimum. For a named constant, every inequality that "
        "uses it must be true for its definition.",
        "Check first that the chain reaches epsilon: one that stops at delta (it ends at "
        "delta(2|a|+1)) or at another quantity is missing. Then check that every asserted "
        "inequality is true: a false one is wrong, for example delta<=epsilon/(2|a|+1) claimed "
        "for delta=min(1, epsilon/(|a|+1)), |x+a|<C for C=|a|+1 after only |x+a|<1+2|a|, or a "
        "chain ending in epsilon+1. A true claim that is only a fixed multiple of epsilon "
        "(|x²-a²|<2 epsilon for delta=min(1, epsilon/(|a|+1))) is fine.",
    ),
    (
        "conclusion",
        "continuity at a is concluded, hence everywhere because a is arbitrary.",
        "",
    ),
    (
        "presentation",
        "",
        "Status is ok or wrong only. Wrong when the opening previews the proof plan or the "
        "conclusion, the text shows section headings, bullets or numbered steps, the same "
        "calculation is written twice, a mathematical expression is outside $...$, or Lean "
        "tactics or identifiers are mentioned. A general fact stated first and then applied "
        "is not a repetition.",
    ),
    (
        "other_defect",
        "",
        "Status is ok or wrong only. Wrong only for one of these three, each shown by a "
        "specific sentence of the text: a false mathematical claim (a wrong assertion about "
        "another function or property, not a step that is merely not spelled out); a false claim "
        "about what Lean verified (such as that each inequality was separately verified by Lean); "
        "circular reasoning (the conclusion is assumed). The output language and the Lean line "
        "references are checked elsewhere: do not judge them. Ok if there is none.",
    ),
)
EPSILON_DELTA_CHECK_IDS = tuple(element[0] for element in _EPSILON_DELTA_ELEMENTS)
# Elements that cannot be "missing": they judge what the text says, not what it lacks.
_OK_OR_WRONG_ONLY = frozenset({"presentation", "other_defect"})
# Core elements are the mathematics of the proof: one sample's report is enough to reject.
# The catch-alls are where a reviewer invents defects, so every sample has to report them.
_AND_IDS = _OK_OR_WRONG_ONLY
EPSILON_DELTA_CORE_IDS = tuple(i for i in EPSILON_DELTA_CHECK_IDS if i not in _AND_IDS)
_EPSILON_DELTA_CHECK_DEFINITIONS = {
    check_id: " ".join(part for part in (requirement, failure) if part)
    for check_id, requirement, failure in _EPSILON_DELTA_ELEMENTS
}
# Evident facts need no word of justification (the proof is already verified by Lean).
_EVIDENT_FACTS = (
    "a minimum or quotient of positive numbers is positive; each argument of a minimum bounds "
    "it from above (so delta<=1 and delta<= the second argument); the triangle inequality; "
    "the difference of squares; cancelling a stated bound ((epsilon/C)C=epsilon)"
)


def _review_requirement(checklist_ids: tuple[str, ...]) -> str:
    return (
        """EPSILON-DELTA REQUIREMENT. The learner asked why x² is continuous, so the explanation
must itself be an epsilon-delta proof of continuity, not an appeal to a continuity theorem.
Judge the mathematics, never the notation. Your decision is computed from the checklist
below, one entry per id; your `approved` field is ignored.
Checklist (give every id exactly once):
"""
        + "\n".join(
            f"- {check_id}: {_EPSILON_DELTA_CHECK_DEFINITIONS[check_id]}"
            for check_id in checklist_ids
        )
        + f"""
Status. The proof is already verified by Lean: ask only whether the argument is
mathematically sound and complete, not whether every evident fact is spelled out. "ok": the
element is stated, or is evident from the definitions in the text and brief standard facts,
which need no word of justification: {_EVIDENT_FACTS}. "missing": the element is absent,
or it is not evident and the text gives no reason. "wrong": the text states something
false for that element. Every "missing" or "wrong" entry should have a `note` saying what is
missing or wrong (a failed entry without one still counts); its `quote` (a short excerpt of
the relevant sentence) is optional.
"""
        + """Never mark an element missing or wrong because of notation or phrasing:
\\frac or \\dfrac,
\\lvert or \\vert, \\min or \\operatorname{min}, ≤ or \\leq or \\leqslant, spacing commands,
|(x-a)(x+a)|, "delta is positive" in words, epsilon>0 before or after the point or in
display math, any variable names for the point and the variable, braces or parentheses for
the minimum, mixing | | with \\lvert \\rvert, any other correct choice of delta (for example
epsilon/(2(|a|+1))), x introduced explicitly or implicitly, sized delimiters (\\bigl \\bigr
\\Bigl \\Bigr \\left \\right), multi-line layouts (aligned, align*, array), a named constant for
a bound (C=2|a|+1, defined first and used in place of the expression), a general identity
with other variable names (|u²-v²|=|u-v||u+v|) stated before it is applied. Style, level of
detail, how explicit a step is, and the order of presentation are never grounds either. The
opening's notation, wording and word order are not presentation defects.
"""
    )


_EPSILON_DELTA_REVIEW_REQUIREMENT = _review_requirement(EPSILON_DELTA_CHECK_IDS)
# What the writer is told, from the same table: the requirement of every proof element.
_EPSILON_DELTA_WRITER_ELEMENTS = "\n".join(
    f"- {requirement}" for _check_id, requirement, _ in _EPSILON_DELTA_ELEMENTS if requirement
)
_LEGACY_RESPONSE_FORMAT = """Return exactly one JSON object and no surrounding text:
{"approved": true, "rationale": "a concise review reason"}
or
{"approved": false, "rationale": "a concise review reason"}"""


def _checklist_response_format(checklist_ids: tuple[str, ...]) -> str:
    catch_alls = [i for i in checklist_ids if i in _OK_OR_WRONG_ONLY]
    return (
        """Return exactly one JSON object and no surrounding text, with every checklist id once:
{"rationale": "a concise review reason", "checks": [
"""
        + ",\n".join(
            f'  {{"id": "{check_id}", "status": "ok", "quote": "", "note": ""}}'
            for check_id in checklist_ids
        )
        + """
]}
Every status above is only a placeholder: judge each element on its own. `status` is "ok",
"""
        + '"missing" or "wrong"'
        + (f' ("ok" or "wrong" for {" and ".join(catch_alls)})' if catch_alls else "")
        + """; `note` says in a few
words what is missing or wrong."""
    )


_CHECKLIST_RESPONSE_FORMAT = _checklist_response_format(EPSILON_DELTA_CHECK_IDS)


# pals#672: the reviewer approved a wrong value that the verified theorem does not mention
# (det = -2 for -1). Added only when the request orders a result; proof requests are unchanged.
_STATED_VALUE_CHECK = """Final check of stated values (the request orders a result). Before
deciding, calculate the requested result yourself from the question, without reusing the
candidate's numbers. Then compare it with every value stated in the sections and in
explanation.conclusion, including values that the verified theorem does not mention. Write the
JSON with "rationale" first and "approved" second, and begin rationale with your own calculation.
Set approved to false when a stated value or equality is false. A value left unstated, an
equivalent form or a different order is not false, so this check does not reject it."""
