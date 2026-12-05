from __future__ import annotations

import hashlib
from typing import Any

import pytest

from pals_agent.lean_profiles import LibraryProfile, resolve_profile
from pals_agent.models import VerificationResult
from pals_agent.proof_trace_artifact import SCHEMA_VERSION, build_proof_trace_artifact

_SOURCE = (
    "-- 証明\nhave result : P := by\n  have witness : P := hp\n  exact witness\nexact result\n"
).encode()
_THEOREM = "fixture"
_MANIFEST_SHA256 = hashlib.sha256(b"fixture manifest").hexdigest()
_VERIFIED = VerificationResult(success=True, diagnostics=[], stdout="", stderr="", elapsed_ms=0)


def _node(node_id: str, code: str, kind: str = "exact", **fields: Any) -> dict[str, Any]:
    code_bytes = code.encode()
    start = _SOURCE.index(code_bytes)
    return {
        "id": node_id,
        "kind": kind,
        "source": code,
        "span": {"start": start, "end": start + len(code_bytes)},
        "children": [],
        "dependsOn": [],
        "detailStatus": "described",
        "goalsBefore": ["⊢ P"],
        "goalsAfter": [],
        **fields,
    }


@pytest.fixture
def trace() -> dict[str, Any]:
    return {
        "sourceSha256": hashlib.sha256(_SOURCE).hexdigest(),
        "theorem": _THEOREM,
        "leanVersion": resolve_profile().lean_version.removeprefix("leanprover/lean4:v"),
        "language": "en",
        "statement": "P",
        "preamble": ["Assume P."],
        "expositionStatus": "outlined",
        "explanations": {
            "step-1": "Proof that P.",
            "step-1.1": "By hypothesis, P.",
            "step-1.2": "Use the witness.",
            "step-2": "Use the result.",
        },
        "root": {
            "children": [
                _node(
                    "step-1",
                    "have result : P := by\n  have witness : P := hp\n  exact witness",
                    "have",
                    children=[
                        _node("step-1.1", "have witness : P := hp", "have"),
                        _node("step-1.2", "exact witness", dependsOn=["step-1.1"]),
                    ],
                ),
                _node("step-2", "exact result", dependsOn=["step-1"]),
            ]
        },
    }


def _build(
    trace: dict[str, Any],
    *,
    source: bytes = _SOURCE,
    profile: LibraryProfile | None = None,
    verification: VerificationResult = _VERIFIED,
) -> dict[str, Any]:
    return build_proof_trace_artifact(
        trace,
        source=source,
        theorem=_THEOREM,
        profile=profile or resolve_profile(),
        workspace_manifest_sha256=_MANIFEST_SHA256,
        verification=verification,
    )


def test_artifact_has_root_free_nested_text_and_a_single_source(trace: dict[str, Any]) -> None:
    artifact = _build(trace)

    assert artifact["schemaVersion"] == SCHEMA_VERSION
    assert "root" not in artifact
    assert "explanations" not in artifact
    assert artifact["source"] == {
        "encoding": "utf-8",
        "sha256": hashlib.sha256(_SOURCE).hexdigest(),
        "text": _SOURCE.decode(),
    }
    assert artifact["verification"]["profile"] == resolve_profile().name
    assert artifact["verification"]["workspaceManifestSha256"] == _MANIFEST_SHA256
    parent, finish = artifact["steps"]
    witness, use_witness = parent["children"]
    assert (parent["text"], witness["text"], use_witness["text"], finish["text"]) == (
        "Proof that P.",
        "By hypothesis, P.",
        "Use the witness.",
        "Use the result.",
    )
    assert use_witness["dependsOn"] == [witness["id"]]
    assert finish["dependsOn"] == [parent["id"]]
    for step in (parent, witness, use_witness, finish):
        assert "source" not in step
    span = witness["sourceSpan"]
    assert _SOURCE[span["startByte"] : span["endByte"]].decode() == "have witness : P := hp"


@pytest.mark.parametrize("field", ["sourceSha256", "theorem"])
def test_artifact_rejects_changed_source_identity(trace: dict[str, Any], field: str) -> None:
    trace[field] = "a" * 64 if field == "sourceSha256" else "another_theorem"
    with pytest.raises(ValueError, match="verified source and theorem"):
        _build(trace)


def test_artifact_rejects_source_bytes_that_differ_from_trace(trace: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="verified source and theorem"):
        _build(trace, source=_SOURCE + b"\n")


def test_artifact_rejects_wrong_profile_for_lean_version(trace: dict[str, Any]) -> None:
    profile = LibraryProfile("fixture-4.36", "leanprover/lean4:v4.36.0", "unused", ())
    with pytest.raises(ValueError, match="Lean version"):
        _build(trace, profile=profile)


def test_artifact_rejects_failed_verification(trace: dict[str, Any]) -> None:
    failed = VerificationResult(success=False, diagnostics=[], stdout="", stderr="", elapsed_ms=0)
    with pytest.raises(ValueError, match="successful verification"):
        _build(trace, verification=failed)


@pytest.mark.parametrize(
    "span",
    [
        {"start": 0, "end": len(_SOURCE) + 1},
        {"start": 4, "end": 5},
    ],
    ids=["out-of-bounds", "inside-utf8-code-point"],
)
def test_artifact_rejects_invalid_byte_spans(trace: dict[str, Any], span: dict[str, int]) -> None:
    trace["root"]["children"][0]["span"] = span
    with pytest.raises(ValueError):
        _build(trace)


def test_artifact_rejects_source_that_does_not_match_span(trace: dict[str, Any]) -> None:
    trace["root"]["children"][0]["children"][0]["source"] = "have witness : P := hq"
    with pytest.raises(ValueError, match="does not match the source"):
        _build(trace)


@pytest.mark.parametrize("target", ["step-2", "missing-step", "step-1"])
def test_artifact_requires_completed_dependency_targets(trace: dict[str, Any], target: str) -> None:
    first_child = trace["root"]["children"][0]["children"][0]
    first_child["dependsOn"] = [target]
    with pytest.raises(ValueError, match="unavailable earlier step"):
        _build(trace)
