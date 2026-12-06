from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from pals_agent.nested_proof_explanation import _extract_trace, render_html, render_text
from pals_agent.proof_vocabulary import concept_phrase, declaration_term

_SOURCE = """import Lean

theorem composition_factor_properties {α β γ : Type} (f : α → β) (g : β → γ)
    (hi : Function.Injective (g ∘ f)) (hs : Function.Surjective (g ∘ f)) :
    Function.Injective f ∧ Function.Surjective g := by
  constructor
  · intro a b h
    exact hi (congrArg g h)
  · intro y
    obtain ⟨x, hx⟩ := hs y
    exact ⟨f x, hx⟩

theorem swap_cases (P Q : Prop) (h : P ∨ Q) : Q ∨ P := by
  rcases h with hp | hq
  · exact Or.inr hp
  · exact Or.inl hq

theorem inverse_conditions {α β : Type} (f : α → β) (g : β → α)
    (hl : Function.LeftInverse g f) (hr : Function.RightInverse g f)
    (hi : Function.Injective g) :
    ∃ k : β → α, Function.Injective k ∧ Function.LeftInverse k f ∧ Function.RightInverse k f := by
  exact ⟨g, hi, hl, hr⟩

theorem rewrite_in_order (a b c : Nat) (hab : a = b) (hbc : b = c) :
    a + b = c + c := by
  rw [hab, hbc]

theorem rewrite_hypothesis {α : Type} (a b c : α) (hab : a = b) (hac : a = c) :
    b = c := by
  rw [hab] at hac
  exact hac

theorem calculate_in_order {α : Type} (a b c d : α)
    (hab : a = b) (hbc : b = c) (hcd : d = c) : a = d := by
  calc
    a = b := hab
    _ = c := hbc
    _ = d := by rw [hcd]

theorem simplify_goal (x y : Nat) (h : x = y) : 0 + x = y := by
  simp
  exact h

theorem simplify_only_hypothesis (x y : Nat) (h : 0 + x = y) : x = y := by
  simp at h
  exact h

theorem simplify_actual_order (x : Nat) : 0 + (x + 0) = x := by
  simp

theorem simplify_two_sites (x y : Nat) : x + 0 = x ∧ 0 + y = y := by
  constructor
  · simp only [Nat.add_zero]
  · simp only [Nat.zero_add]

theorem simplify_same_line (x y : Nat) (h : x = y) : 0 + (x + 0) = y := by
  simp only [Nat.add_zero]; simp only [Nat.zero_add]
  exact h

theorem simplify_rejected_condition (b : Bool) (x : Nat) :
    (if b = true then x + 0 else x) = x := by
  simp only [if_pos, if_neg, Nat.add_zero, ite_self]

theorem simplify_permutation (x y : Nat) : x + y = y + x := by
  simp only [Nat.add_comm]

theorem simplify_under_backtracking (x : Nat) : x + 0 = x := by
  first
  | (have : 0 + x = x := by simp; fail "reject this branch")
  | exact Nat.add_zero x

theorem simplify_repeated_span (x y : Nat) (h : x = y) :
    (0 + x = y) ∧ (x + 0 = y) := by
  constructor <;> simp only [Nat.zero_add, Nat.add_zero] <;> exact h

def identityNat (x : Nat) := x

theorem identityNat_if (x : Nat) (_hx : 0 + x = x) : identityNat x = x := by
  rfl

theorem simplify_nested_discharge (x : Nat) : identityNat x = x := by
  simp only [identityNat_if, Nat.zero_add]

theorem simplify_after_unicode (x y : Nat) (h : x = y) : 0 + x = y := by
  have ź := h; simp only [Nat.zero_add]; exact ź

theorem simplify_shadowed_rule (x y : Nat) (h : x = y) : x + 1 = y + 1 := by
  have Nat.add_zero : x = y := h
  simp only [Nat.add_zero]

theorem simplify_reverse_rule (x : Nat) : x + 1 = Nat.succ x := by
  simp only [← Nat.succ_eq_add_one]

theorem choose_successor (n : Nat) : ∃ d : Nat, d = n + 1 ∧ n < d := by
  refine ⟨n + 1, rfl, ?_⟩
  exact Nat.lt_succ_self n

theorem postpone_witness (n : Nat) : ∃ d : Nat, d = n := by
  refine ⟨?_, ?_⟩
  · exact n
  · rfl

theorem simplify_using_hypothesis (x y : Nat) (h : 0 + x = y) : x = y := by
  simpa only [Nat.zero_add] using h

theorem simplify_before_using (n : Nat) : n = n := by
  simpa using (0 = 1)

theorem transitive_equality {α : Type} (a b c : α) (hab : a = b) (hbc : b = c) : a = c := by
  exact Eq.trans hab hbc

def Continuous {α β : Type} (_ : α → β) : Prop := True

theorem source_definition_keeps_its_name {α β : Type} (f : α → β)
    (h : Continuous f) : Continuous f := by
  exact h
"""


@pytest.mark.parametrize(
    ("term", "module", "arguments", "expected"),
    [
        ("Function.Injective", "Init.Core", ["f"], "f is injective"),
        ("Function.Surjective", "Init.Core", ["f"], "f is surjective"),
        ("Function.Bijective", "Mathlib.Logic.Function.Defs", ["f"], "f is bijective"),
        ("ContinuousAt", "Mathlib.Topology.Defs.Basic", ["f", "x"], "f is continuous at x"),
        ("Membership.mem", "Init.Prelude", ["x", "s"], "x ∈ s"),
        ("HasSubset.Subset", "Init.Prelude", ["s", "t"], "s ⊆ t"),
    ],
)
def test_concept_phrase(term: str, module: str, arguments: list[str], expected: str) -> None:
    fallback = expected if term in {"Membership.mem", "HasSubset.Subset"} else "Lean proposition"
    assert concept_phrase({"id": term, "module": module, "args": arguments}, fallback) == expected


@pytest.mark.parametrize(
    ("module", "arguments"),
    [
        ("PalsTraceInput", ["f", "x"]),
        ("MathlibUnverified.Topology", ["f", "x"]),
        ("Init.Core", ["f", "x"]),
        ("Mathlib.Topology.Defs.Basic", ["f"]),
    ],
)
def test_concept_phrase_requires_known_origin_and_arity(module: str, arguments: list[str]) -> None:
    evidence = {"id": "ContinuousAt", "module": module, "args": arguments}
    assert concept_phrase(evidence, "ContinuousAt f x") == "ContinuousAt f x"


def test_declaration_names_require_an_imported_module_with_the_right_root() -> None:
    assert declaration_term("Classical.em", "Init.Classical") == {
        "en": "Law of excluded middle",
        "ja": "排中律",
        "kind": "name",
        "moduleRoot": "Init",
    }
    assert declaration_term("Eq.trans", "Init.Prelude") == {
        "en": "transitivity of equality",
        "ja": "等号の推移性",
        "kind": "description",
        "moduleRoot": "Init",
    }
    assert declaration_term("Classical.em", "PalsTraceInput") is None
    assert declaration_term("Classical.em", "Mathlib.Logic.Basic") is None
    assert declaration_term("Eq.trans", "InitLookalike.Prelude") is None


@pytest.fixture(scope="module")
def vocabulary_source(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    configured = os.environ.get("PALS_NESTED_PROOF_TEST_LEAN")
    lean = configured or shutil.which("lean")
    if lean is None:
        pytest.skip("Lean is not installed")
    probe = subprocess.run(
        [lean, "--version"], capture_output=True, text=True, check=False, timeout=10
    )
    if not configured and probe.returncode != 0:
        pytest.skip("Lean toolchain is not available")
    assert probe.returncode == 0, probe.stderr
    source = tmp_path_factory.mktemp("proof-vocabulary") / "Vocabulary.lean"
    source.write_text(_SOURCE, encoding="utf-8")
    return source, lean


def _trace(vocabulary_source: tuple[Path, str], theorem: str) -> dict[str, Any]:
    source, lean = vocabulary_source
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pals_agent.nested_proof_explanation",
            str(source),
            theorem,
            "--lean",
            lean,
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    result: dict[str, Any] = json.loads(completed.stdout)
    return result


def test_real_lean_expands_function_vocabulary(vocabulary_source: tuple[Path, str]) -> None:
    trace = _trace(vocabulary_source, "composition_factor_properties")
    preamble = " ".join(trace["preamble"])
    assert "g ∘ f is injective" in preamble
    assert "g ∘ f is surjective" in preamble
    meanings = {binder["name"]: binder.get("concept") for binder in trace["statementBinders"]}
    assert meanings["hi"]["id"] == "Function.Injective"
    assert meanings["hs"]["id"] == "Function.Surjective"
    assert meanings["hi"]["args"] == ["g ∘ f"]
    assert meanings["hs"]["module"].split(".")[0] == "Init"


def test_real_lean_names_an_imported_equality_rule(vocabulary_source: tuple[Path, str]) -> None:
    trace = _trace(vocabulary_source, "transitive_equality")
    step = trace["root"]["children"][0]
    inference = step["inference"]
    assert inference["rule"] == "Eq.trans"
    assert inference["ruleModule"].split(".")[0] == "Init"
    assert inference["ruleOrigin"] == "imported"
    summary = trace["explanations"][step["id"]]
    assert "transitivity of equality" in summary
    assert "Eq.trans" not in summary


def test_real_lean_keeps_a_source_local_definition_symbolic(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "source_definition_keeps_its_name")
    preamble = " ".join(trace["preamble"])
    assumption = next(binder for binder in trace["statementBinders"] if binder["name"] == "h")
    assert not assumption.get("concept")
    assert "Continuous f" in preamble
    assert "f is continuous" not in preamble


def test_real_lean_keeps_disjunction_assumptions_in_their_own_branches(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "swap_cases")
    split = trace["root"]["children"][0]
    assert split["detailStatus"] == "opaque"
    assert [
        [binder["name"] for binder in branch["introducedBinders"]]
        for branch in split["goalTransitions"]
    ] == [["hp"], ["hq"]]
    assert trace["explanations"][split["id"]] == (
        "Case 1. Assume P. It remains to show that Q or P. "
        "Case 2. Assume Q. It remains to show that Q or P."
    )


def test_real_lean_reads_terms_beneath_exists_and_conjunction(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "inverse_conditions")
    assert trace["preamble"][-1] == (
        "We will show that there exists k of type β → α such that k is injective "
        "and k is a left inverse of f and k is a right inverse of f."
    )
    assert trace["statementConclusion"].startswith("∃ k,")
    assert "Function.LeftInverse" in trace["statementConclusion"]


def test_real_lean_gets_ordered_rewrite_terms(vocabulary_source: tuple[Path, str]) -> None:
    trace = _trace(vocabulary_source, "rewrite_in_order")
    step = trace["root"]["children"][0]
    assert [(item["before"], item["after"]) for item in step["rewriteSteps"]] == [
        ("a", "b"),
        ("b", "c"),
    ]
    assert "replace a with b" in trace["explanations"][step["id"]]
    assert "replace b with c" in trace["explanations"][step["id"]]


def test_real_lean_resolves_calc_placeholders(vocabulary_source: tuple[Path, str]) -> None:
    trace = _trace(vocabulary_source, "calculate_in_order")
    step = trace["root"]["children"][0]
    assert [child["claim"] for child in step["children"] if child["kind"] == "calcLink"] == [
        "a = b",
        "b = c",
        "c = d",
    ]


def test_real_lean_exposes_a_certified_goal_simplification(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_goal")
    step = trace["root"]["children"][0]
    certificate = step["certifiedSimplification"]
    assert certificate["before"] == "0 + x = y"
    assert certificate["after"] == "x = y"
    assert not certificate["closesGoal"]
    assert certificate["complete"]
    assert any(
        (rewrite["before"], rewrite["after"], rewrite["rule"]) == ("0 + x", "x", "Nat.zero_add")
        for rewrite in certificate["certificateSteps"]
    )
    assert step["detailStatus"] == "described"
    assert "reduces it to x = y" in trace["explanations"][step["id"]]


def test_real_lean_does_not_attribute_hypothesis_simp_to_goal(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_only_hypothesis")
    step = trace["root"]["children"][0]
    assert "certifiedSimplification" not in step
    assert step["simpRewriteTrace"]["location"] == "h"
    assert step["simpRewriteTrace"]["events"][0]["rule"] == "Nat.zero_add"
    assert "Simplify hypothesis h" in trace["explanations"][step["id"]]


def test_real_lean_keeps_rewritten_hypothesis_separate_from_goal(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "rewrite_hypothesis")
    step = trace["root"]["children"][0]
    rewrite = step["rewriteSteps"][0]
    assert rewrite["location"] == "hac"
    assert rewrite["goalBefore"] == "a = c"
    assert rewrite["goalAfter"] == "b = c"
    assert "hypothesis hac" in trace["explanations"][step["id"]]


def _proof_steps(nodes: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for node in nodes:
        yield node
        yield from _proof_steps(node["children"])


def test_real_lean_renders_the_observed_simp_order(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_actual_order")
    step = trace["root"]["children"][0]
    events = step["simpRewriteTrace"]["events"]
    assert [(event["rule"], event["before"], event["after"]) for event in events[:2]] == [
        ("Nat.add_zero", "x + 0", "x"),
        ("Nat.zero_add", "0 + x", "x"),
    ]
    assert "Nat.add_zero" not in step["certifiedSimplification"]["certificateLemmas"]
    wording = "Using Nat.add_zero, rewrite x + 0 as x."
    assert wording in render_text(trace)
    assert wording in render_html(trace)


def test_real_lean_keeps_simp_events_with_their_call(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_two_sites")
    steps = [node for node in _proof_steps(trace["root"]["children"]) if node["kind"] == "simp"]
    assert [[event["rule"] for event in node["simpRewriteTrace"]["events"]] for node in steps] == [
        ["Nat.add_zero", "eq_self"],
        ["Nat.zero_add", "eq_self"],
    ]


def test_real_lean_does_not_export_events_from_backtracking(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_under_backtracking")
    assert all("simpRewriteTrace" not in node for node in _proof_steps(trace["root"]["children"]))


def test_real_lean_distinguishes_simp_calls_on_one_line(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_same_line")
    steps = [node for node in _proof_steps(trace["root"]["children"]) if node["kind"] == "simp"]
    assert [[item["rule"] for item in step["simpRewriteTrace"]["events"]] for step in steps] == [
        ["Nat.add_zero"],
        ["Nat.zero_add"],
    ]


def test_real_lean_does_not_export_failed_simp_conditions(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_rejected_condition")
    step = trace["root"]["children"][0]
    rules = [item["rule"] for item in step["simpRewriteTrace"]["events"]]
    assert "Nat.add_zero" in rules and "ite_self" in rules
    assert "if_pos" not in rules and "if_neg" not in rules


def test_real_lean_does_not_export_rejected_permutations(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_permutation")
    step = trace["root"]["children"][0]
    rewrites = step["simpRewriteTrace"]["events"]
    assert [event["rule"] for event in rewrites] == ["Nat.add_comm", "eq_self"]


def test_real_lean_omits_ambiguous_repeated_simp_span(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_repeated_span")
    assert all("simpRewriteTrace" not in node for node in _proof_steps(trace["root"]["children"]))


def test_real_lean_keeps_discharge_rewrites_out_of_the_main_trace(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_nested_discharge")
    rules = [item["rule"] for item in trace["root"]["children"][0]["simpRewriteTrace"]["events"]]
    assert "identityNat_if" in rules
    assert "Nat.zero_add" not in rules


def test_real_lean_locates_simp_after_unicode_on_the_same_line(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_after_unicode")
    simp = next(node for node in _proof_steps(trace["root"]["children"]) if node["kind"] == "simp")
    assert simp["source"] == "simp only [Nat.zero_add]"
    assert simp["simpRewriteTrace"]["events"][0]["rule"] == "Nat.zero_add"


def test_real_lean_does_not_attribute_shadowed_simp_argument_to_an_import(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_shadowed_rule")
    step = next(node for node in _proof_steps(trace["root"]["children"]) if node["kind"] == "simp")
    event = step["simpRewriteTrace"]["events"][0]
    assert (event["rule"], event["before"], event["after"]) == ("Nat.add_zero", "x", "y")
    assert event["ruleKind"] in {"argument", "local"}
    assert "ruleModule" not in event


def test_real_lean_records_a_reversed_simp_rule(vocabulary_source: tuple[Path, str]) -> None:
    trace = _trace(vocabulary_source, "simplify_reverse_rule")
    event = trace["root"]["children"][0]["simpRewriteTrace"]["events"][0]
    assert (event["rule"], event["direction"]) == ("Nat.succ_eq_add_one", "backward")


def test_real_lean_names_a_witness_with_its_remaining_goal(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "choose_successor")
    step = trace["root"]["children"][0]
    assert step["existentialWitnesses"] == [{"name": "d", "type": "Nat", "value": "n + 1"}]
    assert "Choose d = n + 1." in trace["explanations"][step["id"]]
    assert any(goal["conclusion"] == "n < n + 1" for goal in step["witnessGoals"])


def test_real_lean_does_not_name_witnesses_assigned_by_a_later_step(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "postpone_witness")
    assert "existentialWitnesses" not in trace["root"]["children"][0]


def test_real_lean_reports_the_source_of_simpa(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_using_hypothesis")
    step = trace["root"]["children"][0]
    evidence = step["certifiedSimpa"]
    assert (evidence["source"], evidence["goal"], evidence["commonForm"]) == (
        "0 + x = y",
        "x = y",
        "x = y",
    )
    text = trace["explanations"][step["id"]]
    assert "0 + x = y" in text and "x = y" in text


def test_real_lean_does_not_claim_to_use_a_term_ignored_by_simpa(
    vocabulary_source: tuple[Path, str],
) -> None:
    trace = _trace(vocabulary_source, "simplify_before_using")
    step = trace["root"]["children"][0]
    assert "certifiedSimpa" not in step
    assert "0 = 1" not in trace["explanations"][step["id"]]


_LINARITH_SOURCE = """import Mathlib.Data.Real.Basic
import Mathlib.Tactic.Linarith

theorem inconsistent_linear_system (x y : ℝ) (h₁ : x + y = 1) (h₂ : 2 * x + 2 * y = 3)
    (irrelevant : x = x) : False := by
  linarith only [h₁, h₂]

theorem recover_linear_system (x y : ℝ) (h₁ : 3 * x + 2 * y = 7) (h₂ : x - y = -1) :
    x = 1 ∧ y = 2 := by
  constructor <;> linarith

theorem nonlinear_square_nonnegative (x : ℝ) : 0 ≤ x ^ 2 := by
  nlinarith [sq_nonneg x]
"""


@pytest.fixture
def linarith_trace(
    tmp_path: Path, vocabulary_source: tuple[Path, str]
) -> Callable[[str], dict[str, Any]]:
    workspace = os.environ.get("PALS_NESTED_PROOF_TEST_MATHLIB_WORKSPACE")
    if not workspace:
        pytest.skip("A pinned Mathlib workspace is needed for native linarith certificates")
    _, lean = vocabulary_source
    source = tmp_path / "LinarithCertificate.lean"
    source.write_text(_LINARITH_SOURCE, encoding="utf-8")

    def extract(theorem: str) -> dict[str, Any]:
        return _extract_trace(
            lean, source, theorem, lake=str(Path(lean).with_name("lake")), cwd=Path(workspace)
        )

    return extract


def test_real_linarith_uses_only_the_certificate_premises(
    linarith_trace: Callable[[str], dict[str, Any]],
) -> None:
    trace = linarith_trace("inconsistent_linear_system")
    step = trace["root"]["children"][0]
    certificate = step["linarithCertificate"]
    branch = certificate["branches"][0]
    assert certificate["complete"]
    assert "assumption" not in branch
    coefficients = {term["coefficient"] for term in branch["terms"]}
    assert coefficients == {1, 2}
    assert {h["name"] for term in branch["terms"] for h in term["hypotheses"]} == {"h₁", "h₂"}
    assert "0 < 0" in render_text(trace)
    assert "0 &lt; 0" in render_html(trace)


def test_real_linarith_keeps_equalities_and_contradiction_branches_distinct(
    linarith_trace: Callable[[str], dict[str, Any]],
) -> None:
    trace = linarith_trace("recover_linear_system")
    certificates = [
        node["linarithCertificate"]
        for node in _proof_steps(trace["root"]["children"])
        if "linarithCertificate" in node
    ]
    assert [value["goal"] for value in certificates] == ["x = 1", "y = 2"]
    assert [{branch["assumption"] for branch in value["branches"]} for value in certificates] == [
        {"x < 1", "1 < x"},
        {"y < 2", "2 < y"},
    ]

    for value in certificates:
        for branch in value["branches"]:
            assert [term["coefficient"] for term in branch["terms"] if term["fromAssumption"]] == [
                5
            ]


def test_real_nlinarith_recovers_the_nonlinear_contradiction_certificate(
    linarith_trace: Callable[[str], dict[str, Any]],
) -> None:
    trace = linarith_trace("nonlinear_square_nonnegative")
    certificates = [
        node["linarithCertificate"]
        for node in _proof_steps(trace["root"]["children"])
        if "linarithCertificate" in node
    ]
    assert len(certificates) == 1
    assert certificates[0]["complete"]
    branch = certificates[0]["branches"][0]
    assert branch["contradiction"] == "0 < 0"
    assert "x ^ 2" in branch["combination"]
    assert any(
        evidence["rule"] == "sq_nonneg"
        for term in branch["terms"]
        for evidence in term.get("derivation", ())
    )
