from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from pals_agent.nested_proof_explanation import build_trace, render_html

_REAL_PROOF = """import Lean

-- Proof of the nonexistence of a greatest natural number (自然数).
theorem no_greatest_nat : ¬ ∃ bound : Nat, ∀ n : Nat, n ≤ bound := by
  intro h
  obtain ⟨bound, hBound⟩ := h
  have nextTooLarge : ¬ bound + 1 ≤ bound := by
    have strict : bound < bound + 1 := by
      exact Nat.lt_succ_self bound
    exact Nat.not_le.mpr strict
  exact nextTooLarge (hBound (bound + 1))

theorem sum_bound (a b : Nat) (h : a + b ≤ a) : b = 0 := by
  omega
"""

_INJECTIVITY_PROOFS = """import Lean

theorem composition_injective {α β γ : Type} (f : α → β) (g : β → γ)
    (hf : Function.Injective f) (hg : Function.Injective g) :
    Function.Injective (g ∘ f) := by
  intro x y h
  apply hf
  apply hg
  exact h

theorem plain_implication {p q : Prop} (injective : p → q) (hp : p) : q := by
  apply injective
  exact hp
"""

_TRANSPORT_PROOFS = """import Lean

/-- This helper can be used alongside the **Unrelated lemma**. -/
theorem transport_claim {α : Type} {P : α → Prop} {x y : α}
    (hxy : x = y) (hx : P x) : P y := hxy ▸ hx

/-- **Equality transport lemma**: Transport a claim along an equality. -/
theorem documented_transport {α : Type} {P : α → Prop} {x y : α}
    (hxy : x = y) (hx : P x) : P y := hxy ▸ hx

theorem transport_by_exact {α : Type} {P : α → Prop} {x y : α}
    (hxy : x = y) (hx : P x) : P y := by
  exact transport_claim hxy hx

theorem transport_by_apply {α : Type} {P : α → Prop} {x y : α}
    (hxy : x = y) (hx : P x) : P y := by
  apply transport_claim (x := x)
  · exact hxy
  · exact hx

theorem transport_with_data_goal {α : Type} {P : α → Prop} {x y : α}
    (hxy : x = y) (hx : P x) : P y := by
  apply transport_claim
  · exact hxy
  · exact hx

theorem transport_using_documented_lemma {α : Type} {P : α → Prop} {x y : α}
    (hxy : x = y) (hx : P x) : P y := by
  exact documented_transport hxy hx
"""

_ASSUMPTION_CHAIN = """
theorem compose_predicate_implications {α : Type} (P Q R : α → Prop)
    (hPQ : ∀ x, P x → Q x) (hQR : ∀ x, Q x → R x) :
    ∀ x, P x → R x := by
  intro x hx
  have bridge : Q x → R x := by
    intro hq
    exact hQR x hq
  have hqx : Q x := hPQ x hx
  exact bridge hqx
"""


def _span(source: str, excerpt: str) -> dict[str, int]:
    excerpt_bytes = excerpt.encode()
    start = source.encode().index(excerpt_bytes)
    return {"start": start, "end": start + len(excerpt_bytes)}


def _raw_node(
    source: str,
    tactic: str,
    excerpt: str,
    *,
    children: list[dict[str, Any]] | None = None,
    introduced: list[str] | None = None,
    used: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "kind": f"Lean.Parser.Tactic.{tactic}",
        "syntax": excerpt,
        "span": _span(source, excerpt),
        "goalsBefore": ["⊢ P"],
        "goalsAfter": [],
        "children": children or [],
        "introducedFacts": introduced or [],
        "usedFacts": used or [],
    }


def _nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    return [node, *(child for item in node["children"] for child in _nodes(item))]


class _DetailsTree(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str | None] = []
        self.parents: dict[str, str | None] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "details":
            return
        node_id = dict(attrs).get("id")
        if node_id is not None:
            self.parents[node_id] = self.stack[-1] if self.stack else None
        self.stack.append(node_id)

    def handle_endtag(self, tag: str) -> None:
        if tag == "details":
            self.stack.pop()


def test_nested_nodes_keep_shared_facts_as_references() -> None:
    inner = "have witness : P := by\n    exact hp"
    first_branch = f"have result : P := by\n  {inner}\n  exact witness"
    source = f"-- 日本語\n{first_branch}\nexact otherWitness\nexact result\nsimp"

    def step(
        tactic: str,
        excerpt: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return _raw_node(source, tactic, excerpt, **kwargs)

    trace = build_trace(
        {
            "sourceText": source,
            "theorem": "example",
            "leanVersion": "test",
            "statement": "<script>alert(1)</script>",
            "nodes": [
                step(
                    "have",
                    first_branch,
                    introduced=["outer-result"],
                    children=[
                        step(
                            "have",
                            inner,
                            introduced=["branch-local-witness"],
                            children=[step("exact", "exact hp")],
                        ),
                        step("exact", "exact witness", used=["branch-local-witness"]),
                    ],
                ),
                step("exact", "exact otherWitness", used=["different-witness"]),
                step("exact", "exact result", used=["outer-result"]),
                step("simp", "simp"),
            ],
        }
    )

    first, sibling, use_result, automation = trace["root"]["children"]
    witness, use_witness = first["children"]
    assert trace["schemaVersion"] == 1
    assert trace["language"] == "en"
    assert trace["sourceSha256"] == hashlib.sha256(source.encode()).hexdigest()
    assert witness["children"][0]["source"] == "exact hp"
    assert witness["span"] == _span(source, inner)
    assert use_witness["dependsOn"] == [witness["id"]]
    assert sibling["dependsOn"] == []
    assert use_result["dependsOn"] == [first["id"]]
    assert use_result["children"] == []
    assert automation["detailStatus"] == "opaque"
    assert automation["children"] == []

    html = render_html(trace)
    details = _DetailsTree()
    details.feed(html)
    assert details.parents[witness["id"]] == first["id"]
    assert details.parents[witness["children"][0]["id"]] == witness["id"]
    assert details.parents[use_result["id"]] is None
    assert not details.stack
    assert f'href="#{witness["id"]}"' in html
    assert "<summary" in html
    assert "<script>alert(1)</script>" not in html
    assert escape(trace["statement"]) in html


@pytest.fixture
def native_lean() -> str:
    configured = os.environ.get("PALS_NESTED_PROOF_TEST_LEAN")
    lean = configured or shutil.which("lean")
    if lean is None:
        pytest.skip("Lean is not installed")
    probe = subprocess.run(
        [lean, "--version"], capture_output=True, text=True, check=False, timeout=10
    )
    if probe.returncode != 0 and not configured:
        pytest.skip("Lean toolchain is not available")
    assert probe.returncode == 0, probe.stderr
    return lean


def _run_cli(source: Path, theorem: str, output_format: str, lean: str) -> str:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pals_agent.nested_proof_explanation",
            str(source),
            theorem,
            "--format",
            output_format,
            "--lean",
            lean,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_real_lean_extraction_preserves_proof_structure(tmp_path: Path, native_lean: str) -> None:
    source = tmp_path / "Proof.lean"
    source.write_text(_REAL_PROOF, encoding="utf-8")
    trace = json.loads(_run_cli(source, "no_greatest_nat", "json", native_lean))
    nodes = _nodes(trace["root"])[1:]

    assert trace["language"] == "en"
    assert trace["theorem"] == "no_greatest_nat"
    assert all("sum_bound" not in node["source"] for node in nodes)
    outer = next(node for node in nodes if node["source"].startswith("have nextTooLarge"))
    inner = next(node for node in _nodes(outer)[1:] if node["source"].startswith("have strict"))
    leaf = next(
        node for node in _nodes(inner)[1:] if node["source"] == "exact Nat.lt_succ_self bound"
    )
    start, end = leaf["span"]["start"], leaf["span"]["end"]
    assert source.read_bytes()[start:end].decode() == leaf["source"]
    assert leaf["goalsBefore"]
    assert leaf["goalsAfter"] == []
    assert "bound < bound + 1" in trace["explanations"][leaf["id"]]

    inner_use = next(node for node in nodes if node["source"] == "exact Nat.not_le.mpr strict")
    outer_use = next(
        node for node in nodes if node["source"] == "exact nextTooLarge (hBound (bound + 1))"
    )
    assert inner_use["dependsOn"] == [inner["id"]]
    assert outer_use["dependsOn"] == [outer["id"]]
    assert outer["detailStatus"] == "described"
    assert trace["explanations"][inner["id"]] == "Proof that bound < bound + 1"


def test_real_lean_cli_renders_opaque_automation(tmp_path: Path, native_lean: str) -> None:
    source = tmp_path / "Proof.lean"
    source.write_text(_REAL_PROOF, encoding="utf-8")

    trace = json.loads(_run_cli(source, "sum_bound", "json", native_lean))
    automation = next(node for node in _nodes(trace["root"])[1:] if node["source"] == "omega")
    assert automation["detailStatus"] == "opaque"
    assert trace["expositionStatus"] == "partial"
    assert "automated Lean tactic" in trace["explanations"][automation["id"]]

    rendered = _run_cli(source, "sum_bound", "html", native_lean)
    assert "<details" in rendered
    assert "<summary" in rendered
    assert "sum_bound" in rendered
    assert "omega" in rendered
    assert "Some steps have partial explanations. See their Lean evidence for details." in rendered


def test_real_lean_does_not_display_abandoned_alternatives(native_lean: str) -> None:
    source = Path(__file__).resolve().parents[1] / "testdata/nested-proof/backtracking.lean"
    trace = json.loads(_run_cli(source, "backtracking", "json", native_lean))
    first = next(node for node in _nodes(trace["root"])[1:] if node["kind"] == "first")
    assert first["detailStatus"] == "opaque"
    assert first["children"] == []
    assert first["goalsAfter"] == []


def test_real_lean_explains_the_two_injectivity_steps(tmp_path: Path, native_lean: str) -> None:
    source = tmp_path / "Injectivity.lean"
    source.write_text(_INJECTIVITY_PROOFS, encoding="utf-8")

    trace = json.loads(_run_cli(source, "composition_injective", "json", native_lean))
    explanations = trace["explanations"]
    steps = {node["source"]: explanations[node["id"]] for node in _nodes(trace["root"])[1:]}

    assert "By injectivity of f" in steps["apply hf"]
    assert "x = y" in steps["apply hf"]
    assert "f x = f y" in steps["apply hf"]
    assert "By injectivity of g" in steps["apply hg"]
    assert "f x = f y" in steps["apply hg"]
    assert "g (f x) = g (f y)" in steps["apply hg"]
    assert "By hypothesis" in steps["exact h"]
    assert "g (f x) = g (f y)" in steps["exact h"]
    assert all(
        "Close the current goal with the given proof." not in summary
        for summary in explanations.values()
    )


def test_real_lean_cannot_infer_injectivity_from_a_name(tmp_path: Path, native_lean: str) -> None:
    source = tmp_path / "Implication.lean"
    source.write_text(_INJECTIVITY_PROOFS, encoding="utf-8")

    trace = json.loads(_run_cli(source, "plain_implication", "json", native_lean))
    applied = next(
        node for node in _nodes(trace["root"])[1:] if node["source"] == "apply injective"
    )

    assert "by injectivity" not in trace["explanations"][applied["id"]].casefold()


@pytest.fixture
def transport_source(tmp_path: Path) -> Path:
    source = tmp_path / "Transport.lean"
    source.write_text(_TRANSPORT_PROOFS, encoding="utf-8")
    return source


def test_real_lean_explains_unregistered_exact_by_its_premises(
    transport_source: Path, native_lean: str
) -> None:
    trace = json.loads(_run_cli(transport_source, "transport_by_exact", "json", native_lean))
    step = trace["root"]["children"][0]

    assert trace["explanations"][step["id"]] == "From x = y and P x, we obtain P y."
    assert not step["inference"].get("displayName")
    assert "Lean declaration: <code>transport_claim</code>" in render_html(trace)


@pytest.mark.parametrize(
    ("theorem", "expected", "goal_count"),
    [
        ("transport_by_apply", "To show P y, it suffices to show x = y and P x.", 2),
        ("transport_with_data_goal", "Use the displayed rule.", 3),
    ],
)
def test_real_lean_checks_that_every_remaining_goal_is_a_proposition(
    transport_source: Path, native_lean: str, theorem: str, expected: str, goal_count: int
) -> None:
    trace = json.loads(_run_cli(transport_source, theorem, "json", native_lean))
    step = trace["root"]["children"][0]

    assert step["kind"] == "apply"
    assert len(step["goalsAfter"]) == goal_count
    if goal_count == 3:
        assert any(goal.endswith("⊢ α") for goal in step["goalsAfter"])
    assert trace["explanations"][step["id"]] == expected


def test_real_lean_keeps_a_lemma_title_from_its_own_docstring(
    transport_source: Path, native_lean: str
) -> None:
    trace = json.loads(
        _run_cli(transport_source, "transport_using_documented_lemma", "json", native_lean)
    )
    step = trace["root"]["children"][0]

    assert step["inference"]["displayName"] == "Equality transport lemma"
    assert step["inference"]["displayNameSource"] == "docstring"
    assert "Equality transport lemma" in trace["explanations"][step["id"]]
    assert "Lean declaration: <code>documented_transport</code>" in render_html(trace)


def test_real_lean_displays_a_curated_rule_name(tmp_path: Path, native_lean: str) -> None:
    source = tmp_path / "ExcludedMiddle.lean"
    source.write_text(
        "theorem excluded_middle (p : Prop) : p ∨ ¬ p := by\n  exact Classical.em p\n",
        encoding="utf-8",
    )

    trace = json.loads(_run_cli(source, "excluded_middle", "json", native_lean))
    step = trace["root"]["children"][0]

    assert step["inference"]["displayNameSource"] == "catalog"
    assert step["inference"]["displayName"] == "Law of excluded middle"
    summary = trace["explanations"][step["id"]]
    assert "We conclude that p or (it is not the case that p)" in summary
    assert "Law of excluded middle" in summary


def test_real_lean_explains_assumptions_within_scope(tmp_path: Path, native_lean: str) -> None:
    source = tmp_path / "AssumptionChain.lean"
    source.write_text(_ASSUMPTION_CHAIN, encoding="utf-8")

    trace = json.loads(_run_cli(source, "compose_predicate_implications", "json", native_lean))
    preamble = " ".join(trace["preamble"])
    assert trace["statementBinders"]
    assert "∀" in trace["statementConclusion"]
    assert "P x → R x" in trace["statementConclusion"]
    assert "Let α be a type" in preamble
    assert "Let P, Q, and R be of type α → Prop" in preamble
    assert "Assume that for every x of type α, if P x, then Q x." in preamble
    assert "Assume that for every x of type α, if Q x, then R x." in preamble
    assert "We will show that for every x of type α, if P x, then R x." in preamble
    assert "Let x" not in preamble
    assert trace["expositionStatus"] == "outlined"

    outer_intro, bridge, inline, conclusion = trace["root"]["children"]
    assert outer_intro["source"] == "intro x hx"
    assert outer_intro["introducedBinders"]
    assert outer_intro["children"] == []
    explanations = trace["explanations"]
    assert "Let x" in explanations[outer_intro["id"]]
    assert "Assume P x" in explanations[outer_intro["id"]]
    assert "Assume Q x" not in explanations[outer_intro["id"]]
    assert "Assume Q x" not in preamble

    scoped_intro = next(node for node in bridge["children"] if node["source"] == "intro hq")
    assert scoped_intro["introducedBinders"]
    assert "Assume Q x" in explanations[scoped_intro["id"]]

    assert inline["source"] == "have hqx : Q x := hPQ x hx"
    assert "if P x_1, then Q x_1" in explanations[inline["id"]]
    assert "obtain Q x" in explanations[inline["id"]]
    assert "if Q x, then R x" in explanations[conclusion["id"]]
    assert "obtain R x" in explanations[conclusion["id"]]
    rendered = render_html(trace)
    assert all(escape(sentence) in rendered for sentence in trace["preamble"])
    assert f'<details id="{bridge["id"]}"><summary>Proof that Q x → R x</summary>' in rendered
    text = _run_cli(source, "compose_predicate_implications", "text", native_lean)
    assert preamble == text.splitlines()[0]
    assert "  " + explanations[scoped_intro["id"]] in text.splitlines()
    assert "exact bridge hqx" not in text


def test_real_lean_ignores_an_unused_section_variable(tmp_path: Path, native_lean: str) -> None:
    source = tmp_path / "SectionScope.lean"
    source.write_text(
        "section\n"
        "variable (unused : Nat)\n"
        "theorem scoped_identity (p : Prop) : p → p := by\n"
        "  intro hp\n"
        "  exact hp\n"
        "end\n",
        encoding="utf-8",
    )

    trace = json.loads(_run_cli(source, "scoped_identity", "json", native_lean))
    assert [binder["name"] for binder in trace["statementBinders"]] == ["p"]
    assert trace["statementConclusion"] == "p → p"
    assert trace["preamble"] == ["Let p be a proposition.", "We will show that if p, then p."]
    introductions = [
        summary for summary in trace["explanations"].values() if summary.startswith("Assume p.")
    ]
    assert introductions == ["Assume p."]


def test_structural_evidence_preserves_checked_congruence_and_have(
    tmp_path: Path, native_lean: str
) -> None:
    source = tmp_path / "Structural.lean"
    source.write_text(
        """import Lean

theorem structural_congruence (n m : Nat) (h : n = m) :
    Nat.succ (n + 1) = Nat.succ (m + 1) ∧ 2 + n = 2 + m := by
  have lifted (k : Nat) : k + n = k + m := congrArg (fun t => k + t) h
  constructor
  · congr 1
    rw [h]
  · exact lifted 2
""",
        encoding="utf-8",
    )
    trace = json.loads(_run_cli(source, "structural_congruence", "json", native_lean))
    evidence = {
        item["kind"]: item
        for node in _nodes(trace["root"])
        if (item := node.get("structuralEvidence"))
    }
    assert evidence["inlineHave"]["quantifiedBinders"][0]["name"] == "k"
    assert evidence["inlineHave"]["inference"]["conclusion"] == "k + n = k + m"
    assert evidence["congruence"]["function"] == "Nat.succ"
    assert [goal["conclusion"] for goal in evidence["congruence"]["goals"]] == ["n + 1 = m + 1"]
    assert len(evidence["constructor"]["goals"]) == 2


def test_structural_evidence_preserves_introduced_conjuncts_and_subgoals(
    tmp_path: Path, native_lean: str
) -> None:
    source = tmp_path / "Split.lean"
    source.write_text(
        """import Lean

theorem structural_split (P Q : Prop) : P ∧ Q → Q ∧ P := by
  rintro ⟨hp, hq⟩
  constructor <;> assumption
""",
        encoding="utf-8",
    )
    trace = json.loads(_run_cli(source, "structural_split", "json", native_lean))
    evidence = {
        item["kind"]: item
        for node in _nodes(trace["root"])
        if (item := node.get("structuralEvidence"))
    }
    rintro = evidence["rintro"]
    assert rintro["assumption"]["conclusion"] == "P ∧ Q"
    assert [
        (binder["name"], binder["type"]) for binder in rintro["goals"][0]["introducedBinders"]
    ] == [("hp", "P"), ("hq", "Q")]
    assert [goal["conclusion"] for goal in evidence["constructor"]["goals"]] == ["Q", "P"]
    assert evidence["allSubgoals"]["closed"]
