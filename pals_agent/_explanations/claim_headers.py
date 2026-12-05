"""Local claim headers of the Lean source that an explanation must cite.

Moved without change from ``pals_agent/explanations.py`` (pals#493); ``pals_agent.explanations``
re-exports every name.
"""

from __future__ import annotations

import json
import re

from pals_agent._explanations.instructions import _CLAIM_HEADER_INSTRUCTION
from pals_agent._explanations.types import ExplanationSection
from pals_agent.lean_target import _without_lean_comments_and_literals


def _claim_header_prompt(lean_code: str) -> str:
    headers = _local_claim_headers(lean_code)
    if not headers:
        return ""
    return (
        f"\n\n{_CLAIM_HEADER_INSTRUCTION}\n"
        "Required multi-line local claim header ranges (each range must be covered in one "
        f"section):\n{json.dumps(headers)}"
    )


def _local_claim_headers(source: str) -> list[tuple[int, int]]:
    """Find multi-line assignment-backed have headers, ignoring comments and literals.

    Line numbers follow `str.splitlines()`, the contract of the references. This is bounded
    source coverage, not a complete Lean parser or a dependency analysis, and it never
    extends or fabricates a model-supplied reference.
    """
    masked = _without_lean_comments_and_literals("\n".join(source.splitlines()))
    headers = []
    for declaration in re.finditer(r"(?m)^(?P<indent>[ \t]*)(?:[·+]\s*)?have\b", masked):
        start = masked.count("\n", 0, declaration.start()) + 1
        depth = 0
        end = None
        for index in range(declaration.end(), len(masked) - 1):
            character = masked[index]
            if depth == 0 and masked.startswith(":=", index):
                end = masked.count("\n", 0, index) + 1
                break
            if character in "([{":
                depth += 1
            elif character in ")]}":
                depth = max(0, depth - 1)
            elif character == "\n" and depth == 0:
                following = masked[index + 1 :].split("\n", 1)[0]
                # A later have must not supply the delimiter for an earlier tactic-style have
                # without an explicit assignment.
                indentation = len(following) - len(following.lstrip(" \t"))
                if following.strip() and (
                    re.match(r"[ \t]*(?:[·+]\s*)?have\b", following)
                    or re.match(r"[ \t]*[·+]", following)
                    or (
                        indentation <= len(declaration.group("indent"))
                        and not following.lstrip().startswith(":=")
                    )
                ):
                    break
        if end is not None and end > start:
            headers.append((start, end))
    return headers


def _require_local_claim_headers(sections: list[ExplanationSection], source: str) -> None:
    for start, end in _local_claim_headers(source):
        if not any(
            all(
                any(ref.start_line <= line <= ref.end_line for ref in section.references)
                for line in range(start, end + 1)
            )
            for section in sections
        ):
            raise ValueError(
                f"Complete local claim header {start}-{end} is missing from references"
            )
