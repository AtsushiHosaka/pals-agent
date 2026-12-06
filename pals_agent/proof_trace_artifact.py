"""Source-bound proof trace artifacts for trusted local evaluation.

Production attachment must construct the binding from the accepted verifier result,
not from user-supplied proof metadata.
"""

from __future__ import annotations

import hashlib
from typing import Any

from pals_agent.lean_profiles import LibraryProfile
from pals_agent.models import VerificationResult, library_trust_of

SCHEMA_VERSION = "pals.proof-trace.v1"


def build_proof_trace_artifact(
    trace: dict[str, Any],
    *,
    source: bytes,
    theorem: str,
    profile: LibraryProfile,
    workspace_manifest_sha256: str,
    verification: VerificationResult,
) -> dict[str, Any]:
    """Bind an extracted tree to the independently supplied source and verification."""
    if not verification.success:
        raise ValueError("A proof trace requires successful verification")
    digest = hashlib.sha256(source).hexdigest()
    if trace["sourceSha256"] != digest or trace["theorem"] != theorem:
        raise ValueError("Trace does not match the verified source and theorem")
    if trace["leanVersion"] != profile.lean_version.removeprefix("leanprover/lean4:v"):
        raise ValueError("Trace Lean version does not match the pinned verification profile")

    source_text = source.decode("utf-8")
    labels = trace["explanations"]
    known: set[str] = set()
    completed: set[str] = set()

    def step(node: dict[str, Any], start: int, end: int) -> dict[str, Any]:
        node_id = node["id"]
        if node_id in known:
            raise ValueError(f"Duplicate proof step ID: {node_id}")
        known.add(node_id)
        span = node["span"]
        left, right = span["start"], span["end"]
        if type(left) is not int or type(right) is not int or not start <= left < right <= end:
            raise ValueError(f"Proof step has an invalid source span: {node_id}")
        if source[left:right].decode("utf-8") != node["source"]:
            raise ValueError(f"Proof step does not match the source at its span: {node_id}")
        refs = node["dependsOn"]
        if any(ref not in completed for ref in refs):
            raise ValueError(f"Proof step references an unavailable earlier step: {node_id}")

        result = {
            "id": node_id,
            "kind": node["kind"],
            "text": labels[node_id],
            "sourceSpan": {"startByte": left, "endByte": right},
            "children": [step(child, left, right) for child in node["children"]],
            "dependsOn": refs,
            "detailStatus": node["detailStatus"],
            "goalsBefore": node["goalsBefore"],
            "goalsAfter": node["goalsAfter"],
        }
        for key in (
            "inference",
            "introducedBinders",
            "goalTransitions",
            "rewriteClosesByReflexivity",
            "calcLinksKnown",
            "claim",
            "certifiedSimplification",
            "certifiedSimpa",
            "existentialWitnesses",
            "witnessGoals",
            "witnessInferences",
            "positivityProof",
            "linarithCertificate",
            "simpRewriteTrace",
            "certifiedRingNormalization",
            "certifiedAbelNormalization",
            "certifiedNumericCalculation",
            "structuralEvidence",
        ):
            if key in node:
                result[key] = node[key]
        if rewrites := node.get("rewriteSteps"):
            anchored_rewrites = []
            for rewrite in rewrites:
                item = dict(rewrite)
                start_byte, end_byte = (item["span"][key] for key in ("start", "end"))
                if (
                    type(start_byte) is not int
                    or type(end_byte) is not int
                    or not left <= start_byte < end_byte <= right
                ):
                    raise ValueError(f"Rewrite has an invalid source span: {node_id}")
                source[start_byte:end_byte].decode("utf-8")
                del item["span"]
                item["sourceSpan"] = {"startByte": start_byte, "endByte": end_byte}
                anchored_rewrites.append(item)
            result["rewriteSteps"] = anchored_rewrites
        completed.add(node_id)
        return result

    steps = [step(node, 0, len(source)) for node in trace["root"]["children"]]
    trust = library_trust_of(verification)

    return {
        "schemaVersion": SCHEMA_VERSION,
        "language": trace["language"],
        "theorem": theorem,
        "statement": trace["statement"],
        "statementBinders": trace.get("statementBinders", []),
        "statementConclusion": trace.get("statementConclusion", ""),
        "statementConclusionConcept": trace.get("statementConclusionConcept"),
        "preamble": trace["preamble"],
        "expositionStatus": trace["expositionStatus"],
        "source": {"encoding": "utf-8", "sha256": digest, "text": source_text},
        "verification": {
            "kind": "local-kernel-audit",
            "profile": profile.name,
            "leanVersion": trace["leanVersion"],
            "libraryRevisions": dict(profile.pins),
            "workspaceManifestSha256": workspace_manifest_sha256,
            "libraryTrust": trust if trust and trust["recorded"] else None,
        },
        "steps": steps,
    }
