"""Lean text matching: comments, declarations, propositions and verified-proof identity.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import re
from typing import Any

from pals_agent.explanations import target_matches_statement
from pals_agent.lean_target import LeanTargetDeclaration, extract_single_target_declaration


def _without_lean_comments(source: str) -> str:
    output: list[str] = []
    index = 0
    block_depth = 0
    in_string = False
    in_quoted_identifier = False
    escaped = False
    while index < len(source):
        if block_depth > 0:
            if source.startswith("/-", index):
                block_depth += 1
                index += 2
            elif source.startswith("-/", index):
                block_depth -= 1
                index += 2
            else:
                if source[index] == "\n":
                    output.append("\n")
                index += 1
            continue
        if in_quoted_identifier:
            character = source[index]
            output.append("\n" if character == "\n" else " ")
            index += 1
            if character == "»":
                in_quoted_identifier = False
            continue
        if in_string:
            character = source[index]
            output.append("\n" if character == "\n" else " ")
            index += 1
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if source.startswith("--", index):
            newline = source.find("\n", index + 2)
            if newline < 0:
                break
            output.append("\n")
            index = newline + 1
            continue
        if source.startswith("/-", index):
            block_depth = 1
            index += 2
            continue
        character = source[index]
        output.append(" " if character in {'"', "«"} else character)
        index += 1
        if character == '"':
            in_string = True
        elif character == "«":
            in_quoted_identifier = True
    return "".join(output)


def _top_level_declarations(source: str) -> list[re.Match[str]]:
    declarations: list[re.Match[str]] = []
    depth = 0
    index = 0
    pattern = re.compile(r"(?:theorem|example)\b")
    while index < len(source):
        character = source[index]
        if character in "([{":
            depth += 1
        elif character in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0:
            declaration = pattern.match(source, index)
            if declaration is not None and (
                index == 0 or not (source[index - 1].isalnum() or source[index - 1] == "_")
            ):
                declarations.append(declaration)
                index = declaration.end()
                continue
        index += 1
    return declarations


def _theorem_propositions(lean_code: str) -> list[str]:
    source = _without_lean_comments(lean_code)
    propositions: list[str] = []
    for declaration in _top_level_declarations(source):
        depth = 0
        proposition_start: int | None = None
        index = declaration.end()
        while index < len(source):
            character = source[index]
            if character in "([{":
                depth += 1
            elif character in ")]}":
                depth = max(0, depth - 1)
            elif (
                depth == 0
                and proposition_start is None
                and character == ":"
                and not source.startswith(":=", index)
            ):
                proposition_start = index + 1
            if depth == 0 and source.startswith(":=", index):
                if proposition_start is not None:
                    propositions.append(source[proposition_start:index])
                break
            index += 1
    return propositions


def _target_matches_statement(
    statement: str,
    target_declaration: LeanTargetDeclaration,
) -> bool:
    """Deterministic check before the independent semantic review (see explanations)."""
    return target_matches_statement(statement, target_declaration)


def _verified_candidate_matches_statement(statement: str, lean_code: str) -> bool:
    """Reject missing, ambiguous, or deterministically unrelated candidates."""
    target_declaration = extract_single_target_declaration(lean_code)
    return target_declaration is not None and _target_matches_statement(
        statement,
        target_declaration,
    )


def _persisted_target_declaration(
    proof_job: dict[str, Any],
    lean_code: str,
) -> LeanTargetDeclaration | None:
    status_context = proof_job.get("status_context")
    raw_target = (
        status_context.get("target_declaration") if isinstance(status_context, dict) else None
    )
    target_declaration = extract_single_target_declaration(lean_code)
    if (
        target_declaration is None
        or not isinstance(raw_target, dict)
        or set(raw_target) != {"kind", "name", "proposition"}
        or raw_target != target_declaration.as_dict()
    ):
        return None
    return target_declaration


def _same_verified_proof(
    payload: Any,
    *,
    proof_job_id: str,
    theorem_statement: str,
    lean_code: str,
) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("id") == proof_job_id
        and payload.get("state") == "verified"
        and isinstance(payload.get("theorem_statement"), str)
        and payload.get("theorem_statement") == theorem_statement
        and isinstance(payload.get("lean_code"), str)
        and bool(payload.get("lean_code"))
        and payload.get("lean_code") == lean_code
    )
