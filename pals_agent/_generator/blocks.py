"""Untrusted-data blocks and diagnostic formatting used inside generation prompts.

Moved without change from ``pals_agent/generator.py``; ``pals_agent.generator``
re-exports every name.
"""

from __future__ import annotations

from pals_agent.models import GenerationFeedback, ProofRequest
from pals_agent.prompt_safety import (
    MAX_CATALOG_ITEM_CHARS,
    MAX_DIAGNOSTIC_CHARS,
    MAX_DIAGNOSTICS,
    MAX_LEAN_CHARS,
    MAX_MODEL_TEXT_CHARS,
    MAX_PROBLEM_CHARS,
    UNTRUSTED_NOTICE,
    isolation_enabled,
    untrusted_block,
)


def _problem_section(request: ProofRequest) -> str:
    if not isolation_enabled():
        return f"Problem:\n{request.prompt}"
    return (
        f"{UNTRUSTED_NOTICE}\n\nProblem (learner data to formalize and prove):\n"
        + untrusted_block("problem", request.prompt, max_chars=MAX_PROBLEM_CHARS)
    )


def _plain_block(label: str, text: str, limit: int) -> str:
    if not isolation_enabled():
        return text
    return untrusted_block(label, text, max_chars=limit)


def _previous_sketch_block(feedback: GenerationFeedback) -> str:
    sketch = feedback.previous_sketch
    return _lean_block(
        "previous_sketch", sketch.lean_code if sketch is not None else "-- (none)"
    )


def _repair_rationale_block(feedback: GenerationFeedback) -> str:
    return _plain_block(
        "repair_rationale",
        feedback.repair_rationale or "No rationale recorded.",
        MAX_MODEL_TEXT_CHARS,
    )


def _draft_block(text: str) -> str:
    if not isolation_enabled():
        return f"<draft>\n{text}\n</draft>"
    return untrusted_block("draft", text, max_chars=MAX_MODEL_TEXT_CHARS)


def _lean_block(label: str, code: str) -> str:
    if not isolation_enabled():
        return f"```lean\n{code}\n```"
    return untrusted_block(label, code, max_chars=MAX_LEAN_CHARS, code_language="lean")


def _catalog_block(text: str) -> str:
    if not isolation_enabled():
        return text
    return untrusted_block("catalog", text, max_chars=MAX_CATALOG_ITEM_CHARS)


def _diagnostics_for_prompt(diagnostics: tuple[object, ...]) -> str:
    lines = [f"- {_format_diagnostic_for_prompt(diagnostic)}" for diagnostic in diagnostics]
    if not isolation_enabled():
        return "\n".join(lines)
    if len(lines) > MAX_DIAGNOSTICS:
        lines = [*lines[:MAX_DIAGNOSTICS], f"- ({len(lines) - MAX_DIAGNOSTICS} more omitted)"]
    lines = [line[:MAX_DIAGNOSTIC_CHARS] for line in lines]
    if not lines:
        return ""
    return untrusted_block("diagnostics", "\n".join(lines), max_chars=MAX_LEAN_CHARS)


def _prompt_list(items: tuple[str, ...]) -> str:
    if not items:
        return "- (none retained after target redaction)"
    return "\n".join(f"- {item}" for item in items)


def _format_diagnostic_for_prompt(diagnostic: object) -> str:
    code = getattr(diagnostic, "code", None)
    severity = getattr(diagnostic, "severity", "error")
    line = getattr(diagnostic, "line", None)
    column = getattr(diagnostic, "column", None)
    message = getattr(diagnostic, "message", "")
    location = ""
    if line is not None:
        location = f" line {line}"
        if column is not None:
            location += f":{column}"
    code_part = f" [{code}]" if code else ""
    return f"{severity}{location}{code_part}: {message}"
