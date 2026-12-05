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
    assert "claim" in trace["explanations"][outer["id"]]


def test_real_lean_cli_renders_opaque_automation(tmp_path: Path, native_lean: str) -> None:
    source = tmp_path / "Proof.lean"
    source.write_text(_REAL_PROOF, encoding="utf-8")

    trace = json.loads(_run_cli(source, "sum_bound", "json", native_lean))
    automation = next(node for node in _nodes(trace["root"])[1:] if node["source"] == "omega")
    assert automation["detailStatus"] == "opaque"

    rendered = _run_cli(source, "sum_bound", "html", native_lean)
    assert "<details" in rendered
    assert "<summary" in rendered
    assert "sum_bound" in rendered
    assert "omega" in rendered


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
