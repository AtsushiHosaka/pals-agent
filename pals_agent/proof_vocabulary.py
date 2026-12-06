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


def concept_phrase(concept: object, fallback: str) -> str:
    """Read an elaborated proposition using the dictionary when the arguments match."""
    if not isinstance(concept, dict):
        return fallback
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
    return str(entry["template"].format(*args))
