"""Render a trusted local Lean proof as a nested, model-free English explanation."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

_EXTRACTOR = Path(__file__).resolve().parents[1] / "tools" / "ProofTrace.lean"

_ENGLISH = {
    "apply": "Use the displayed rule.",
    "assumption": "Use a hypothesis.",
    "byCases": "Split the proof into cases according to a proposition.",
    "byContra": "Argue by contradiction.",
    "calc": "Connect the displayed expressions with a chain of justified steps.",
    "case": "Work on this case.",
    "case'": "Work on this case.",
    "cases": "Consider the cases of the selected object.",
    "cdot": "Prove this subgoal.",
    "constructor": "Use a constructor for the goal.",
    "contradiction": "Close this goal by contradiction.",
    "exact": "Use the displayed proof term.",
    "have": "Establish an intermediate claim.",
    "induction": "Prove the claim by induction.",
    "intro": "Introduce the next variable or hypothesis.",
    "intros": "Introduce variables or hypotheses.",
    "left": "Prove the left alternative.",
    "obtain": "Extract the stated information from an available proof.",
    "rcases": "Break the selected hypothesis into its components or cases.",
    "refine": "Build the proof with the displayed term and its subgoals.",
    "rewriteSeq": "Rewrite using the displayed rules.",
    "right": "Prove the right alternative.",
    "rwSeq": "Rewrite using the displayed rules.",
    "rfl": "Close the equality by reflexivity.",
    "specialize": "Apply the stated arguments to a hypothesis.",
    "term": "Use the displayed Lean proof term.",
    "use": "Choose the displayed witness.",
}
_AUTOMATION = {"aesop", "decide", "grind", "linarith", "omega", "ring", "simp", "simpa"}
_DECLARATION_NAMES = {
    "Classical.em": "Law of excluded middle",
    "propext": "Propositional extensionality",
}
_DOCUMENTED_NAME = re.compile(
    r"^(?:the +)?\*\*([\w ’'–-]{1,100})\*\*(?:\s*[:.]|\s*$)", re.IGNORECASE
)
_NAME_ENDING = re.compile(
    r"\b(?:theorem|lemma|inequality|identity|axiom|formula|principle|law|rule|criterion)$",
    re.IGNORECASE,
)
_REVEAL_REFERENCES = """<script>
function revealStep(hash) {
  let step = document.getElementById(hash.slice(1));
  while (step) {
    step = step.closest("details");
    if (!step) return;
    step.open = true;
    step = step.parentElement;
  }
}
document.addEventListener("click", event => {
  const link = event.target.closest("a[href^='#']");
  if (link) revealStep(link.hash);
});
window.addEventListener("hashchange", () => revealStep(window.location.hash));
revealStep(window.location.hash);
</script>"""


def _kind(value: str) -> str:
    kind = value.rsplit(".", 1)[-1].strip("«»")
    if kind.rstrip("_") == "tacticHave":
        return "have"
    return kind


def _wording(kind: str) -> tuple[str, str]:
    if kind in _ENGLISH:
        return _ENGLISH[kind], "described"
    if kind in _AUTOMATION:
        return "Use an automated Lean tactic; inspect the recorded goal states.", "opaque"
    return "Inspect this Lean proof step and its recorded goal states.", "opaque"


def _goal_target(goals: list[str]) -> str:
    if len(goals) != 1:
        return ""
    goal = goals[0]
    if goal.startswith("⊢"):
        return goal[1:].strip()
    return goal.partition("\n⊢")[2].strip()


def _display_inference(inference: dict[str, Any]) -> dict[str, Any]:
    evidence = {key: value for key, value in inference.items() if key != "ruleDoc"}
    if inference.get("ruleKind") != "declaration":
        return evidence
    if name := _DECLARATION_NAMES.get(inference["rule"]):
        return {**evidence, "displayName": name, "displayNameSource": "catalog"}
    title = _DOCUMENTED_NAME.match(inference.get("ruleDoc", "").strip())
    if title and _NAME_ENDING.search(title[1]):
        return {**evidence, "displayName": title[1], "displayNameSource": "docstring"}
    return evidence


def _english_list(premises: list[str]) -> str:
    if len(premises) < 2:
        return "".join(premises)
    if len(premises) == 2:
        return " and ".join(premises)
    return ", ".join(premises[:-1]) + ", and " + premises[-1]


def _inference_explanation(kind: str, inference: dict[str, Any]) -> str:
    conclusion = inference["conclusion"]
    premises = inference["premises"]
    function = inference.get("injectiveFunction")
    complete = inference.get("complete", False)
    sufficient = inference.get("premisesSuffice", False)
    if function and len(premises) == 1 and (complete or sufficient):
        premise = premises[0]
        if not complete:
            return f"By injectivity of {function}, {premise} implies {conclusion}."
        return f"By injectivity of {function}, we obtain {conclusion} from {premise}."
    if complete and inference.get("assumption"):
        return f"By hypothesis, {conclusion}."
    if complete:
        if premises:
            statement = f"From {_english_list(premises)}, we obtain {conclusion}"
        else:
            statement = f"We obtain {conclusion}"
    elif kind == "apply" and sufficient and premises:
        statement = f"To show {conclusion}, it suffices to show {_english_list(premises)}"
    else:
        return ""
    name = inference.get("displayName")
    return f"{statement} ({name})." if name else f"{statement}."


def _step_explanation(
    kind: str, node: dict[str, Any], inference: dict[str, Any] | None
) -> tuple[str, str]:
    wording, status = _wording(kind)
    claims = node.get("introducedClaims", ())
    before = _goal_target(node["goalsBefore"])
    after = _goal_target(node["goalsAfter"])
    if kind in {"apply", "exact", "assumption"} and inference:
        inference_text = _inference_explanation(kind, inference)
        if inference_text:
            return inference_text, "described"
        if kind == "apply":
            return wording, "opaque"
    if kind == "have" and len(claims) == 1:
        return f"Establish the intermediate claim {claims[0]}.", status
    if kind in {"case", "case'", "cdot"} and before:
        return f"In this branch, prove {before}.", status
    if kind in {"rwSeq", "rewriteSeq"} and before and after and before != after:
        return f"{wording} The remaining goal is {after}.", status
    if before and not node["goalsAfter"]:
        if kind == "exact":
            return f"{before}.", status
        if kind == "assumption":
            return f"By hypothesis, {before}.", status
        if kind == "rfl":
            return f"By reflexivity, {before}.", status
    return wording, status


def build_trace(raw: dict[str, Any]) -> dict[str, Any]:
    """Bind the Lean trace and its English rendering to the extracted source bytes."""
    source = raw["sourceText"].encode("utf-8")
    explanations = {"proof": "Proof outline"}
    fact_nodes: dict[str, str] = {}

    def build(node: dict[str, Any], node_id: str) -> dict[str, Any]:
        span = node["span"]
        start, end = span["start"], span["end"]
        if not (0 <= start < end <= len(source)):
            raise ValueError(f"Invalid source span for {node_id}")
        code = source[start:end].decode("utf-8")
        kind = _kind(node["kind"])
        inference = _display_inference(node["inference"]) if "inference" in node else None
        wording, status = _step_explanation(kind, node, inference)
        explanations[node_id] = wording

        dependencies = list(
            dict.fromkeys(
                fact_nodes[fact] for fact in node.get("usedFacts", ()) if fact in fact_nodes
            )
        )
        children = [
            build(child, f"{node_id}.{index}")
            for index, child in enumerate(node["children"], start=1)
        ]
        for fact in node.get("introducedFacts", ()):
            fact_nodes.setdefault(fact, node_id)

        step = {
            "id": node_id,
            "kind": kind,
            "span": {"start": start, "end": end},
            "source": code,
            "goalsBefore": node["goalsBefore"],
            "goalsAfter": node["goalsAfter"],
            "children": children,
            "dependsOn": dependencies,
            "detailStatus": status,
        }
        if inference is not None:
            step["inference"] = inference
        return step

    nodes = raw["nodes"]
    if not nodes and raw.get("term"):
        nodes = [raw["term"]]
    children = [build(node, f"step-{i}") for i, node in enumerate(nodes, start=1)]
    if not children:
        raise ValueError("Lean produced no source-backed steps for this proof")

    trace = {
        "schemaVersion": 1,
        "sourceSha256": hashlib.sha256(source).hexdigest(),
        "leanVersion": raw["leanVersion"],
        "theorem": raw["theorem"],
        "statement": raw.get("statement", ""),
        "language": "en",
        "root": {"id": "proof", "kind": "proof", "children": children},
        "explanations": explanations,
    }
    if "mathlibRevision" in raw:
        trace["mathlibRevision"] = raw["mathlibRevision"]
    if "axioms" in raw:
        trace["axioms"] = raw["axioms"]
    return trace


def _render_node(node: dict[str, Any], explanations: dict[str, str]) -> str:
    node_id = html.escape(node["id"], quote=True)
    wording = html.escape(explanations[node["id"]])
    source = html.escape(node["source"])
    children = "".join(_render_node(child, explanations) for child in node["children"])
    links = "".join(
        f'<li><a href="#{html.escape(ref, quote=True)}">{html.escape(explanations[ref])}</a></li>'
        for ref in node["dependsOn"]
    )
    dependencies = f"<p>Uses these earlier steps:</p><ul>{links}</ul>" if links else ""
    inference = node.get("inference", {})
    declaration = ""
    if inference.get("ruleKind") == "declaration":
        rule = html.escape(inference["rule"])
        declaration = f"<p>Lean declaration: <code>{rule}</code></p>"
    states = ""
    state_fields = (("goalsBefore", "Goals before"), ("goalsAfter", "Goals after"))
    for key, label in state_fields if node["kind"] != "term" else ():
        goals = "\n\n".join(node[key])
        value = f"<pre>{html.escape(goals)}</pre>" if goals else "<p>No goals.</p>"
        states += f"<h3>{label}</h3>{value}"
    return (
        f'<details id="{node_id}"><summary>{wording}</summary>'
        f"{children}{dependencies}<details><summary>Lean evidence</summary>"
        f"<pre><code>{source}</code></pre>{declaration}{states}</details></details>"
    )


def render_html(trace: dict[str, Any]) -> str:
    """An offline, accessible disclosure tree for the English form of a trace."""
    theorem = html.escape(trace["theorem"])
    statement = html.escape(trace["statement"])
    steps = "".join(_render_node(node, trace["explanations"]) for node in trace["root"]["children"])
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        f"<title>{theorem} | Proof explanation</title>"
        "<style>body{max-width:60rem;margin:2rem auto;padding:0 1rem;"
        "font:1rem/1.55 system-ui}details{margin:.4rem 0 .4rem 1rem}"
        "summary{cursor:pointer}pre{white-space:pre-wrap;overflow-wrap:anywhere}"
        "a:focus-visible,summary:focus-visible{outline:2px solid currentColor}</style>"
        f"<main><h1>{theorem}</h1><pre>{statement}</pre><h2>Proof outline</h2>"
        f"{steps}</main>{_REVEAL_REFERENCES}</html>\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Trusted local Lean source file")
    parser.add_argument("theorem", help="Fully qualified theorem name")
    parser.add_argument("--lean", default="lean", help="Lean executable; run in lake env if needed")
    parser.add_argument("--format", choices=("html", "json"), default="html")
    args = parser.parse_args(argv)

    try:
        prefix = subprocess.run(
            [args.lean, "--print-prefix"],
            check=True,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        ).stdout.strip()
        result = subprocess.run(
            [args.lean, "--run", str(_EXTRACTOR), str(args.source.resolve()), args.theorem],
            check=True,
            capture_output=True,
            encoding="utf-8",
            timeout=120,
            env={**os.environ, "LEAN_SYSROOT": prefix},
        )
        trace = build_trace(json.loads(result.stdout))
    except subprocess.CalledProcessError as exc:
        print(exc.stderr or exc.stdout or str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as exc:
        print(f"Could not extract the Lean proof: {exc}", file=sys.stderr)
        return 1

    if args.format == "json":
        print(json.dumps(trace, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(render_html(trace))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
