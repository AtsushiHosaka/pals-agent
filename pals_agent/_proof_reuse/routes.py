"""Refutation plans, conventions, decisions, the Lean route and candidate payloads.

Moved without change from ``pals_agent/proof_reuse.py`` (pals#493); ``pals_agent.proof_reuse`` re-
exports every name.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

import rfc8785

from pals_agent._proof_reuse.schemas import (
    _CHOICE_QUESTION,
    _COUNTEREXAMPLE_QUESTION,
    DECISION_SCHEMA,
    MAX_ROUNDS,
    ProofReuseError,
    ProofReuseResult,
    RecipeLookup,
)
from pals_agent._proof_reuse.validation import _question, _text
from pals_agent.math_conventions import IDS as CONVENTION_IDS
from pals_agent.math_conventions import MEANINGS as CONVENTION_MEANINGS
from pals_agent.math_conventions import known_readings, with_readings
from pals_agent.natural_draft_evidence import NaturalDraftRetrievalResult
from pals_agent.proof_flow_runtime import DraftRetrievalResult
from pals_agent.proof_instantiation import (
    InstantiationError,
    instantiate_universal,
    universal_numeric_parameters,
)

_REFUTATION_STATEMENT = {
    "en": "Show that the following claim is false by proving its negation.\n"
    "Claim: {claim}\nSuggested counterexample: {counterexample}",
    "ja": "次の主張が偽であることを、その否定を証明して示せ。\n"
    "主張：{claim}\n反例の候補：{counterexample}",
    "zh-Hans": "证明以下命题是错误的（证明其否定）。\n命题：{claim}\n反例候选：{counterexample}",
    "zh-Hant": "證明以下命題是錯誤的（證明其否定）。\n命題：{claim}\n反例候選：{counterexample}",
}


def _refutation_plan(
    preflight: dict[str, Any],
    turns: list[dict[str, str]],
    language: str,
    evidence: dict[str, Any],
    *,
    lean_flow: bool,
) -> dict[str, Any] | None:
    """A refute plan once the learner has answered and a counterexample is still reported."""

    counterexample = preflight["premise_check"]["counterexample"].strip()
    if not lean_flow or not turns or not counterexample:
        return None
    claim = with_readings(preflight["statement"], evidence.get("applied_conventions") or [])
    statement = _REFUTATION_STATEMENT[language].format(claim=claim, counterexample=counterexample)
    if len(statement) > 20_000:
        return None
    return {
        "kind": "refute",
        "statement": statement,
        "claim": claim,
        "counterexample": counterexample,
    }


def _convention_data(conventions: dict[str, Any]) -> list[dict[str, Any]]:
    known = known_readings(conventions)
    return [
        {"id": item, "meaning": CONVENTION_MEANINGS[item], "known_reading": known.get(item)}
        for item in CONVENTION_IDS
    ]


def _premise_question(check: dict[str, Any], language: str) -> dict[str, Any] | None:
    """The learner is asked first even when the model reported a problem without asking."""

    counterexample = check["counterexample"].strip()
    if counterexample:
        text, option = _COUNTEREXAMPLE_QUESTION[language]
        return {"text": text.format(counterexample), "options": [option]}
    if check["truth_depends_on"]:
        separator = "、" if language in {"ja", "zh-Hans", "zh-Hant"} else "; "
        choices = separator.join(item.strip() for item in check["truth_depends_on"])
        return {"text": _CHOICE_QUESTION[language].format(choices), "options": []}
    return None


def _validate_decision(value: dict[str, Any]) -> None:
    if (
        value["action"] not in {"answer", "needs_input", "uncertain", "unsupported"}
        or value["mode"] not in {"direct", "instantiate", "derive", "none"}
        or not isinstance(value["source_ids"], list)
        or len(value["source_ids"]) > 3
        or not all(_text(v, 128, empty=False) for v in value["source_ids"])
        or not isinstance(value["substitutions"], list)
        or len(value["substitutions"]) > 8
        or not isinstance(value["premises"], list)
        or len(value["premises"]) > 24
        or type(value["dependency_cycle"]) is not bool
        or not _question(value["question"])
        or not all(
            _text(value[key], 16384)
            for key in ("conclusion", "answer", "supporting_proof", "reason")
        )
        or (value["action"] == "needs_input") != (value["question"] is not None)
    ):
        raise ProofReuseError("proof_reuse_invalid_response")
    for item in value["premises"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"statement", "justification"}
            or not all(_text(text, 2000, empty=False) for text in item.values())
        ):
            raise ProofReuseError("proof_reuse_invalid_response")
    for item in value["substitutions"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"variable", "term_openmath_xml"}
            or not all(_text(text, 4000, empty=False) for text in item.values())
        ):
            raise ProofReuseError("proof_reuse_invalid_response")


_CATALOG_REVIEW = (
    "This answer reuses an admitted catalog theorem whose Lean 4 source (lean_source, with "
    "its theorem statement in lean_target) was compiled when it was admitted. Approve only "
    "if lean_target states exactly the requested claim (same objects, domain, assumptions "
    "and goal, nothing weaker or stronger) and the answer is a faithful explanation of that "
    "Lean proof. The answer must not claim that a compiler ran for this request. "
)


def _lean_route(
    decision: dict[str, Any],
    candidates: list[dict[str, Any]],
    preflight: dict[str, Any],
    turns: list[dict[str, str]],
    evidence: dict[str, Any],
    recipe_lookup: RecipeLookup,
    retrieval: Any,
) -> ProofReuseResult | dict[str, Any]:
    """Map the decision onto Lean (PFR-010-012). A dict means catalog reuse with that Recipe."""

    if decision["action"] == "needs_input":
        return _non_answer(decision, turns, evidence)
    if decision["action"] == "unsupported" and preflight["requires_catalog_source"]:
        return _non_answer(decision, turns, evidence)
    # MCV-005: every adopted reading reaches the Lean formalization and its review verbatim.
    statement = with_readings(preflight["statement"], evidence.get("applied_conventions") or [])
    dsp = ProofReuseResult(
        "formal", None, None, None, evidence, {"kind": "dsp", "statement": statement}
    )
    selected = {item["draft_id"]: item for item in candidates}
    ids = decision["source_ids"]
    if (
        decision["action"] != "answer"
        or decision["mode"] not in ("direct", "instantiate")
        or len(ids) != 1
        or ids[0] not in selected
        or decision["dependency_cycle"]
    ):
        evidence["lean_route"] = "dsp"
        return dsp
    source = {key: selected[ids[0]][key] for key in ("draft_id", "revision", "statement")}
    recipes = recipe_lookup([source])
    evidence["lean_recipes"] = [
        {key: recipe[key] for key in ("recipe_id", "recipe_revision", "lean_sha256")}
        for recipe in recipes
    ]
    if not recipes:
        evidence["lean_route"] = "dsp"
        return dsp
    recipe = recipes[0]
    if decision["mode"] == "direct":
        evidence["lean_route"] = "catalog_reuse"
        return dict(recipe, source=source)
    try:
        instantiate_universal(
            selected[ids[0]]["openmath_xml"],
            decision["substitutions"],
            target=(
                ""
                if retrieval.compatibility.get("catalog_contract")
                == "pals.proof-request-draft-candidates.v1"
                else retrieval.query_openmath
            ),
        )
    except InstantiationError:
        evidence["lean_route"] = "dsp"
        return dsp
    evidence["lean_route"] = "instantiate"
    return ProofReuseResult(
        "formal", None, None, None, evidence,
        {
            "kind": "instantiate",
            "statement": statement,
            "recipe_id": recipe["recipe_id"],
            "recipe_revision": recipe["recipe_revision"],
            "lean_sha256": recipe["lean_sha256"],
            "substitutions": [
                {"variable": item["variable"], "term_openmath_xml": item["term_openmath_xml"]}
                for item in decision["substitutions"]
            ],
        },
    )


def _non_answer(
    decision: dict[str, Any], turns: list[dict[str, str]], evidence: dict[str, Any]
) -> ProofReuseResult:
    if decision["action"] == "needs_input" and len(turns) < MAX_ROUNDS:
        question = decision["question"]
        identifier = hashlib.sha256(rfc8785.dumps(question)).hexdigest()[:24]
        return ProofReuseResult("needs_input", dict(question, id=identifier), None, None, evidence)
    return ProofReuseResult("failed", None, None, "proof_reuse_unsupported", evidence)


def _candidate_payloads(
    retrieval: DraftRetrievalResult | NaturalDraftRetrievalResult,
) -> list[dict[str, Any]]:
    if len(retrieval.contexts) > 8:
        raise ProofReuseError("proof_reuse_catalog_invalid")
    candidates: list[dict[str, Any]] = []
    source_revisions: dict[str, str] = {}
    if retrieval.compatibility.get("catalog_contract") == "pals.proof-request-draft-candidates.v1":
        encoded_revisions = retrieval.compatibility.get("source_revisions_json")
        if not isinstance(encoded_revisions, str):
            raise ProofReuseError("proof_reuse_catalog_invalid")
        source_revisions = json.loads(encoded_revisions)
    for item in retrieval.contexts:
        draft = item.candidate.draft
        payload: dict[str, Any] = {
            "draft_id": draft.id,
            "statement": draft.matched_prompt,
            "openmath_xml": draft.openmath_xml,
            "proof_strategy": draft.proof_strategy,
            "sketch_steps": list(draft.sketch_steps),
        }
        if source_revisions:
            # Exact server 5-field payload identity; never relabel a differently keyed hash.
            payload["revision"] = "sha256:" + source_revisions[draft.id]
        else:
            payload["revision"] = "sha256:" + hashlib.sha256(rfc8785.dumps(payload)).hexdigest()
        # Derive this hint after hashing the original catalog payload. It is not
        # part of the source revision, nor evidence that its sketch is a proof.
        try:
            payload["instantiable_parameters"] = list(
                universal_numeric_parameters(draft.openmath_xml)
            )
        except InstantiationError:
            # Unsupported or ambiguous structure cannot enable instantiation.
            # Direct reconstruction/derivation and independent QA remain available.
            payload["instantiable_parameters"] = []
        candidates.append(payload)
    if len(json.dumps(candidates, ensure_ascii=False).encode()) > 131072:
        raise ProofReuseError("proof_reuse_catalog_invalid")
    return candidates


def _decision_schema(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    schema = copy.deepcopy(DECISION_SCHEMA)
    names = sorted({
        parameter["variable"]
        for candidate in candidates
        for parameter in candidate["instantiable_parameters"]
    })
    substitutions = schema["properties"]["substitutions"]
    if names:
        substitutions["items"]["properties"]["variable"] = {"type": "string", "enum": names}
        substitutions["maxItems"] = 8
    else:
        schema["properties"]["mode"]["enum"] = ["direct", "derive", "none"]
        substitutions["maxItems"] = 0
    return schema
