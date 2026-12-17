"""pals#672: the output review redoes stated values only when the request orders a result."""

from __future__ import annotations

import pytest

from pals_agent.explanations import (
    ExplanationSection,
    LeanLineReference,
    ProofClarification,
    ProofExplanation,
    _output_review_prompt,
)

LEAN = """import Mathlib

theorem add_zero_nat (n : Nat) : n + 0 = n := by
  simp"""
_REFERENCE = LeanLineReference(start_line=4, end_line=4, excerpt="  simp")
_EXPLANATION = ProofExplanation(
    overview="自然数 $n$ を固定します。",
    sections=(
        ExplanationSection(id="s1", title="t", summary="計算します。", references=(_REFERENCE,)),
    ),
    conclusion="よって $n+0=n$ です。",
    model="m",
    provider="p",
    prompt="private",
    raw_model_output="private",
    elapsed_ms=1,
)
_MARKER = "Final check of stated values"


def _prompt(statement: str, **kwargs) -> str:
    return _output_review_prompt(
        theorem_statement=statement,
        lean_code=LEAN,
        explanation=_EXPLANATION,
        language="ja",
        **kwargs,
    )


def test_result_request_gets_the_stated_value_check() -> None:
    prompt = _prompt("行列式は $0$ か。計算して判定せよ。")

    assert (
        prompt.index("Return exactly one JSON object")
        < prompt.index(_MARKER)
        < prompt.index("User theorem statement:")
    )


@pytest.mark.parametrize("statement", ["n + 0 = n を示せ。", "Prove that n + 0 = n."])
def test_proof_request_is_unchanged(statement: str) -> None:
    assert _MARKER not in _prompt(statement)


def test_clarification_review_is_unchanged() -> None:
    clarification = ProofClarification(
        section_id="s1",
        question="なぜですか。",
        answer="定義からです。",
        key_points=("定義です。",),
        references=(_REFERENCE,),
        model="m",
        provider="p",
        prompt="private",
        raw_model_output="private",
        elapsed_ms=1,
    )

    assert _MARKER not in _prompt("$n+0$ を求めよ。", clarification=clarification)
