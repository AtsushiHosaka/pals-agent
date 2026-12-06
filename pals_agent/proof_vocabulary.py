"""Reviewed mathematical wording for exact Lean concepts and declarations."""

from __future__ import annotations

import json
from functools import cache
from importlib.resources import files
from typing import Any, cast


@cache
def vocabulary() -> dict[str, Any]:
    data = json.loads(
        files("pals_agent.content_dictionaries")
        .joinpath("proof-vocabulary-v1.json")
        .read_text(encoding="utf-8")
    )
    if data.get("schemaVersion") != "pals.proof-vocabulary.v1":
        raise ValueError("Unsupported proof vocabulary version")
    return cast(dict[str, Any], data)


def _module_root(module: str) -> str:
    return module.partition(".")[0]


def declaration_term(rule: str, module: str) -> dict[str, str] | None:
    """Look up an attested declaration by its name and actual owning module."""
    entry = vocabulary()["declarations"].get(rule)
    if entry and entry["moduleRoot"] == _module_root(module):
        return cast(dict[str, str], entry)
    return None


_BINARY_LOGIC = {
    "and": "{0} and {1}",
    "or": "{0} or {1}",
    "iff": "{0} if and only if {1}",
    "implies": "if {0}, then {1}",
}


def _logic_phrase(concept: dict[str, Any], fallback: str) -> str:
    operator = concept["logic"]
    args = concept.get("args")
    if not isinstance(operator, str) or not isinstance(args, list):
        return fallback
    parts: list[str] = []
    for arg in args:
        if not isinstance(arg, dict) or not isinstance(arg.get("text"), str):
            return fallback
        child = arg.get("concept")
        phrase = concept_phrase(child, arg["text"])
        child_operator = child.get("logic") if isinstance(child, dict) else None
        associative_chain = operator in {"and", "or"} and child_operator == operator
        if child_operator and not associative_chain and operator in {"and", "or", "iff"}:
            phrase = f"({phrase})"
        parts.append(phrase)

    if operator in _BINARY_LOGIC and len(parts) == 2:
        return _BINARY_LOGIC[operator].format(*parts)
    if operator == "not" and len(parts) == 1:
        return f"it is not the case that {parts[0]}"
    if operator in {"exists", "forall"} and len(parts) == 1:
        binder = concept.get("binder")
        if isinstance(binder, dict) and all(
            isinstance(binder.get(key), str) and binder[key] for key in ("name", "type")
        ):
            prefix = "there exists" if operator == "exists" else "for every"
            connector = " such that " if operator == "exists" else ", "
            return f"{prefix} {binder['name']} of type {binder['type']}{connector}{parts[0]}"
    return fallback


def concept_phrase(concept: object, fallback: str) -> str:
    """Read an elaborated proposition using the dictionary when the arguments match."""
    if not isinstance(concept, dict):
        return fallback
    if "logic" in concept:
        return _logic_phrase(concept, fallback)
    head, module, args = (concept.get(key) for key in ("id", "module", "args"))
    if not isinstance(head, str) or not isinstance(module, str) or not isinstance(args, list):
        return fallback
    entry = vocabulary()["concepts"].get(head)
    if (
        not entry
        or entry["moduleRoot"] != _module_root(module)
        or not entry["template"]
        or len(args) != entry["arity"]
        or not all(isinstance(arg, str) and arg for arg in args)
    ):
        return fallback
    variant = concept.get("variant")
    template = entry["template"]
    if isinstance(variant, str):
        template = entry.get("variants", {}).get(variant, template)
    return str(template.format(*args))
