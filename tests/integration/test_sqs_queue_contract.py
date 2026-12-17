"""``run_once`` against an SQS implementation, not a hand-written queue (pals-agent#146).

moto keeps real queue state and answers through botocore's own wire format, so receive counts,
visibility, deletion and the attribute names the worker reads are checked together. No AWS
account, network or container is used.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import boto3
import moto.sqs.models
import pytest
from moto import mock_aws

from pals_agent.worker import SqsProofWorker

_REGION = "ap-northeast-1"


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, str]]:
    # Placeholder credentials: a request that ever escaped the fake must not carry real ones.
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        sqs = boto3.client("sqs", region_name=_REGION)
        url = sqs.create_queue(
            QueueName="proof-jobs", Attributes={"VisibilityTimeout": "300"}
        )["QueueUrl"]
        yield sqs, url


def _worker(url: str, stop: Callable[[], bool] = lambda: False) -> SqsProofWorker:
    settings = SimpleNamespace(
        proof_jobs_queue_url=url, proof_requests_queue_url=None, aws_endpoint_url=None,
        aws_region=_REGION, worker_idle_sleep_seconds=0, worker_shared_secret="secret",
        api_base_url="http://api.invalid",
    )
    return SqsProofWorker(
        settings=settings, api_client=None, pipeline=None, explainer=None,
        proof_request_processor=None, lane="all", stop_requested=stop,
    )


def _controlled_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Returns ``advance(seconds)``, which moves moto's SQS clock forward."""
    real = moto.sqs.models.unix_time_millis
    skew_ms = [0.0]
    monkeypatch.setattr(moto.sqs.models, "unix_time_millis", lambda: real() + skew_ms[0])

    def advance(seconds: float) -> None:
        skew_ms[0] += seconds * 1000

    return advance


def _send_proof_job(sqs: Any, url: str, job_id: str) -> None:
    """The envelope the worker accepts for a proof job: the id as the body, with attributes."""
    sqs.send_message(
        QueueUrl=url, MessageBody=job_id,
        MessageAttributes={"proof_job_id": {"DataType": "String", "StringValue": job_id}},
    )


def _receivable(sqs: Any, url: str) -> int:
    """Messages another consumer could take now; receives them with a zero timeout."""
    received = sqs.receive_message(
        QueueUrl=url, MaxNumberOfMessages=10, VisibilityTimeout=0, WaitTimeSeconds=0
    )
    return len(received.get("Messages", []))


def _total(sqs: Any, url: str) -> int:
    attributes = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["All"])["Attributes"]
    return int(attributes["ApproximateNumberOfMessages"]) + int(
        attributes["ApproximateNumberOfMessagesNotVisible"]
    )


def test_receive_count_visibility_and_delete_follow_the_queue(
    queue: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sqs, url = queue
    advance = _controlled_clock(monkeypatch)
    job_id = str(uuid4())
    _send_proof_job(sqs, url, job_id)
    attempts: list[int | None] = []
    outcomes: list[tuple[int, bool]] = [(600, False), (0, False), (600, True)]

    def process(
        self: SqsProofWorker, task_id: str, *, claim_id: str,
        extend_visibility: Callable[[int], None], delivery_attempt: int | None,
    ) -> bool:
        assert task_id == job_id and claim_id
        attempts.append(delivery_attempt)
        seconds, acknowledged = outcomes[len(attempts) - 1]
        extend_visibility(seconds)
        return acknowledged

    monkeypatch.setattr(SqsProofWorker, "process_proof_job", process)

    assert _worker(url).run_once()
    assert attempts == [1]
    assert _receivable(sqs, url) == 0 and _total(sqs, url) == 1  # hidden, not deleted
    advance(301)  # past the queue's own 300 s: only the extension keeps it hidden
    assert _receivable(sqs, url) == 0 and _total(sqs, url) == 1
    advance(300)  # past the 600 s the worker asked for
    assert _receivable(sqs, url) == 1

    sqs.purge_queue(QueueUrl=url)
    _send_proof_job(sqs, url, job_id)
    attempts.clear()
    outcomes[:] = [(0, False), (600, True)]
    assert _worker(url).run_once()  # returned to the queue at once
    assert _worker(url).run_once()
    assert attempts == [1, 2]
    assert _total(sqs, url) == 0  # acknowledged: deleted, not merely hidden


def test_a_stop_during_the_long_poll_returns_the_receipt_at_once(
    queue: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sqs, url = queue
    _send_proof_job(sqs, url, str(uuid4()))
    monkeypatch.setattr(
        SqsProofWorker, "process_proof_job",
        lambda *args, **kwargs: pytest.fail("processed while stopping"),
    )

    assert not _worker(url, stop=lambda: True).run_once()

    assert _receivable(sqs, url) == 1 and _total(sqs, url) == 1
