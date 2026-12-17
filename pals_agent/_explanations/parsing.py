"""Parsing and validation of model output: explanations, clarifications, references and learner
prose.

Moved without change from ``pals_agent/explanations.py`` (pals#493); ``pals_agent.explanations``
re-exports every name.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from pals_agent._explanations.claim_headers import _require_local_claim_headers
from pals_agent._explanations.instructions import (
    _BARE_LATEX_JSON_BACKSLASH_PATTERN,
    _EXCERPT_MEMBER_PATTERN,
    _LATIN_ABBREVIATIONS,
    _LEAN_QUALIFIED_IDENTIFIER_PATTERN,
    _LEAN_SOURCE_TERM_PATTERN,
)
from pals_agent._explanations.types import ExplanationSection, LeanLineReference
from pals_agent.prompt_safety import (
    MAX_PROBLEM_CHARS,
    UNTRUSTED_NOTICE,
    isolation_enabled,
    learner_text_violation,
    untrusted_block,
)

_COMPUTATION_REQUEST = re.compile(
    r"(?i)\b(?:compute|calculate|evaluate|find|determine|solve|what is|how many|simplify)\b"
    r"|求め|計算|いくつ|値は|解け|解を|求值|求出|计算|計算|求解|多少"
)
_FORMULA_WITH_VALUE = re.compile(r"\$[^$]*(?:=|\d)[^$]*\$")


def asks_for_value(theorem_statement: str) -> bool:
    """The request asks to find, compute or decide something, so the answer must be stated."""
    return _COMPUTATION_REQUEST.search(theorem_statement) is not None


# A deliberately narrow cue for the conclusion rule (v1 generation): the request itself orders a
# result ("求めよ", "compute ..."). Proof requests that merely contain a cue word ("いくつかの",
# "計算機を使わずに", "find ... を示せ", "determine whether") must not match, because a false
# match costs the learner a rewrite.
_RESULT_ORDER = re.compile(
    r"(?i)(?:求めよ|求めなさい|求めてください|求めて下さい|計算せよ|計算しなさい|計算してください"
    r"|を求め(?=[、，,])|を決定せよ|判定せよ|解け(?![るな])"
    # "n で表せ" orders a formula; 表せる/表せない/表せば/表せて are statements, not orders.
    r"|(?:で|を用いて|を使って)(?:表せ(?![るなばれたまてずぬん])|表し(?:なさい|てください|て下さい))"
    r"|\b(?:compute|calculate|evaluate|solve)\b|\bfind (?:the|all|every)\b|\bwhat is\b)"
)
_PROOF_ORDER = re.compile(r"(?i)\bprove\b|\bshow that\b|\bwhether\b")


def asks_for_explicit_result(theorem_statement: str) -> bool:
    """The request orders a result and is not a proof request."""
    return (
        _RESULT_ORDER.search(theorem_statement) is not None
        and _PROOF_ORDER.search(theorem_statement) is None
    )


# Any math span: the conclusion must state its result as a formula rather than only say that the
# proof is complete.
_ANY_FORMULA = re.compile(r"\$[^$]+\$")


def _parse_explanation(
    payload: dict[str, Any],
    lean_code: str,
    *,
    language: str = "ja",
    require_linear_ending: bool = False,
    strict_prose: bool = False,
    require_result_in_conclusion: bool = False,
    require_claim_headers: bool = False,
) -> tuple[str, tuple[ExplanationSection, ...], str]:
    _require_output_language(language)
    overview = _required_bounded_language_text(
        payload,
        "overview",
        minimum=1,
        maximum=600,
    )
    conclusion = _required_bounded_language_text(
        payload,
        "conclusion",
        minimum=1,
        maximum=600,
    )
    _reject_lean_source_terms(overview, "overview", strict=strict_prose, language=language)
    _reject_lean_source_terms(conclusion, "conclusion", strict=strict_prose, language=language)
    _reject_unsafe_learner_prose(overview, "overview")
    _reject_unsafe_learner_prose(conclusion, "conclusion")
    raw_sections = _required_list(payload, "sections")
    if not 1 <= len(raw_sections) <= 20:
        raise ValueError("sections must contain between 1 and 20 items")

    sections: list[ExplanationSection] = []
    seen_ids: set[str] = set()
    for raw_section in raw_sections:
        if not isinstance(raw_section, dict):
            raise TypeError("each explanation section must be an object")
        section_id = _required_text(raw_section, "id")
        if section_id in seen_ids:
            raise ValueError(f"duplicate explanation section id: {section_id}")
        seen_ids.add(section_id)
        references = _parse_references(raw_section, lean_code)
        title = _required_bounded_language_text(
            raw_section,
            "title",
            minimum=1,
            maximum=80,
        )
        summary = _required_bounded_language_text(
            raw_section,
            "summary",
            minimum=1,
            maximum=800,
        )
        _reject_lean_source_terms(title, "section title", strict=strict_prose, language=language)
        _reject_lean_source_terms(
            summary, "section summary", strict=strict_prose, language=language
        )
        _reject_unsafe_learner_prose(title, "section title")
        _reject_unsafe_learner_prose(summary, "section summary")
        sections.append(
            ExplanationSection(
                id=section_id,
                title=title,
                summary=summary,
                references=references,
            )
        )
    if strict_prose:
        _require_prose_language([overview, *(s.summary for s in sections), conclusion], language)
    if require_linear_ending:
        _reject_repeated_final_equation(sections[-1].summary, conclusion)
    if require_claim_headers:
        # New generations only: saved explanations are parsed without this rule and stay readable.
        _require_local_claim_headers(sections, lean_code)
    if require_result_in_conclusion and not _ANY_FORMULA.search(conclusion):
        # A conclusion such as "the claim has been confirmed" is not an answer. New generations
        # only: saved explanations are parsed without this rule and stay readable.
        raise ValueError(
            "The request asks for a result, so the conclusion must state the explicit result "
            "(the value, expression or decision) inside a $...$ formula, not only that the "
            "proof is complete."
        )
    return overview, tuple(sections), conclusion


_MATH_SPAN_PATTERN = re.compile(r"\$\$.*?\$\$|\$.*?\$|\\\(.*?\\\)|\\\[.*?\\\]", re.S)
# The share of the prose letters (math spans removed) that must be in the output language.
# Japanese prose is almost all kana and kanji (measured minimum over the regression set and the
# test fixtures: above 0.9); 0.3 tolerates names and a few Latin words but rejects English or
# Chinese prose, and kana must be at least 0.1 so that Chinese prose is not taken for Japanese.
_JA_SHARE, _JA_KANA_SHARE, _EN_SHARE, _ZH_SHARE = 0.3, 0.1, 0.6, 0.3
_MIN_PROSE_LETTERS = 8


def _require_prose_language(texts: list[str], language: str) -> None:
    """Reject an explanation with a field whose prose (outside math) is not in the language.

    Each field (overview, every section summary, conclusion) is judged on its own, so one
    English paragraph cannot hide inside a long Japanese explanation. This is a deterministic
    script check, deliberately coarse: it catches prose written in another language, not
    wording. A field with too little prose to judge is accepted.
    """
    for text in texts:
        prose = _MATH_SPAN_PATTERN.sub(" ", text)
        letters = [c for c in prose if unicodedata.category(c).startswith("L")]
        if len(letters) < _MIN_PROSE_LETTERS:
            continue
        total = len(letters)
        kana = sum(1 for c in letters if 0x3040 <= ord(c) <= 0x30FF)
        han = sum(1 for c in letters if 0x4E00 <= ord(c) <= 0x9FFF)
        latin = sum(1 for c in letters if c.isascii())
        ok = {
            "ja": (kana + han) / total >= _JA_SHARE and kana / total >= _JA_KANA_SHARE,
            "en": latin / total >= _EN_SHARE,
            "zh-Hans": han / total >= _ZH_SHARE and kana / total < _JA_KANA_SHARE / 2,
            "zh-Hant": han / total >= _ZH_SHARE and kana / total < _JA_KANA_SHARE / 2,
        }[language]
        if not ok:
            raise ValueError("explanation prose is not written in the requested output language")


def _reject_repeated_final_equation(last_section: str, conclusion: str) -> None:
    """Reject the observed double ending, without rewriting historical explanations.

    This is a narrow prose check, not a mathematical equivalence checker. Reusing an
    equation earlier in a derivation remains valid; only repeating the final complete
    equation in the ending is rejected. Semantic QA handles paraphrases and reasoning.
    """
    pattern = re.compile(r"\$\$([^$]+)\$\$|\$([^$]+)\$|\\\((.*?)\\\)|\\\[(.*?)\\\]", re.S)

    def normalized(match: re.Match[str]) -> str:
        formula = next(value for value in match.groups() if value is not None)
        return re.sub(r"\s+|\\(?:left|right)\b", "", formula)

    sections = list(pattern.finditer(last_section))
    if not sections:
        return
    final = normalized(sections[-1])
    if "=" not in final or len(final) < 5:
        return
    closing = re.compile(
        r"\s*(?:(?:である|が示された|が成り立つ|が成立する|となる)|"
        r"(?:holds|follows|is proved|as desired)|(?:成立|得证|得證))?[。.!！]?\s*",
        re.I,
    )
    if closing.fullmatch(last_section[sections[-1].end() :]) is None:
        return
    endings = list(pattern.finditer(conclusion))
    if (
        endings
        and normalized(endings[-1]) == final
        and closing.fullmatch(conclusion[endings[-1].end() :]) is not None
    ):
        raise ValueError(
            "The final equation is repeated in the last section and conclusion. "
            "End the section with the preceding calculation; state the result once in conclusion."
        )


def _parse_clarification(
    payload: dict[str, Any],
    *,
    lean_code: str,
    section_id: str,
    selected: ExplanationSection,
    language: str = "ja",
) -> tuple[str, tuple[str, ...], tuple[LeanLineReference, ...]]:
    if _required_text(payload, "section_id") != section_id:
        raise ValueError("clarification section_id does not match the requested section")
    _require_output_language(language)
    answer = _required_bounded_language_text(
        payload,
        "answer",
        minimum=40,
        maximum=4000,
    )
    _reject_lean_source_terms(answer, "clarification answer")
    raw_points = _required_list(payload, "key_points")
    if not 2 <= len(raw_points) <= 10:
        raise ValueError("key_points must contain between 2 and 10 items")
    key_points = tuple(
        _bounded_text_value(point, "key_points item", minimum=1, maximum=500)
        for point in raw_points
    )
    for point in key_points:
        _reject_lean_source_terms(point, "clarification key point")
    normalized_answer = _normalize_unicode_whitespace(answer)
    normalized_summary = _normalize_unicode_whitespace(selected.summary)
    if normalized_answer == normalized_summary or len(normalized_answer) <= len(normalized_summary):
        raise ValueError(
            "clarification answer must differ from and be longer than the selected summary"
        )
    references = _parse_references(payload, lean_code)
    if not any(
        _references_overlap(reference, selected_reference)
        for reference in references
        for selected_reference in selected.references
    ):
        raise ValueError("clarification must reference the selected Lean section")
    return answer, key_points, references


def _parse_references(
    payload: dict[str, Any],
    lean_code: str,
) -> tuple[LeanLineReference, ...]:
    raw_references = _required_list(payload, "references")
    if not 1 <= len(raw_references) <= 20:
        raise ValueError("references must contain between 1 and 20 Lean line ranges")
    references = tuple(_validated_reference(reference, lean_code) for reference in raw_references)
    return references


def _validated_reference(payload: Any, lean_code: str) -> LeanLineReference:
    if not isinstance(payload, dict):
        raise TypeError("each Lean reference must be an object")
    reference = _reference_from_mapping(payload)
    lines = lean_code.splitlines()
    if reference.start_line < 1 or reference.end_line < reference.start_line:
        raise ValueError("Lean reference line range is invalid")
    if reference.end_line > len(lines):
        raise ValueError("Lean reference points outside the verified Lean code")
    actual_excerpt = "\n".join(lines[reference.start_line - 1 : reference.end_line])
    if reference.excerpt != actual_excerpt:
        raise ValueError("Lean reference excerpt does not exactly match the verified code")
    return LeanLineReference(
        start_line=reference.start_line,
        end_line=reference.end_line,
        excerpt=actual_excerpt,
    )


def _reference_from_mapping(payload: dict[str, Any]) -> LeanLineReference:
    start_line = payload.get("start_line")
    end_line = payload.get("end_line")
    if type(start_line) is not int or type(end_line) is not int:
        raise TypeError("Lean reference line numbers must be integers")
    return LeanLineReference(
        start_line=start_line,
        end_line=end_line,
        excerpt=_required_exact_text(payload, "excerpt"),
    )


def _references_overlap(left: LeanLineReference, right: LeanLineReference) -> bool:
    return left.start_line <= right.end_line and right.start_line <= left.end_line


def _parse_json_object(raw_output: str) -> dict[str, Any]:
    stripped = raw_output.strip()
    if stripped.startswith("```"):
        first_newline = stripped.find("\n")
        last_fence = stripped.rfind("```")
        if first_newline >= 0 and last_fence > first_newline:
            stripped = stripped[first_newline + 1 : last_fence].strip()
    if not stripped.startswith("{"):
        raise json.JSONDecodeError("response does not contain a JSON object", stripped, 0)
    stripped = _repair_bare_latex_backslashes(stripped)
    decoder = json.JSONDecoder()
    try:
        value, end = decoder.raw_decode(stripped)
    except json.JSONDecodeError as exc:
        # Responses routinely contain LaTeX such as ``\varepsilon`` inside JSON strings.
        # A model may emit its single backslash without JSON-escaping it; repair only that
        # otherwise-invalid escape class, then apply the same strict JSON and schema checks.
        if "Invalid \\escape" not in exc.msg:
            raise
        repaired = re.sub(r'(?<!\\)\\(?!(?:["\\\\/bfnrt]|u[0-9A-Fa-f]{4}))', r"\\\\", stripped)
        value, end = decoder.raw_decode(repaired)
        stripped = repaired
    if stripped[end:].strip():
        raise json.JSONDecodeError("response contains text after the JSON object", stripped, end)
    if not isinstance(value, dict):
        raise TypeError("response JSON must be an object")
    return value


def _repair_bare_latex_backslashes(raw_json: str) -> str:
    """Repair a single TeX command slash before decoding.

    JSON permits `\\n` and `\\t`, while TeX commands such as `\\neq` and `\\text` begin with
    the same letters. Correctly escaped JSON backslashes and one-letter JSON escapes remain
    untouched. An excerpt holds Lean source, not TeX: there `\\n` before an unindented line
    such as `\\ntheorem` is the line break the prompt asks for.
    """
    parts: list[str] = []
    position = 0
    for excerpt in _EXCERPT_MEMBER_PATTERN.finditer(raw_json):
        parts.append(
            _BARE_LATEX_JSON_BACKSLASH_PATTERN.sub(r"\\\\", raw_json[position : excerpt.start()])
        )
        parts.append(excerpt.group(0))
        position = excerpt.end()
    parts.append(_BARE_LATEX_JSON_BACKSLASH_PATTERN.sub(r"\\\\", raw_json[position:]))
    return "".join(parts)


def _required_text(payload: dict[str, Any], key: str) -> str:
    value = payload[key]
    if not isinstance(value, str) or not _trim_unicode_whitespace(value):
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _required_exact_text(payload: dict[str, Any], key: str) -> str:
    value = payload[key]
    if not isinstance(value, str) or not _trim_unicode_whitespace(value):
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _required_list(payload: dict[str, Any], key: str) -> list[Any]:
    value = payload[key]
    if not isinstance(value, list):
        raise TypeError(f"{key} must be an array")
    return value


def _required_bounded_language_text(
    payload: dict[str, Any],
    key: str,
    *,
    minimum: int,
    maximum: int,
) -> str:
    value = payload[key]
    text = _bounded_text_value(value, key, minimum=minimum, maximum=maximum)
    return text


def _require_output_language(language: str) -> None:
    if language not in {"en", "ja", "zh-Hans", "zh-Hant"}:
        raise ValueError("output language is unsupported")


def _bounded_text_value(
    value: Any,
    label: str,
    *,
    minimum: int,
    maximum: int,
) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string")
    length = len(_trim_unicode_whitespace(value))
    if not minimum <= length <= maximum:
        raise ValueError(f"{label} must contain between {minimum} and {maximum} code points")
    return value


def _learner_text(label: str, text: str, *, notice: bool = False) -> str:
    """Legacy raw text, or an isolated data block when prompt isolation is enabled."""
    if not isolation_enabled():
        return text
    block = untrusted_block(label, text, max_chars=MAX_PROBLEM_CHARS)
    return f"\n{UNTRUSTED_NOTICE}\n{block}" if notice else f"\n{block}"


def _reject_unsafe_learner_prose(text: str, label: str) -> None:
    """With isolation on, learner prose must not echo our prompt or carry links and HTML."""
    if not isolation_enabled():
        return
    violation = learner_text_violation(text)
    if violation is not None:
        raise ValueError(f"{label} rejected by prompt safety: {violation}")


# Leaks that the fixed tactic list does not see. They are checked outside math, on generated
# explanations only (`strict`): a lowercase snake_case name (a library lemma such as
# `abs_add_le`), the words Lean / Mathlib, and a tactic written as a command at a line start.
# A snake_case name needs a lowercase word of two letters or more, so `x_0` and `a_n` do not
# match; English prose has no such token. "Lean" is rejected in every language: a learner
# proof has no reason to talk about the checker, and a claim of what Lean verified is the
# false statement the review is asked to catch.
_SNAKE_CASE_NAME_PATTERN = re.compile(r"(?<![A-Za-z0-9_])[a-z]{2,}(?:_[a-z0-9]+)+(?![A-Za-z0-9_])")
_LEAN_BRAND_PATTERN = re.compile(r"(?<![A-Za-z])(?:Lean|Mathlib)(?![A-Za-z])")
_TACTIC_COMMAND_LINE_PATTERN = re.compile(
    r"(?m)^[ \t]*(?:exact|apply|refine|intro|intros|constructor|obtain|specialize|unfold"
    r"|positivity|calc)\b(?=[ \t]*(?:$|[^A-Za-z \t]|[A-Za-z0-9_']+(?:[_.]|[ \t]*$)))"
)


def _reject_lean_source_terms(
    text: str, label: str, *, strict: bool = False, language: str = "ja"
) -> None:
    """Keep learner prose independent from the Lean implementation vocabulary."""
    _ = language
    if "`" in text:
        raise ValueError(f"{label} must not quote Lean source code")
    source_term = _LEAN_SOURCE_TERM_PATTERN.search(text)
    if source_term is not None:
        raise ValueError(f"{label} must not mention Lean tactic or command: {source_term.group(0)}")
    for qualified_identifier in _LEAN_QUALIFIED_IDENTIFIER_PATTERN.finditer(text):
        # "e.g." and "i.e." are ordinary English abbreviations, not namespaced identifiers.
        if qualified_identifier.group(0).lower() in _LATIN_ABBREVIATIONS:
            continue
        raise ValueError(
            f"{label} must not mention Lean identifier: {qualified_identifier.group(0)}"
        )
    if not strict:
        return
    # A line break written as \n before a word is read back as a literal backslash-n by the
    # JSON repair (it looks like a TeX command), so a command line is also looked for there.
    prose = _MATH_SPAN_PATTERN.sub(" ", text).replace("\\n", "\n")
    for pattern, kind in (
        (_SNAKE_CASE_NAME_PATTERN, "lemma name"),
        (_LEAN_BRAND_PATTERN, "checker name"),
        (_TACTIC_COMMAND_LINE_PATTERN, "tactic command"),
    ):
        leak = pattern.search(prose)
        if leak is not None:
            raise ValueError(f"{label} must not mention Lean {kind}: {leak.group(0).strip()}")


def _is_japanese_code_point(character: str) -> bool:
    code_point = ord(character)
    return (
        0x3040 <= code_point <= 0x309F
        or 0x30A0 <= code_point <= 0x30FF
        or 0x4E00 <= code_point <= 0x9FFF
    )


def _is_unicode_whitespace(character: str) -> bool:
    code_point = ord(character)
    return (
        0x0009 <= code_point <= 0x000D
        or code_point == 0x0020
        or code_point == 0x0085
        or code_point == 0x00A0
        or code_point == 0x1680
        or 0x2000 <= code_point <= 0x200A
        or code_point in {0x2028, 0x2029, 0x202F, 0x205F, 0x3000}
    )


def _trim_unicode_whitespace(value: str) -> str:
    start = 0
    end = len(value)
    while start < end and _is_unicode_whitespace(value[start]):
        start += 1
    while end > start and _is_unicode_whitespace(value[end - 1]):
        end -= 1
    return value[start:end]


def _normalize_unicode_whitespace(value: str) -> str:
    normalized: list[str] = []
    in_whitespace = False
    for character in value:
        if _is_unicode_whitespace(character):
            if normalized and not in_whitespace:
                normalized.append(" ")
            in_whitespace = True
            continue
        normalized.append(character)
        in_whitespace = False
    if normalized and normalized[-1] == " ":
        normalized.pop()
    return "".join(normalized)
