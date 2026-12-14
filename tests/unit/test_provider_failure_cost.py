"""Paid work that a provider or verifier failure must not trigger (#142, #143, pals#477)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pals_agent.artifacts import FileArtifactStore
from pals_agent.generator import HybridLeanGenerator
from pals_agent.http_transport import HttpDeadlineExceeded, HttpResponse
from pals_agent.models import Diagnostic, GeneratedProof, VerificationResult
from pals_agent.openai import OpenAIError, OpenAIResponsesClient
from pals_agent.pipeline import ApiRepairSeed, ProofPipeline
from pals_agent.usage import usage_scope

_MODEL = "gpt-5.4-nano"
_STATEMENT = "Prove that the square of every even natural number is even."
_LEAN = (
    "```lean\nimport Mathlib\n\n"
    "theorem even_square (n : Nat) (h : Even n) : Even (n ^ 2) := by\n"
    "  exact (Nat.even_pow' (by norm_num)).mpr h\n```"
)
_SKETCH = _LEAN.replace("exact (Nat.even_pow' (by norm_num)).mpr h", "sorry")
_ROUTE = json.dumps({"route": "prove", "rationale": "fix the last step"})


def _ok(text: str) -> dict[str, Any]:
    return {"status": "completed", "output_text": text}


def _cut(text: str, reason: str = "max_output_tokens") -> dict[str, Any]:
    return {"status": "incomplete", "incomplete_details": {"reason": reason}, "output_text": text}


def _http(status: int, code: str) -> HttpResponse:
    return HttpResponse(status, json.dumps({"error": {"code": code, "type": code}}).encode())


_QUOTA = _http(429, "insufficient_quota")
_RATE_LIMITED = _http(429, "rate_limit_exceeded")


class ScriptedTransport:
    """Answers in order and repeats the last answer; counts every provider request."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests = 0

    def request(self, **kwargs: Any) -> HttpResponse:
        answer = self.answers[min(self.requests, len(self.answers) - 1)]
        self.requests += 1
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, HttpResponse):
            return answer
        model = json.loads(kwargs["body"])["model"]
        return HttpResponse(200, json.dumps({"model": model, **answer}).encode())


class FailingVerifier:
    def __init__(self, code: str = "lean.compile_error") -> None:
        self.code = code
        self.calls = 0

    def verify(self, lean_code: str) -> VerificationResult:
        self.calls += 1
        return VerificationResult(
            success=False,
            diagnostics=[Diagnostic(severity="error", code=self.code, message="failed")],
            stdout="",
            stderr="",
            elapsed_ms=1,
        )


def _client(transport: ScriptedTransport) -> OpenAIResponsesClient:
    return OpenAIResponsesClient(api_key="sk-test", transport=transport, sleep=lambda _: None)


def _run(
    tmp_path: Path, transport: ScriptedTransport, verifier: FailingVerifier | None = None
) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    statuses: list[tuple[str, dict[str, Any]]] = []
    ProofPipeline(
        generator=HybridLeanGenerator(model=_MODEL, provider="openai", openai=_client(transport)),
        verifier=verifier or FailingVerifier(),
        artifact_store=FileArtifactStore(tmp_path),
        max_repair_attempts=3,
    ).run_statement(
        statement=_STATEMENT,
        proof_job_id="job-1",
        on_status=lambda state, _d, _uri, _lean, context: statuses.append((state, context)),
    )
    return json.loads((tmp_path / "job-1" / "result.json").read_text()), statuses


def _codes(metadata: dict[str, Any]) -> set[str]:
    return {item["code"] for item in metadata["diagnostics"]}


def _provider_failures(metadata: dict[str, Any]) -> list[str]:
    return [
        item["metadata"]["provider_failure"]
        for item in metadata["diagnostics"]
        if "provider_failure" in item.get("metadata", {})
    ]


@pytest.mark.parametrize("details", [{}, {"reason": "max_output_tokens"}])
@pytest.mark.parametrize("text", ["", _LEAN])
def test_incomplete_details_on_a_completed_response_ends_the_job(
    details: dict[str, Any], text: str
) -> None:
    answer = {"status": "completed", "incomplete_details": details, "output_text": text}
    with pytest.raises(OpenAIError) as caught:
        _client(ScriptedTransport(answer)).generate(model=_MODEL, prompt="prove")

    assert caught.value.private_diagnostics["stage"] == "response_status"
    assert caught.value.failure_kind == "incomplete"


@pytest.mark.parametrize(
    "answer,label",
    [
        (_cut(_LEAN), "max_output_tokens"),
        (_cut(_LEAN, "content_filter"), "content_filter"),
        ({"status": "failed", "output_text": _LEAN}, None),
    ],
)
def test_an_unfinished_response_with_text_is_not_a_success(
    answer: dict[str, Any], label: str | None
) -> None:
    transport = ScriptedTransport({**answer, "usage": {"input_tokens": 3, "output_tokens": 5}})
    usage: list[dict[str, Any]] = []
    with usage_scope(usage.append), pytest.raises(OpenAIError) as caught:
        _client(transport).generate(model=_MODEL, prompt="prove")

    assert caught.value.private_diagnostics["stage"] == "response_status"
    assert caught.value.private_diagnostics.get("incomplete_reason") == label
    assert transport.requests == 1
    # The call was billed, so it is still reported.
    assert [row["output_tokens"] for row in usage] == [5]


@pytest.mark.parametrize(
    "answers,expected_requests,label",
    [
        # Quota: no further call of any kind.
        ((_QUOTA,), 1, "quota"),
        # Rate limit: the client's own three tries for the one call, then stop.
        ((_RATE_LIMITED,), 3, "unavailable"),
        ((_http(503, "server_error"),), 3, "unavailable"),
        ((HttpDeadlineExceeded("deadline"),), 1, "unavailable"),
        ((_http(401, "invalid_api_key"),), 1, "rejected"),
        # A cut-off proof is neither compiled nor repaired.
        ((_ok("plan"), _ok(_SKETCH), _cut(_LEAN)), 3, "incomplete"),
    ],
)
def test_a_provider_failure_ends_the_job_without_a_repair(
    tmp_path: Path, answers: tuple[Any, ...], expected_requests: int, label: str
) -> None:
    transport = ScriptedTransport(*answers)
    verifier = FailingVerifier()

    metadata, statuses = _run(tmp_path, transport, verifier)

    assert transport.requests == expected_requests
    assert verifier.calls == 0
    assert metadata["termination_reason"] == "non_repairable_failure"
    assert "pals.repair_budget_exhausted" not in _codes(metadata)
    assert _provider_failures(metadata) == [label]
    assert [state for state, _ in statuses if state in {"repairing", "failed"}] == ["failed"]


@pytest.mark.parametrize("failure,requests", [(_QUOTA, 4), (_RATE_LIMITED, 6)])
def test_a_provider_failure_stops_repair_route_selection(
    tmp_path: Path, failure: HttpResponse, requests: int
) -> None:
    transport = ScriptedTransport(_ok("plan"), _ok(_SKETCH), _ok(_LEAN), failure)

    metadata, statuses = _run(tmp_path, transport)

    assert transport.requests == requests
    assert metadata["termination_reason"] == "non_repairable_failure"
    assert "pals.repair_route_selection_failed" not in _codes(metadata)
    assert [state for state, _ in statuses if state in {"repairing", "failed"}] == ["failed"]
    assert "selector_attempts" not in statuses[-1][1]


def test_a_provider_failure_inside_a_repair_stops_the_next_repair(tmp_path: Path) -> None:
    transport = ScriptedTransport(_ok("plan"), _ok(_SKETCH), _ok(_LEAN), _ok(_ROUTE), _QUOTA)

    metadata, _statuses = _run(tmp_path, transport)

    assert transport.requests == 5
    assert metadata["termination_reason"] == "non_repairable_failure"
    assert metadata["repairs_used"] == 1


def test_a_provider_failure_after_an_api_compile_failure_ends_the_job(tmp_path: Path) -> None:
    """The deployed mode: the API compiles, and the worker resumes from its failure."""
    transport = ScriptedTransport(_QUOTA)
    statuses: list[tuple[str, dict[str, Any]]] = []
    source = _LEAN.removeprefix("```lean\n").removesuffix("\n```")

    ProofPipeline(
        generator=HybridLeanGenerator(model=_MODEL, provider="openai", openai=_client(transport)),
        verifier=None,
        verification_mode="api_reconcile",
        artifact_store=FileArtifactStore(tmp_path),
        max_repair_attempts=3,
    ).run_statement(
        statement=_STATEMENT,
        proof_job_id="job-1",
        on_status=lambda state, _d, _uri, _lean, context: statuses.append((state, context)),
        api_repair_seed=ApiRepairSeed(
            generated=GeneratedProof(
                lean_code=source, model=_MODEL, raw_model_output=source, provider="openai"
            ),
            verification=FailingVerifier("verifier_compile_failed").verify(source),
            attempt=1,
            repairs_used=0,
        ),
    )

    metadata = json.loads((tmp_path / "job-1.repair-2" / "result.json").read_text())
    assert transport.requests == 1
    assert metadata["termination_reason"] == "non_repairable_failure"
    assert [state for state, _ in statuses] == ["failed"]


def test_a_compile_failure_is_still_repaired(tmp_path: Path) -> None:
    transport = ScriptedTransport(
        _ok("plan"), _ok(_SKETCH), _ok(_LEAN),
        *[_ok(_ROUTE), _ok(_LEAN)] * 3,
    )

    metadata, _statuses = _run(tmp_path, transport)

    assert metadata["termination_reason"] == "repair_budget_exhausted"
    assert metadata["repairs_used"] == 3


@pytest.mark.parametrize(
    "code",
    [
        "lean.sandbox_setup_failed",
        "lean.prlimit_not_found",
        "lean.not_found",
        "lake.not_found",
        "lean.project_not_found",
    ],
)
def test_a_verifier_that_cannot_run_is_not_repaired(tmp_path: Path, code: str) -> None:
    transport = ScriptedTransport(_ok("plan"), _ok(_SKETCH), _ok(_LEAN), _ok(_ROUTE))

    metadata, _statuses = _run(tmp_path, transport, FailingVerifier(code))

    assert transport.requests == 3
    assert metadata["termination_reason"] == "non_repairable_failure"
