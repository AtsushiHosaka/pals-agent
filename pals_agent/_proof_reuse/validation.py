"""Validation of model output and request input: instance selection, intent, preflight and
premises.

Moved without change from ``pals_agent/proof_reuse.py`` (pals#493); ``pals_agent.proof_reuse`` re-
exports every name.
"""

from __future__ import annotations

import json
import unicodedata
from typing import Any

from pals_agent._proof_reuse.schemas import (
    _LANGUAGES,
    _RECIPE_INTENT_SCHEMA,
    MAX_ROUNDS,
    ProofReuseError,
)
from pals_agent.chat_images import current_chat_images
from pals_agent.math_conventions import IDS as CONVENTION_IDS
from pals_agent.recipe_search import bounded_text


def _valid_instance_selection(value: dict[str, Any]) -> bool:
    identifier, revision, bindings = (
        value["instance_recipe_id"], value["instance_recipe_revision"], value["bindings"])
    return (
        (identifier is None) == (revision is None)
        and (identifier is None or isinstance(identifier, str))
        and (revision is None or type(revision) is int)
        and isinstance(bindings, list) and len(bindings) <= 8
        and all(isinstance(item, dict) and set(item) == {"variable", "value"}
                and all(isinstance(item[key], str) for key in item) for item in bindings)
    )


def _validate_recipe_intent(intent: Any) -> None:
    if (
        not isinstance(intent, dict)
        or set(intent) != set(_RECIPE_INTENT_SCHEMA["properties"])
        or not bounded_text(intent["query"], 8000)
        or not all(bounded_text(intent[field], 20_000) for field in ("domain", "conclusion"))
        or any(not isinstance(intent[field], list) or len(intent[field]) > 64
               or not all(bounded_text(item, 4000) for item in intent[field])
               for field in ("assumptions", "quantifiers"))
        or intent["proof_method_tag"] is not None
        and not bounded_text(intent["proof_method_tag"], 200)
    ):
        raise ProofReuseError("proof_reuse_invalid_response")


def _sanitize_next_input_suggestion(value: Any) -> str | None:
    if not isinstance(value, str) or any(
        unicodedata.category(char) == "Cc"
        or char in "\u2028\u2029"
        or "\ud800" <= char <= "\udfff"
        for char in value
    ):
        return None
    text = value.strip()
    if (
        not 1 <= len(text) <= 160
        or "```" in text
    ):
        return None
    return text



def _validate_json_storage_text(value: Any) -> None:
    """Reject invalid provider text before retaining evidence or binding answer QA.

    PostgreSQL JSONB cannot store NUL or unpaired Unicode surrogates. Never
    rewrite such strings: doing so could change a proof after it is reviewed.
    """
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if "\x00" in item or any("\ud800" <= char <= "\udfff" for char in item):
                raise ValueError("invalid JSON storage text")
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate member")
        result[key] = value
    return result


def _request_input(request: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]]]:
    from pals_agent.chat_images import valid_chat_turn

    statement = request.get("statement")
    language = request.get("output_language")
    turns = request.get("context_turns")
    if (
        not isinstance(statement, str)
        or (not statement.strip() and not current_chat_images())
        or len(statement) > 20000
        or language not in _LANGUAGES
        or not isinstance(turns, list)
        or len(turns) > MAX_ROUNDS
    ):
        raise ProofReuseError("proof_reuse_input_invalid")
    for turn in turns:
        if not valid_chat_turn(turn):
            raise ProofReuseError("proof_reuse_input_invalid")
    if len(json.dumps(turns, ensure_ascii=False).encode()) > 131072:
        raise ProofReuseError("proof_reuse_input_invalid")
    return statement, language, turns


def _conversation_history(request: dict[str, Any]) -> list[dict[str, str]]:
    history = request.get("conversation_history", [])
    if not isinstance(history, list) or len(history) > 10:
        raise ProofReuseError("proof_reuse_input_invalid")
    for turn in history:
        if (
            not isinstance(turn, dict)
            or set(turn) != {"statement", "answer"}
            or not isinstance(turn["statement"], str)
            or not turn["statement"].strip()
            or len(turn["statement"]) > 20000
            or not isinstance(turn["answer"], str)
            or not turn["answer"].strip()
            or len(turn["answer"]) > 60000
        ):
            raise ProofReuseError("proof_reuse_input_invalid")
    try:
        _validate_json_storage_text(history)
        encoded = json.dumps(history, ensure_ascii=False).encode("utf-8")
    except (ValueError, UnicodeError):
        raise ProofReuseError("proof_reuse_input_invalid") from None
    if len(encoded) > 131072:
        raise ProofReuseError("proof_reuse_input_invalid")
    return history


def _text(value: Any, limit: int = 16384, *, empty: bool = True) -> bool:
    return (
        isinstance(value, str) and len(value.encode()) <= limit and (empty or bool(value.strip()))
    )


def _question(value: Any) -> bool:
    return value is None or (
        isinstance(value, dict)
        and set(value) == {"text", "options"}
        and _text(value["text"], 2000, empty=False)
        and isinstance(value["options"], list)
        and len(value["options"]) <= 4
        and all(
            _text(option, 500, empty=False) and len(option) <= 200 for option in value["options"]
        )
        and len(value["options"]) == len(set(value["options"]))
    )


def _validate_preflight(
    value: dict[str, Any], profiles: tuple[str, ...], *, convention_only: bool = False
) -> None:
    # The system, not the model, asks about a listed convention (MCV-003): a needs_input
    # without a question is accepted only when there is such a convention to ask about.
    asks_convention = (
        convention_only
        and value.get("action") == "needs_input"
        and value.get("question") is None
        and isinstance(value.get("premise_check"), dict)
        and bool(value["premise_check"].get("conventions"))
    )
    if (
        type(value["requires_catalog_source"]) is not bool
        or value["action"] not in {"ready", "needs_input", "unsupported"}
        or not _text(value["statement"], empty=value["action"] != "ready")
        or value["profile_id"] is not None
        and value["profile_id"] not in profiles
        or not _question(value["question"])
        or not _text(value["reason"], 4000)
        or (
            (value["action"] == "needs_input") != (value["question"] is not None)
            and not asks_convention
        )
        or not _premise_check(value["premise_check"])
    ):
        raise ProofReuseError("proof_reuse_invalid_response")


def _premise_check(value: Any) -> bool:
    # Bounds keep a fallback question within the API's 2,000-character question text.
    def items(entries: Any, count: int, size: int) -> bool:
        return isinstance(entries, list) and len(entries) <= count and all(
            _text(entry, size, empty=False) for entry in entries
        )

    return (
        isinstance(value, dict)
        and set(value)
        == {"counterexample", "truth_depends_on", "assumed_defaults", "conventions"}
        and _text(value["counterexample"], 1000)
        and items(value["truth_depends_on"], 4, 300)
        and items(value["assumed_defaults"], 8, 500)
        and isinstance(value["conventions"], list)
        and all(item in CONVENTION_IDS for item in value["conventions"])
        and len(set(value["conventions"])) == len(value["conventions"])
    )
