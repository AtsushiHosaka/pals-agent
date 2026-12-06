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
import tempfile
from itertools import groupby
from pathlib import Path
from typing import Any

from pals_agent.proof_vocabulary import concept_phrase, declaration_term

_EXTRACTOR = Path(__file__).resolve().parent / "_lean" / "ProofTrace.lean"
if not _EXTRACTOR.is_file():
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
        return _ENGLISH[kind], "opaque"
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


def _display_inference(inference: dict[str, Any], *, imported_names_only: bool) -> dict[str, Any]:
    evidence = {key: value for key, value in inference.items() if key != "ruleDoc"}
    if inference.get("ruleKind") != "declaration":
        return evidence
    if imported_names_only and inference.get("ruleOrigin") != "imported":
        return evidence
    term = declaration_term(inference["rule"], inference.get("ruleModule", ""))
    if term:
        return {
            **evidence,
            "displayName": term["en"],
            "displayNameJa": term["ja"],
            "displayNameKind": term["kind"],
            "displayNameSource": "catalog",
            **({"displayNameReference": term["reference"]} if "reference" in term else {}),
        }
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


def _binder_sentences(binders: list[dict[str, Any]]) -> list[str]:
    sentences: list[str] = []
    for kind, group in groupby(binders, key=lambda binder: binder["kind"]):
        if kind == "assumption":
            pending: list[str] = []
            for binder in group:
                concept = binder.get("concept")
                phrase = concept_phrase(concept, binder["type"])
                if isinstance(concept, dict) and "logic" in concept:
                    if pending:
                        sentences.append(f"Assume {_english_list(pending)}.")
                        pending.clear()
                    sentences.append(f"Assume that {phrase}.")
                else:
                    pending.append(phrase)
            if pending:
                sentences.append(f"Assume {_english_list(pending)}.")
        elif kind == "definition":
            for binder in group:
                sentences.append(f"Set {binder['name']} = {binder['value']}.")
        elif kind == "instance":
            for binder in group:
                phrase = concept_phrase(binder.get("concept"), "")
                sentences.append(
                    f"Assume {phrase}." if phrase else f"Assume an instance of {binder['type']}."
                )
        else:
            typed_groups = groupby(
                group, key=lambda binder: (binder["type"], binder.get("setElementType"))
            )
            for (type_name, element_type), variables in typed_groups:
                names = [variable["name"] for variable in variables]
                subject = _english_list(names)
                if type_name == "Type":
                    description = "a type" if len(names) == 1 else "types"
                elif type_name == "Prop":
                    description = "a proposition" if len(names) == 1 else "propositions"
                elif element_type:
                    noun = "a set" if len(names) == 1 else "sets"
                    description = f"{noun} of elements of {element_type}"
                else:
                    description = f"of type {type_name}"
                sentences.append(f"Let {subject} be {description}.")
    return sentences


def _premise_phrases(inference: dict[str, Any]) -> list[str]:
    concepts = inference.get("premiseConcepts", [])
    return [
        concept_phrase(concepts[index] if index < len(concepts) else None, premise)
        for index, premise in enumerate(inference.get("premises", ()))
    ]


def _inference_explanation(kind: str, inference: dict[str, Any]) -> str:
    raw_conclusion = inference["conclusion"]
    conclusion = concept_phrase(inference.get("conclusionConcept"), raw_conclusion)
    raw_premises = inference["premises"]
    premises = _premise_phrases(inference)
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
    uses_prose = conclusion != raw_conclusion or premises != raw_premises
    rule_context = ""
    if raw_claim := inference.get("ruleClaim"):
        rule_concept = inference.get("ruleClaimConcept")
        rule_claim = concept_phrase(rule_concept, raw_claim)
        if complete and isinstance(rule_concept, dict) and "logic" in rule_concept:
            rule_context = f"We use the fact that {rule_claim}. "
        else:
            premises = list(dict.fromkeys([rule_claim, *premises]))
            uses_prose = uses_prose or rule_claim != raw_claim
    if complete:
        if uses_prose and premises:
            statement = f"Since {_english_list(premises)}, we conclude that {conclusion}"
        elif premises:
            statement = f"From {_english_list(premises)}, we obtain {conclusion}"
        elif uses_prose:
            statement = f"We conclude that {conclusion}"
        else:
            statement = f"We obtain {conclusion}"
    elif kind == "apply" and sufficient and premises:
        that = "that " if uses_prose else ""
        statement = (
            f"To show {that}{conclusion}, it suffices to show {that}{_english_list(premises)}"
        )
    else:
        return ""
    name = inference.get("displayName")
    return f"{rule_context}{statement} ({name})." if name else f"{rule_context}{statement}."


def _rewrite_explanation(node: dict[str, Any]) -> str:
    sentences = []
    for step in node["rewriteSteps"]:
        rule = step["rule"]
        evidence = step.get("inference", {})
        term = declaration_term(rule, evidence.get("ruleModule", ""))
        reason = term["en"] if term else rule
        direction = " in reverse" if step.get("direction") == "backward" else ""
        location = f" in hypothesis {step['location']}" if step.get("location") else ""
        replacement = f"replace {step['before']} with {step['after']}{location}"
        if premises := _premise_phrases(evidence):
            sentences.append(
                f"Given that {_english_list(premises)}, {replacement} using {reason}{direction}."
            )
        else:
            sentences.append(f"Using {reason}{direction}, {replacement}.")
        if location:
            sentences.append(f"That hypothesis now states {step['goalAfter']}.")
    if node.get("rewriteClosesByReflexivity"):
        sentences.append("The resulting equality holds by reflexivity.")
    elif (remaining := _goal_target(node["goalsAfter"])) == node["rewriteSteps"][-1].get(
        "goalAfter"
    ):
        sentences.append(f"It remains to show {remaining}.")
    return " ".join(sentences)


def _simp_rewrite_text(event: dict[str, Any]) -> str:
    direction = " in reverse" if event.get("direction") == "backward" else ""
    rule = event["rule"]
    kind = event.get("ruleKind")
    if kind == "local":
        reference = f"hypothesis {rule}"
    elif kind == "argument":
        reference = f"the simp argument {rule}"
    else:
        reference = rule
    return f"Using {reference}{direction}, rewrite {event['before']} as {event['after']}."


def _witness_explanation(node: dict[str, Any]) -> str:
    sentences = [
        (
            f"Choose {witness['name']} = {witness['value']}."
            if witness["name"]
            else f"Choose {witness['value']} as a witness."
        )
        for witness in node["existentialWitnesses"]
    ]
    for inference in node.get("witnessInferences", ()):
        if explanation := _inference_explanation("exact", inference):
            sentences.append(explanation)
    for obligation in node.get("witnessGoals", ()):
        goal = concept_phrase(obligation.get("concept"), obligation["conclusion"])
        sentences.append(f"It remains to show that {goal}.")
    return " ".join(sentences)


def _simpa_explanation(evidence: dict[str, Any]) -> str:
    source = concept_phrase(evidence.get("sourceConcept"), evidence["source"])
    goal = concept_phrase(evidence.get("goalConcept"), evidence["goal"])
    common = concept_phrase(evidence.get("commonFormConcept"), evidence["commonForm"])
    hypothesis = evidence.get("sourceHypothesis")
    reason = (
        f"Use hypothesis {hypothesis}, which states {source}."
        if hypothesis
        else f"Use the proof of {source}."
    )
    sentences = [reason]
    if (source_inference := evidence.get("sourceInference")) and (
        explanation := _inference_explanation("exact", source_inference)
    ):
        sentences = [explanation]
    if source == common and goal != common:
        sentences.append(f"The goal {goal} simplifies to {common}.")
    elif goal == common and source != common:
        sentences.append(f"Simplifying that statement gives the goal {goal}.")
    elif source != goal or source != common:
        sentences.append(f"Its conclusion and the goal {goal} both simplify to {common}.")
    references = _english_list(
        [*evidence.get("certificateHypotheses", ()), *evidence.get("certificateLemmas", ())]
    )
    if references:
        sentences.append(f"The simplification proof uses {references}.")
    return " ".join(sentences)


def _positivity_explanation(evidence: dict[str, Any]) -> str:
    def explain(node: dict[str, Any]) -> list[str]:
        rule = node["rule"]
        conclusion = node["conclusion"]
        if node["ruleKind"] == "local":
            return [f"By hypothesis {rule}, {conclusion}."]
        if node.get("numeral"):
            return [f"Numerical normalization shows that {conclusion}."]
        term = declaration_term(rule, node.get("ruleModule", ""))
        reason = term["en"] if term else rule
        premises = node["premises"]
        sentences = [sentence for premise in premises for sentence in explain(premise)]
        if premises:
            facts = _english_list([premise["conclusion"] for premise in premises])
            sentences.append(f"From {facts}, we obtain {conclusion} ({reason}).")
        else:
            sentences.append(f"By {reason}, {conclusion}.")
        return sentences

    return " ".join(dict.fromkeys(explain(evidence)))


def _linarith_branch_lines(branch: dict[str, Any]) -> list[str]:
    lines = []
    for term in branch["terms"]:
        comparison = term["comparison"]
        sources = [fact["name"] for fact in term["hypotheses"]]
        if term.get("fromAssumption"):
            sources.append("the case assumption")
        origin = f" from {_english_list(sources)}" if sources else ""
        derivation = term.get("derivation", ())
        for evidence in derivation:
            rule = evidence["rule"]
            if rule == "sq_nonneg":
                lines.append(f"A square is nonnegative, so {evidence['conclusion']}.")
            elif len(evidence["premises"]) == 1 and rule == (
                "Mathlib.Tactic.Linarith.sub_nonpos_of_le"
            ):
                lines.append(
                    f"Subtract the right-hand side from the left in {evidence['premises'][0]} "
                    f"to get {evidence['conclusion']}."
                )
            else:
                inference = {**evidence, "displayName": rule}
                if text := _inference_explanation("exact", inference):
                    lines.append(text)
        if derivation and term["coefficient"] == 1 and derivation[-1]["conclusion"] == comparison:
            continue
        coefficient = term["coefficient"]
        if coefficient == 1:
            lines.append(f"Use {comparison}{origin}.")
        else:
            lines.append(f"Use {comparison}{origin} with coefficient {coefficient}.")
    if len(branch["terms"]) > 1:
        lines.append(f"Adding the weighted comparisons gives {branch['combination']}.")
    else:
        lines.append(f"The weighted comparison is {branch['combination']}.")
    lines.append(
        f"The same expression satisfies {branch['equation']}, yielding {branch['contradiction']}."
    )
    return lines


def _claim(evidence: dict[str, Any]) -> str:
    return concept_phrase(evidence.get("concept"), evidence["conclusion"])


def _structural_explanation(evidence: dict[str, Any]) -> str:
    kind = evidence["kind"]
    initial = _claim(evidence["initial"])
    goals = evidence["goals"]
    if kind in {"branch", "exactBy"}:
        return f"Proof that {initial}"
    if kind == "allSubgoals":
        return "Apply the following proof to each generated subgoal."
    if kind == "changeTarget" and goals:
        return f"By definition, the goal can be written as {_claim(goals[0])}."
    if kind == "byCases" and (assumption := evidence.get("assumption")):
        return (
            f"Split the proof into the cases where {_claim(assumption)} holds and where it fails."
        )

    sentences: list[str] = []
    if kind == "inlineHave":
        claim = _claim(evidence["claim"])
        sentences.append(f"Establish the intermediate claim that {claim}.")
        sentences.extend(_binder_sentences(evidence.get("quantifiedBinders", [])))
        if (inference := evidence.get("inference")) and (
            reason := _inference_explanation("exact", inference)
        ):
            sentences.append(reason)
        return " ".join(sentences)

    if kind == "extensionality":
        sentences.append(f"Prove {initial} by extensionality.")
    elif kind == "congruence":
        function = evidence.get("function")
        if function:
            sentences.append(f"Apply {function} to both sides of the following equality.")
        else:
            sentences.append("It suffices to show that the corresponding arguments are equal.")
    elif kind == "filterUpwards":
        premises = [_claim(premise) for premise in evidence.get("premises", ())]
        if premises and not evidence.get("inferences"):
            sentences.append(f"Use the eventual conditions {_english_list(premises)}.")
    if kind == "obtain":
        for hypothesis in evidence.get("hypotheses", ()):
            claim = _claim(hypothesis["claim"])
            if unpacked := hypothesis.get("unpacked"):
                meaning = _claim(unpacked)
                sentences.append(f"By {hypothesis['name']}, {meaning}.")
            else:
                sentences.append(f"Unpack hypothesis {hypothesis['name']}, which states {claim}.")
    if evidence.get("substitutesEqualities"):
        if assumption := evidence.get("assumption"):
            sentences.append(f"Assume that {_claim(assumption)}.")
        sentences.append("Substitute using the unpacked equalities.")
    for established in evidence.get("established", ()):
        sentences.append(f"Use the established fact that {_claim(established)}.")
    for inference in evidence.get("inferences", ()):
        if reason := _inference_explanation("exact", inference):
            sentences.append(reason)
    for goal in goals:
        sentences.extend(_binder_sentences(goal.get("introducedBinders", [])))
        sentences.append(f"Show that {_claim(goal)}.")
    return " ".join(sentences)


def _certificate_rewrite_lines(evidence: dict[str, Any]) -> list[str]:
    lines = []
    for step in evidence.get("certificateSteps", ()):
        rule = step.get("rule")
        name = declaration_term(rule, step.get("ruleModule", "")) if rule else None
        label = name["en"] if name else rule
        reason = f"Using {label}, " if label else ""
        side = {"goal": " in the goal", "source": " in the supplied statement"}.get(
            step.get("side"), ""
        )
        verb = "rewrite" if reason else "Rewrite"
        sentence = f"{reason}{verb} {step['before']} as {step['after']}{side}."
        if premises := step.get("premises"):
            sentence += f" This uses {_english_list(premises)}."
        lines.append(sentence)
    return lines


def _normalization_explanation(evidence: dict[str, Any]) -> str:
    common = evidence["commonForm"]
    sentences = []
    for cancellation in evidence.get("cancellations", ()):
        coefficients = _english_list([str(value) for value in cancellation["coefficients"]])
        sentences.append(
            f"The coefficients {coefficients} of {cancellation['term']} "
            f"on the {cancellation['side']} cancel."
        )
    for expression in dict.fromkeys([evidence["left"], evidence["right"]]):
        if expression != common:
            sentences.append(f"Normalize {expression} to {common}.")
    sentences.append(f"Both sides reduce to {common}, so they are equal.")
    return " ".join(sentences)


def _numeric_explanation(evidence: dict[str, Any]) -> str:
    sentences = []
    for check in evidence["checks"]:
        for calculation in check.get("calculations", ()):
            expression = calculation["expression"]
            value = calculation["value"]
            sentences.append(f"{expression} evaluates to {value}.")
        numbers = f"{check['leftValue']} {check['relation']} {check['rightValue']}"
        sentences.append(f"The numerical comparison is {numbers}.")
    if name := evidence.get("contradictionHypothesis"):
        sentences.append(f"This contradicts hypothesis {name}.")
    return " ".join(dict.fromkeys(sentences))


def _step_explanation(
    kind: str, node: dict[str, Any], inference: dict[str, Any] | None
) -> tuple[str, str]:
    wording, status = _wording(kind)
    claims = node.get("introducedClaims", ())
    before = _goal_target(node["goalsBefore"])
    after = _goal_target(node["goalsAfter"])
    if certificate := node.get("linarithCertificate"):
        status = "described" if certificate["complete"] else "opaque"
        goal = certificate["goal"]
        if goal == "False":
            return "Derive a contradiction from the recorded comparisons.", status
        return f"Prove {goal} by contradiction.", status
    if simpa := node.get("certifiedSimpa"):
        return _simpa_explanation(simpa), "described" if simpa.get("complete") else "opaque"
    if positivity := node.get("positivityProof"):
        status = "described" if positivity.get("complete") else "opaque"
        return _positivity_explanation(positivity), status
    if node.get("existentialWitnesses"):
        text = _witness_explanation(node)
        if inference and (reason := _inference_explanation(kind, inference)):
            return f"{text} {reason}", "described"
        return text, "described" if node.get("structuralEvidence") else "opaque"
    if kind in {"apply", "exact", "assumption", "have"} and inference:
        inference_text = _inference_explanation(kind, inference)
        if inference_text:
            return inference_text, "described"
        if kind == "apply":
            return wording, "opaque"
    if kind == "have" and len(claims) == 1 and node["children"]:
        return f"Proof that {claims[0]}", "described"
    if (evidence := node.get("structuralEvidence")) and (text := _structural_explanation(evidence)):
        return text, "described"
    if kind == "have" and len(claims) == 1:
        return f"Establish the intermediate claim {claims[0]} (see Lean evidence).", "opaque"
    if kind in {"intro", "intros"} and node.get("introducedBinders"):
        return " ".join(_binder_sentences(node["introducedBinders"])), "described"
    if transitions := node.get("goalTransitions"):
        cases = []
        for index, transition in enumerate(transitions, start=1):
            sentences = [f"Case {index}."] if len(transitions) > 1 else []
            sentences.extend(_binder_sentences(transition["introducedBinders"]))
            target = concept_phrase(transition.get("concept"), transition["conclusion"])
            cases.append(" ".join([*sentences, f"It remains to show that {target}."]))
        return " ".join(cases), status
    if kind in {"rwSeq", "rewriteSeq"} and node.get("rewriteSteps"):
        text = _rewrite_explanation(node)
        last_rewrite = node["rewriteSteps"][-1]
        complete = node.get("rewriteClosesByReflexivity") or last_rewrite.get("location")
        complete = complete or bool(after and after == last_rewrite.get("goalAfter"))
        return text, "described" if complete else "opaque"
    if kind == "calcTactic" and node.get("calcLinksKnown"):
        if before and not node["goalsAfter"]:
            return f"Prove {before} by chaining the following relations.", "described"
        return "Chain the following relations.", "described"
    if kind == "calcLink" and (claim := node.get("claim")):
        if inference and (text := _inference_explanation(kind, inference)):
            return text, "described"
        return f"Proof that {claim}", "described" if node["children"] else "opaque"
    if certificate := node.get("certifiedSimplification"):
        before = certificate["before"]
        after = certificate["after"]
        sentences = [f"Simplifying the goal {before} reduces it to {after}."]
        if certificate.get("closesGoal"):
            sentences.append("This closes the goal.")
        if not node.get("simpRewriteTrace") and (lemmas := certificate.get("certificateLemmas")):
            sentences.append(f"The certificate uses {_english_list(lemmas)}.")
        return " ".join(sentences), "described" if certificate.get("complete") else "opaque"
    if simp_trace := node.get("simpRewriteTrace"):
        if hypothesis := simp_trace.get("location"):
            return f"Simplify hypothesis {hypothesis} using the recorded rewrites.", "opaque"
        return "Simplify using the recorded rewrites.", "opaque"
    if normalization := node.get("certifiedAbelNormalization") or node.get(
        "certifiedRingNormalization"
    ):
        return _normalization_explanation(normalization), "described"
    if numeric := node.get("certifiedNumericCalculation"):
        return _numeric_explanation(numeric), "described"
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
            return f"By reflexivity, {before}.", "described"
    return wording, status


def build_trace(raw: dict[str, Any], *, imported_names_only: bool = False) -> dict[str, Any]:
    """Bind the Lean trace and its English rendering to the extracted source bytes."""
    source = raw["sourceText"].encode("utf-8")
    explanations = {"proof": "Proof outline"}
    fact_nodes: dict[str, str] = {}
    has_gaps = False

    def build(node: dict[str, Any], node_id: str) -> dict[str, Any]:
        nonlocal has_gaps
        span = node["span"]
        start, end = span["start"], span["end"]
        if not (0 <= start < end <= len(source)):
            raise ValueError(f"Invalid source span for {node_id}")
        code = source[start:end].decode("utf-8")
        kind = _kind(node["kind"])
        inference = (
            _display_inference(node["inference"], imported_names_only=imported_names_only)
            if "inference" in node
            else None
        )
        if witness_inferences := node.get("witnessInferences"):
            node = {
                **node,
                "witnessInferences": [
                    _display_inference(item, imported_names_only=imported_names_only)
                    for item in witness_inferences
                ],
            }
        if (simpa := node.get("certifiedSimpa")) and (
            source_inference := simpa.get("sourceInference")
        ):
            node = {
                **node,
                "certifiedSimpa": {
                    **simpa,
                    "sourceInference": _display_inference(
                        source_inference, imported_names_only=imported_names_only
                    ),
                },
            }
        if structural := node.get("structuralEvidence"):
            structured = dict(structural)
            if evidence := structured.get("inference"):
                structured["inference"] = _display_inference(
                    evidence, imported_names_only=imported_names_only
                )
            if inferences := structured.get("inferences"):
                structured["inferences"] = [
                    _display_inference(item, imported_names_only=imported_names_only)
                    for item in inferences
                ]
            node = {**node, "structuralEvidence": structured}
        for key in ("certifiedSimplification", "certifiedSimpa"):
            if (certificate := node.get(key)) and certificate.get("certificateSteps"):
                node = {
                    **node,
                    key: {
                        **certificate,
                        "certificateText": _certificate_rewrite_lines(certificate),
                    },
                }
        wording, status = _step_explanation(kind, node, inference)
        has_gaps = has_gaps or status == "opaque"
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
        for key in (
            "introducedBinders",
            "goalTransitions",
            "rewriteSteps",
            "rewriteClosesByReflexivity",
            "calcLinksKnown",
            "claim",
            "certifiedSimplification",
            "certifiedSimpa",
            "existentialWitnesses",
            "witnessGoals",
            "witnessInferences",
            "positivityProof",
            "certifiedRingNormalization",
            "certifiedAbelNormalization",
            "certifiedNumericCalculation",
            "structuralEvidence",
        ):
            if key in node:
                step[key] = node[key]
        if certificate := node.get("linarithCertificate"):
            step["linarithCertificate"] = {
                **certificate,
                "branches": [
                    {**branch, "explanation": _linarith_branch_lines(branch)}
                    for branch in certificate["branches"]
                ],
            }
        if simp_trace := node.get("simpRewriteTrace"):
            step["simpRewriteTrace"] = {
                **simp_trace,
                "events": [
                    {**event, "text": _simp_rewrite_text(event)} for event in simp_trace["events"]
                ],
            }
        return step

    nodes = raw["nodes"]
    if not nodes and raw.get("term"):
        nodes = [raw["term"]]
    children = [build(node, f"step-{i}") for i, node in enumerate(nodes, start=1)]
    if not children:
        raise ValueError("Lean produced no source-backed steps for this proof")

    preamble = _binder_sentences(raw.get("statementBinders", []))
    if conclusion := raw.get("statementConclusion"):
        target = concept_phrase(raw.get("statementConclusionConcept"), conclusion)
        preamble.append(f"We will show that {target}.")
    trace = {
        "schemaVersion": 1,
        "sourceSha256": hashlib.sha256(source).hexdigest(),
        "leanVersion": raw["leanVersion"],
        "theorem": raw["theorem"],
        "statement": raw.get("statement", ""),
        "language": "en",
        "statementBinders": raw.get("statementBinders", []),
        "statementConclusion": conclusion or "",
        "statementConclusionConcept": raw.get("statementConclusionConcept"),
        "preamble": preamble,
        "expositionStatus": (
            "partial"
            if has_gaps or not conclusion or not raw.get("statementScopeKnown", True)
            else "outlined"
        ),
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
    simplification = ""
    if simp_trace := node.get("simpRewriteTrace"):
        items = "".join(f"<li>{html.escape(event['text'])}</li>" for event in simp_trace["events"])
        simplification = (
            f"<details><summary>Simplifier rewrites</summary><ol>{items}</ol></details>"
        )
    if not simplification:
        for key in ("certifiedSimplification", "certifiedSimpa"):
            details = node.get(key, {}).get("certificateText", ())
            if details:
                items = "".join(f"<li>{html.escape(line)}</li>" for line in details)
                simplification = (
                    f"<details><summary>Verified simplification</summary><ol>{items}</ol></details>"
                )
    arithmetic = ""
    if certificate := node.get("linarithCertificate"):
        for branch in certificate["branches"]:
            title = (
                f"Assume {branch['assumption']}" if branch.get("assumption") else "Contradiction"
            )
            items = "".join(f"<li>{html.escape(line)}</li>" for line in branch["explanation"])
            arithmetic += (
                f"<details><summary>{html.escape(title)}</summary><ol>{items}</ol></details>"
            )
    return (
        f'<details id="{node_id}"><summary>{wording}</summary>'
        f"{simplification}{arithmetic}{children}{dependencies}"
        "<details><summary>Lean evidence</summary>"
        f"<pre><code>{source}</code></pre>{declaration}{states}</details></details>"
    )


def render_html(trace: dict[str, Any]) -> str:
    """An offline, accessible disclosure tree for the English form of a trace."""
    theorem = html.escape(trace["theorem"])
    statement = html.escape(trace["statement"])
    preamble = "".join(f"<p>{html.escape(sentence)}</p>" for sentence in trace["preamble"])
    notice = ""
    if trace["expositionStatus"] == "partial":
        notice = "<p>Some steps have partial explanations. See their Lean evidence for details.</p>"
    steps = "".join(_render_node(node, trace["explanations"]) for node in trace["root"]["children"])
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        f"<title>{theorem} | Proof explanation</title>"
        "<style>body{max-width:60rem;margin:2rem auto;padding:0 1rem;"
        "font:1rem/1.55 system-ui}details{margin:.4rem 0 .4rem 1rem}"
        "summary{cursor:pointer}pre{white-space:pre-wrap;overflow-wrap:anywhere}"
        "a:focus-visible,summary:focus-visible{outline:2px solid currentColor}</style>"
        f"<main><h1>{theorem}</h1>{preamble}"
        f"<details><summary>Lean statement</summary><pre>{statement}</pre></details>"
        f"<h2>Proof</h2>{notice}"
        f"{steps}</main>{_REVEAL_REFERENCES}</html>\n"
    )


def render_text(trace: dict[str, Any]) -> str:
    """Show the same proof and its scopes without requiring the HTML viewer."""
    preamble = trace["preamble"]
    lines = [" ".join(preamble), ""] if preamble else []

    def add_steps(nodes: list[dict[str, Any]], depth: int) -> None:
        for node in nodes:
            lines.append("  " * depth + trace["explanations"][node["id"]])
            for event in node.get("simpRewriteTrace", {}).get("events", ()):
                lines.append("  " * (depth + 1) + event["text"])
            if not node.get("simpRewriteTrace"):
                for key in ("certifiedSimplification", "certifiedSimpa"):
                    lines.extend(
                        "  " * (depth + 1) + line
                        for line in node.get(key, {}).get("certificateText", ())
                    )
            for branch in node.get("linarithCertificate", {}).get("branches", ()):
                if assumption := branch.get("assumption"):
                    lines.append("  " * (depth + 1) + f"Assume {assumption}.")
                lines.extend("  " * (depth + 1) + line for line in branch["explanation"])
            add_steps(node["children"], depth + 1)

    add_steps(trace["root"]["children"], 0)
    if trace["expositionStatus"] == "partial":
        lines.extend(
            ("", "Some steps have partial explanations. See their Lean evidence for details.")
        )
    return "\n".join(lines) + "\n"


def _extract_trace(
    lean: str,
    source: Path,
    theorem: str,
    *,
    lake: str | None = None,
    cwd: Path | None = None,
    imported_names_only: bool = False,
) -> dict[str, Any]:
    launcher = [lake, "env"] if lake else []
    prefix = subprocess.run(
        [*launcher, lean, "--print-prefix"],
        cwd=cwd,
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    ).stdout.strip()
    result = subprocess.run(
        [*launcher, lean, "--run", str(_EXTRACTOR), str(source), theorem],
        cwd=cwd,
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=120,
        env={**os.environ, "LEAN_SYSROOT": prefix},
    )
    return build_trace(json.loads(result.stdout), imported_names_only=imported_names_only)


def _export_verified_artifact(args: argparse.Namespace) -> dict[str, Any]:
    # This CLI is for trusted local benchmarks. Live jobs must extract inside their verifier.
    from pals_agent.lean import LeanVerifier
    from pals_agent.lean_profiles import resolve_profile
    from pals_agent.lean_source_policy import with_auditable_examples
    from pals_agent.proof_trace_artifact import build_proof_trace_artifact

    source_path = args.source.resolve()
    source = source_path.read_bytes()
    text = source.decode("utf-8")
    if with_auditable_examples(text) != text:
        raise ValueError("Artifact export does not support rewritten anonymous examples")
    workspace = args.workspace.resolve()
    profile = resolve_profile(args.profile)
    profile.validate_workspace(workspace)
    manifest_path = workspace / "lake-manifest.json"
    manifest = manifest_path.read_bytes()
    verification = LeanVerifier(
        lean_binary=args.lean,
        lake_binary=args.lake,
        project_dir=workspace,
        library_profile=profile,
        child_path=os.environ.get("PATH", os.defpath),
        elan_home=os.environ.get("ELAN_HOME", str(Path.home() / ".elan")),
        scratch_dir=Path(tempfile.gettempdir()).resolve(),
    ).verify(text)
    if not verification.success:
        reasons = ", ".join(item.code or item.severity for item in verification.diagnostics)
        raise ValueError(f"Lean verification rejected the source ({reasons})")
    with tempfile.TemporaryDirectory(prefix="pals-proof-trace-") as directory:
        snapshot = Path(directory) / "Main.lean"
        snapshot.write_bytes(source)
        trace = _extract_trace(
            args.lean,
            snapshot,
            args.theorem,
            lake=args.lake,
            cwd=workspace,
            imported_names_only=True,
        )
    profile.validate_workspace(workspace)
    if manifest_path.read_bytes() != manifest:
        raise ValueError("Workspace manifest changed during proof trace extraction")
    return build_proof_trace_artifact(
        trace,
        source=source,
        theorem=args.theorem,
        profile=profile,
        workspace_manifest_sha256=hashlib.sha256(manifest).hexdigest(),
        verification=verification,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Trusted local Lean source file")
    parser.add_argument("theorem", help="Fully qualified theorem name")
    parser.add_argument("--lean", default="lean", help="Lean executable; run in lake env if needed")
    parser.add_argument("--format", choices=("html", "json", "text", "artifact"), default="html")
    parser.add_argument("--workspace", type=Path, default=Path.cwd(), help="Pinned Lake workspace")
    parser.add_argument("--profile", default="mathlib-4.32", help="Artifact verification profile")
    parser.add_argument("--lake", default="lake", help="Lake executable for artifact verification")
    args = parser.parse_args(argv)

    try:
        trace = (
            _export_verified_artifact(args)
            if args.format == "artifact"
            else _extract_trace(args.lean, args.source.resolve(), args.theorem)
        )
    except subprocess.CalledProcessError as exc:
        print(exc.stderr or exc.stdout or str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as exc:
        print(f"Could not extract the Lean proof: {exc}", file=sys.stderr)
        return 1

    if args.format in {"artifact", "json"}:
        print(json.dumps(trace, ensure_ascii=False, indent=2))
    elif args.format == "text":
        sys.stdout.write(render_text(trace))
    else:
        sys.stdout.write(render_html(trace))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
