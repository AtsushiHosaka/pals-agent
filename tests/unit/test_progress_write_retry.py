"""One failed progress write must not throw away a paid generation (#140)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any, cast

import pytest

from pals_agent.api_client import PalsApiError, ProofJobNotFoundError
from pals_agent.openmath import OpenMathStructuringError
from pals_agent.settings import AgentSettings
from pals_agent.worker import SqsProofWorker
from tests.unit.test_worker import ExplainerThatMustNotRun, RecordingApi

_STAGES = ("retrieving_context", "drafting", "sketching", "proving")


class CountingPipeline:
    """Stands for the paid generation: it runs once and publishes its stages."""

    def __init__(self) -> None:
        self.runs = 0

    def run_statement(self, *, on_status: Any, **_kwargs: Any) -> Any:
        self.runs += 1
        for stage in _STAGES:
            on_status(stage, [], None, None, {})
        # Ends the delivery as a published failure, before any candidate import.
        raise OpenMathStructuringError("end of generation")


class FlakyApi(RecordingApi):
    def __init__(self, *failures: PalsApiError | None) -> None:
        super().__init__()
        self.failures = list(failures)
        self.attempts: list[str] = []

    def update_proof_job(self, **kwargs: Any) -> dict[str, Any]:
        self.attempts.append(kwargs["state"])
        failure = self.failures.pop(0) if self.failures else None
        if failure is not None:
            raise failure
        return super().update_proof_job(**kwargs)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []
    monkeypatch.setattr("time.sleep", delays.append)
    return delays


def _deliver(api: FlakyApi, pipeline: CountingPipeline) -> bool:
    worker = SqsProofWorker(
        settings=cast(AgentSettings, SimpleNamespace()),
        api_client=api,
        pipeline=pipeline,
        explainer=ExplainerThatMustNotRun(),
    )
    return worker.process_proof_job(
        "job-1",
        claim_id="11111111-1111-4111-8111-111111111111",
        extend_visibility=lambda _seconds: None,
    )


@pytest.mark.parametrize("status_code", [None, 500, 503])
def test_one_transient_write_failure_is_retried_and_generation_continues(
    status_code: int | None, sleeps: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    api = FlakyApi(None, PalsApiError("unavailable", status_code=status_code))
    pipeline = CountingPipeline()

    with caplog.at_level(logging.WARNING):
        assert _deliver(api, pipeline) is True

    assert pipeline.runs == 1
    assert [update["state"] for update in api.updates] == [*_STAGES, "failed"]
    assert api.attempts.count("drafting") == 2
    assert sleeps == [0.5]
    assert "worker_progress_write_retry outcome=recovered attempts=2" in caplog.text


def test_retries_are_bounded_and_then_leave_the_receipt(
    sleeps: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    api = FlakyApi(*[PalsApiError("unavailable", status_code=503)] * 9)

    with caplog.at_level(logging.WARNING), pytest.raises(PalsApiError):
        _deliver(api, CountingPipeline())

    assert api.attempts == ["retrieving_context"] * 3
    assert sleeps == [0.5, 1.0]
    assert "worker_progress_write_retry outcome=exhausted attempts=3" in caplog.text


@pytest.mark.parametrize(
    "failure",
    [
        PalsApiError("conflict", status_code=409),
        PalsApiError("invalid", status_code=422),
        ProofJobNotFoundError("gone", status_code=404),
    ],
)
def test_a_refused_write_is_not_retried(failure: PalsApiError, sleeps: list[float]) -> None:
    api = FlakyApi(failure)

    with pytest.raises(PalsApiError):
        _deliver(api, CountingPipeline())

    assert api.attempts == ["retrieving_context"]
    assert sleeps == []
