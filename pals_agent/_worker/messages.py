"""Parsing SQS messages and claim envelopes; terminal-response checks.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import json
from typing import Any, cast

from pals_agent._worker.claim_validation import _validate_claim_resource
from pals_agent._worker.constants import _CLAIM_STATUSES, _RESOURCE_ID_RE, ClaimStatus, ResourceKind
from pals_agent._worker.ports import AgentTask, _ClaimEnvelope
from pals_agent._worker.values import _is_canonical_uuid4
from pals_agent.runtime_latency import note_latency


def _note_verification_elapsed(proof_job: dict[str, Any]) -> None:
    status_context = proof_job.get("status_context")
    if isinstance(status_context, dict):
        note_latency("lean_verification_ms", status_context.get("verification_elapsed_ms"))


def _parse_claim_envelope(
    payload: Any,
    *,
    resource_kind: ResourceKind,
    resource_id: str,
) -> _ClaimEnvelope:
    if not isinstance(payload, dict):
        raise ValueError("claim response must be an object")
    if set(payload) != {"claim_status", "lease_remaining_ms", "resource"}:
        raise ValueError("claim response fields do not match the API contract")
    raw_status = payload["claim_status"]
    if not isinstance(raw_status, str) or raw_status not in _CLAIM_STATUSES:
        raise ValueError("claim response status is invalid")
    if raw_status == "not_ready" and resource_kind != "clarification":
        raise ValueError("not_ready is valid only for clarification claims")
    status = cast(ClaimStatus, raw_status)
    lease = payload["lease_remaining_ms"]
    resource = payload["resource"]
    if status in {"acquired", "busy"}:
        if type(lease) is not int or lease < 0:
            raise ValueError("active claim response is malformed")
    elif status in {"terminal", "not_ready", "lease_too_short"} and lease is not None:
        raise ValueError("non-lease claim response is malformed")
    if resource is None:
        if status != "lease_too_short" or resource_kind != "explanation":
            raise ValueError("claim response resource is missing")
    else:
        _validate_claim_resource(
            resource,
            resource_kind=resource_kind,
            resource_id=resource_id,
            status=status,
        )
    return _ClaimEnvelope(status=status, lease_remaining_ms=lease)


def _terminal_response_persisted(
    payload: Any,
    *,
    resource_kind: ResourceKind,
    resource_id: str,
) -> bool:
    try:
        envelope = _parse_claim_envelope(
            payload,
            resource_kind=resource_kind,
            resource_id=resource_id,
        )
    except (TypeError, ValueError):
        return False
    return envelope.status == "terminal"


def _failed_terminal_response_persisted(
    payload: Any,
    *,
    resource_kind: ResourceKind,
    resource_id: str,
) -> bool:
    try:
        envelope = _parse_claim_envelope(
            payload,
            resource_kind=resource_kind,
            resource_id=resource_id,
        )
    except (TypeError, ValueError):
        return False
    if envelope.status != "terminal" or not isinstance(payload, dict):
        return False
    resource = payload.get("resource")
    return isinstance(resource, dict) and resource.get("state") == "failed"


def parse_agent_task(body: str) -> AgentTask:
    stripped = body.strip()
    if not stripped:
        raise ValueError("SQS agent task body must not be empty")
    if body.startswith("proof_request:"):
        request_id = body.removeprefix("proof_request:")
        if not _is_canonical_uuid4(request_id):
            raise ValueError("invalid proof request task")
        return AgentTask(kind="proof_request", id=request_id)
    if not stripped.startswith("{"):
        if not _RESOURCE_ID_RE.fullmatch(stripped):
            raise ValueError("Legacy SQS proof task id contains unsupported characters")
        return AgentTask(kind="proof", id=stripped)
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValueError("SQS agent task contains invalid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("SQS agent task JSON must be an object")
    kind = payload.get("kind")
    task_id = payload.get("id")
    if kind == "explanation":
        retry_id = payload.get("retry_id")
        if (
            not isinstance(task_id, str)
            or not _is_canonical_uuid4(task_id)
            or not isinstance(retry_id, str)
            or not _is_canonical_uuid4(retry_id)
        ):
            raise ValueError("invalid explanation retry task")
        expected = f'{{"kind":"explanation","id":"{task_id}","retry_id":"{retry_id}"}}'
        if body != expected:
            raise ValueError("explanation retry task requires exact canonical bytes")
        return AgentTask(kind=kind, id=task_id, retry_id=retry_id)
    if kind != "clarification" or not isinstance(task_id, str) or not _is_canonical_uuid4(task_id):
        raise ValueError("SQS agent task JSON must contain a clarification kind and id")
    expected_body = f'{{"kind":"clarification","id":"{task_id}"}}'
    if body != expected_body:
        raise ValueError("SQS clarification task body must use the exact PRX-009 bytes")
    return AgentTask(kind=kind, id=task_id)


def parse_sqs_agent_message(message: Any) -> tuple[AgentTask, str]:
    """Validate the common SQS envelope before selecting a proof or clarification task."""
    if not isinstance(message, dict):
        raise ValueError("SQS message must be an object")
    body = message.get("Body")
    message_id = message.get("MessageId")
    receipt_handle = message.get("ReceiptHandle")
    if not isinstance(body, str):
        raise ValueError("SQS message body must be text")
    if not isinstance(message_id, str) or not message_id.strip():
        raise ValueError("SQS message id must be nonblank")
    if not isinstance(receipt_handle, str) or not receipt_handle.strip():
        raise ValueError("SQS receipt handle must be nonblank")

    raw_attributes = message.get("MessageAttributes", {})
    if not isinstance(raw_attributes, dict):
        raise ValueError("SQS application attributes must be an object when present")
    raw_system_attributes = message.get("Attributes")
    if raw_system_attributes is not None and not isinstance(raw_system_attributes, dict):
        raise ValueError("SQS system attributes must be an object when present")

    task = parse_agent_task(body)
    if task.kind in {"clarification", "explanation", "proof_request"} and raw_attributes:
        raise ValueError("clarification SQS messages must have no application attributes")
    if task.kind == "proof" and not raw_attributes:
        raise ValueError("proof SQS messages require application attributes")
    return task, receipt_handle
