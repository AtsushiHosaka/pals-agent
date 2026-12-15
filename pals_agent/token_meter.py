"""Fail-closed, claim-bound metering for the opt-in natural-answer operation.

This is deliberately separate from best-effort provider cost telemetry. A missing
permit or receipt poisons the operation; it can never be converted into success.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from _thread import LockType
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Protocol
from uuid import UUID

from pals_agent.api_client import PalsApiError
from pals_agent.http_transport import HttpResponse, HttpTransport
from pals_agent.model_roles import RECIPE_SEMANTIC_MODEL, RECIPE_SEMANTIC_REVIEW_MODEL
from pals_agent.proof_reuse_usage import current_role
from pals_agent.usage import PRICE_SNAPSHOTS, acknowledged_usage_scope, report_usage

_ATOMIC_SEMANTIC_CALLS = {
    ("recipe_semantic_assessment", RECIPE_SEMANTIC_MODEL),
    ("token_answer_qa", RECIPE_SEMANTIC_MODEL),
    ("token_answer_qa", RECIPE_SEMANTIC_REVIEW_MODEL),
}


class TokenMeterError(RuntimeError):
    """A closed operational failure, with no provider body or credentials."""


class TokenBudgetExceededError(TokenMeterError):
    """Only an explicit authenticated permit denial, not uncertain metering."""


class OptionalTokenCallFailed(TokenMeterError):
    """An optional (best-effort) call failed; the meter and its siblings are unaffected."""


class TokenMeterApi(Protocol):
    def permit_token_call(self, payload: dict[str, Any], *, timeout_seconds: float) -> None: ...

    def record_token_receipt(self, payload: dict[str, Any], *, timeout_seconds: float) -> None: ...


_active: ContextVar[TokenMeter | None] = ContextVar("pals_token_meter", default=None)


_optional: ContextVar[bool] = ContextVar("pals_token_optional_call", default=False)


_on_permit: ContextVar[Callable[[], None] | None] = ContextVar(
    "pals_token_permit_observer", default=None
)


@contextmanager
def permit_observer(callback: Callable[[], None]) -> Iterator[None]:
    """Call ``callback`` once each permit requested in this context has been granted."""
    token = _on_permit.set(callback)
    try:
        yield
    finally:
        _on_permit.reset(token)


def active_token_meter() -> TokenMeter | None:
    return _active.get()


@contextmanager
def optional_token_calls() -> Iterator[None]:
    """Mark calls in this context as optimizations whose failure must not poison the request.

    Usage is recorded exactly as for required calls (permit, receipt, usage report). A failure
    after the permit still leaves the same ``unknown`` receipt, which the API ledger treats as an
    unresolved call. The only difference: ``failed`` is not set, so concurrent required calls are
    not cancelled, and the error is ``OptionalTokenCallFailed`` for the caller to absorb.
    """
    token = _optional.set(True)
    try:
        yield
    finally:
        _optional.reset(token)


@contextmanager
def token_meter_scope(meter: TokenMeter) -> Iterator[None]:
    if _active.get() is not None:
        raise TokenMeterError("token_meter_nested")
    token = _active.set(meter)
    try:
        yield
    finally:
        _active.reset(token)


def _integer(value: object, *, maximum: int = 9_007_199_254_740_991) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise TokenMeterError("token_usage_invalid")
    return value


def _object(body: bytes) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise TokenMeterError("token_response_invalid")
            result[key] = value
        return result

    value = json.loads(body, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise TokenMeterError("token_response_invalid")
    return value


def _supported_input(value: Any, *, embedding: bool) -> bool:
    if isinstance(value, str):
        return True
    if embedding or not isinstance(value, list) or len(value) != 1:
        return False
    message = value[0]
    if (
        not isinstance(message, dict) or set(message) != {"role", "content"}
        or message["role"] != "user" or not isinstance(message["content"], list)
        or not 2 <= len(message["content"]) <= 331
    ):
        return False
    parts = message["content"]
    if (
        not isinstance(parts[0], dict) or set(parts[0]) != {"type", "text"}
        or parts[0]["type"] != "input_text" or not isinstance(parts[0]["text"], str)
    ):
        return False
    from pals_agent.chat_images import validate_image_data_url

    total_bytes = 0
    for item in parts[1:]:
        if (
            not isinstance(item, dict) or set(item) != {"type", "image_url", "detail"}
            or item["type"] != "input_image" or item["detail"] != "high"
        ):
            return False
        try:
            total_bytes += len(validate_image_data_url(item["image_url"]))
            if total_bytes > 20_000_000:
                return False
        except (ValueError, TypeError):
            return False
    return True


@dataclass
class TokenMeter:
    api: TokenMeterApi
    operation_id: str
    request_id: str
    claim_id: str
    deadline: float
    failed: bool = False
    completed_calls: dict[str, str] = field(default_factory=dict)
    last_call_id: str | None = None
    _state_lock: LockType = field(default_factory=Lock, init=False, repr=False, compare=False)

    def snapshot_completed_calls(self) -> dict[str, str]:
        with self._state_lock:
            return dict(self.completed_calls)

    def __post_init__(self) -> None:
        for value in (self.operation_id, self.request_id, self.claim_id):
            if str(UUID(value)) != value:
                raise TokenMeterError("token_binding_invalid")

    def _remaining(self, deadline: float) -> float:
        remaining = min(deadline, self.deadline) - time.monotonic()
        with self._state_lock:
            if remaining <= 0 or self.failed:
                raise TokenMeterError("token_meter_deadline")
        return remaining

    def request(
        self,
        *,
        transport: HttpTransport,
        endpoint: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        data: bytes,
        timeout_seconds: float,
        call_id: str,
        embedding: bool = False,
    ) -> HttpResponse:
        """Count -> permit -> one provider request -> durable usage acknowledgement.

        Count uses the full Responses input including schema/formatting. Embedding
        reserves its documented maximum single-input size, not a character guess.
        Neither counting nor receipt latency grants additional generation time.
        """
        deadline = min(self.deadline, time.monotonic() + timeout_seconds)
        binding = dict(
            operation_id=self.operation_id,
            request_id=self.request_id,
            claim_id=self.claim_id,
            call_id=call_id,
        )
        permitted = False
        receipt_attempted = False
        provider_body: dict[str, Any] | None = None
        telemetry_usage: Any = None
        usage_reported = False

        def report_provider_usage(*, acknowledged: bool = False) -> None:
            nonlocal usage_reported
            if provider_body is None or usage_reported:
                return
            usage_reported = True
            if acknowledged:
                with acknowledged_usage_scope(call_id):
                    report_usage(
                        call_id, str(provider_body.get("model", "")), telemetry_usage,
                        provider_request_id=provider_body.get("id"),
                    )
            else:
                report_usage(
                    call_id, str(provider_body.get("model", "")), telemetry_usage,
                    provider_request_id=provider_body.get("id"),
                )

        try:
            self._remaining(deadline)
            model = payload.get("model")
            snapshot = PRICE_SNAPSHOTS.get(model) if isinstance(model, str) else None
            if (
                snapshot is None
                or not isinstance(model, str)
                or not _supported_input(payload.get("input"), embedding=embedding)
            ):
                # Only explicit text or bounded inline derivatives may be counted.
                raise TokenMeterError("token_input_unsupported")
            if data != json.dumps(payload).encode("utf-8"):
                raise TokenMeterError("token_payload_changed")
            if embedding:
                if (
                    model != "text-embedding-3-small"
                    or set(payload) != {"model", "input", "dimensions"}
                    or not payload["input"]
                ):
                    raise TokenMeterError("token_input_unsupported")
                input_bound, output_bound = 8192, 0
            else:
                if not {"model", "input", "max_output_tokens"} <= set(payload) or set(payload) - {
                    "model",
                    "input",
                    "max_output_tokens",
                    "text",
                    "service_tier",
                    "reasoning",
                    "store",
                }:
                    raise TokenMeterError("token_input_unsupported")
                if "store" in payload and payload["store"] is not False:
                    raise TokenMeterError("token_input_unsupported")
                output_bound = _integer(payload["max_output_tokens"])
                if output_bound == 0:
                    raise TokenMeterError("token_input_unsupported")
                # Forward every supported input/configuration field; only output
                # limits and service tier are absent from the official count schema.
                count_payload = {
                    key: payload[key]
                    for key in ("model", "input", "text", "reasoning")
                    if key in payload
                }
                count_response = transport.request(
                    method="POST",
                    url=endpoint + "/input_tokens",
                    headers=headers,
                    body=json.dumps(count_payload).encode("utf-8"),
                    timeout_seconds=self._remaining(deadline),
                )
                counted = _object(count_response.body)
                if (
                    count_response.status_code != 200
                    or set(counted) != {"object", "input_tokens"}
                    or counted["object"] != "response.input_tokens"
                ):
                    raise TokenMeterError("token_count_unavailable")
                input_bound = _integer(counted["input_tokens"])
            try:
                self.api.permit_token_call(
                    dict(
                        binding,
                        model=model,
                        model_role=current_role(),
                        price_snapshot_id=snapshot,
                        input_token_bound=input_bound,
                        output_token_bound=output_bound,
                        payload_sha256=hashlib.sha256(data).hexdigest(),
                    ),
                    timeout_seconds=self._remaining(deadline),
                )
            except PalsApiError as error:
                if error.status_code == 402 and error.error_code == "token_budget_exceeded":
                    raise TokenBudgetExceededError("token_budget_exceeded") from None
                raise
            permitted = True
            observer = _on_permit.get()
            if observer is not None:
                observer()
            response = transport.request(
                method="POST",
                url=endpoint,
                headers=headers,
                body=data,
                timeout_seconds=self._remaining(deadline),
            )
            body = _object(response.body)
            if not 200 <= response.status_code < 300:
                raise TokenMeterError("token_provider_unavailable")
            provider_body = body
            usage = body.get("usage")
            telemetry_usage = (
                {"input_tokens": usage.get("prompt_tokens"), "output_tokens": 0}
                if embedding and isinstance(usage, dict)
                else usage
            )
            atomic_method = getattr(self.api, "record_semantic_token_result", None)
            atomic = (
                not embedding
                and (current_role(), model) in _ATOMIC_SEMANTIC_CALLS
                and callable(atomic_method)
            )
            if not atomic:
                report_provider_usage()
            if body.get("model") != model:
                raise TokenMeterError("token_provider_unavailable")
            if not isinstance(usage, dict):
                raise TokenMeterError("token_usage_missing")
            actual_input = _integer(usage.get("prompt_tokens" if embedding else "input_tokens"))
            actual_output = 0 if embedding else _integer(usage.get("output_tokens"))
            cached = _integer(usage.get("input_tokens_details", {}).get("cached_tokens", 0))
            reasoning = _integer(usage.get("output_tokens_details", {}).get("reasoning_tokens", 0))
            if (
                actual_input > input_bound
                or actual_output > output_bound
                or cached > actual_input
                or reasoning > actual_output
            ):
                raise TokenMeterError("token_usage_exceeds_permit")
            if atomic and (
                not isinstance(body.get("id"), str)
                or re.fullmatch(r"resp_[A-Za-z0-9_-]{1,251}", body["id"]) is None
            ):
                raise TokenMeterError("token_provider_unavailable")
            receipt_timeout = self._remaining(deadline)
            receipt_attempted = True
            actual_receipt = dict(
                binding,
                status="success",
                input_tokens=actual_input,
                output_tokens=actual_output,
                cached_input_tokens=cached,
                reasoning_output_tokens=reasoning,
            )
            if atomic:
                if not callable(atomic_method):
                    raise TokenMeterError("token_accounting_unavailable")
                atomic_method(
                    {
                        "usage": {
                            "call_id": call_id,
                            "model_role": current_role(),
                            "provider": "openai",
                            "model": model,
                            "price_snapshot_id": snapshot,
                            "provider_request_id": body["id"],
                            "input_tokens": actual_input,
                            "output_tokens": actual_output,
                            "cached_input_tokens": cached,
                            "reasoning_tokens": reasoning,
                        },
                        "receipt": actual_receipt,
                    },
                    timeout_seconds=receipt_timeout,
                )
                report_provider_usage(acknowledged=True)
            else:
                self.api.record_token_receipt(actual_receipt, timeout_seconds=receipt_timeout)
            with self._state_lock:
                self.completed_calls[call_id] = current_role()
                self.last_call_id = call_id
            return response
        except Exception as error:
            # Preserve incurred cost through the ordinary usage path on every
            # failure, including an atomic transaction whose acknowledgement was
            # lost. Exact usage replay is idempotent; the provider is never retried.
            report_provider_usage()
            # A lost success acknowledgement is NOT rewritten as unknown. The API
            # may have committed it; final failure releases the operation regardless.
            if permitted and not receipt_attempted:
                # An unresolved permit is itself a server-side success barrier.
                with suppress(Exception):
                    self.api.record_token_receipt(
                        dict(
                            binding,
                            status="unknown",
                            input_tokens=0,
                            output_tokens=0,
                            cached_input_tokens=0,
                            reasoning_output_tokens=0,
                        ),
                        timeout_seconds=max(0.001, min(5.0, self.deadline - time.monotonic())),
                    )
            if _optional.get():
                raise OptionalTokenCallFailed("proof_reuse_optional_call_failed") from None
            with self._state_lock:
                self.failed = True
            if isinstance(error, TokenBudgetExceededError):
                raise TokenBudgetExceededError("token_budget_exceeded") from None
            raise TokenMeterError("proof_reuse_token_accounting_failed") from None
