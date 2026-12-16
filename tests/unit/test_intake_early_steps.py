"""Preflight ahead of the review, and going on after one judge's non-reuse. No paid calls.

Each fake provider call takes a fixed time, so the elapsed times show which calls overlap.
"""

import copy
import json
import time
from threading import Lock

import pytest

from pals_agent.api_client import PalsApiError
from pals_agent.chat_runtime import ChatRuntime
from pals_agent.factory import chat_early_preflight_enabled, recipe_early_non_reuse_enabled
from pals_agent.http_transport import HttpResponse
from pals_agent.openai import OpenAIResponsesClient
from pals_agent.proof_reuse import ProofReuseRuntime
from pals_agent.token_meter import TokenMeter, TokenMeterError, token_meter_scope
from pals_agent.usage import usage_scope
from tests.unit.test_chat_speculative_intent import ROUTES, body
from tests.unit.test_proof_reuse import CatalogBoundary
from tests.unit.test_recipe_semantic import NONREUSE, inputs
from tests.unit.test_token_meter import OP, Ledger

PREFLIGHT = {
    "action": "unsupported", "statement": "", "question": None, "profile_id": None,
    "requires_catalog_source": False, "reason": "対象外",
    "premise_check": {
        "truth_depends_on": [], "counterexample": "", "conventions": [], "assumed_defaults": [],
    },
}


class Provider:
    """``delays`` in seconds. ``preflight_fault``: None, "denied", "cut" or "http"."""

    def __init__(self, verdict, *, delays, preflight, preflight_fault=None, slow_fault=False):
        self.verdict, self.delays, self.preflight = verdict, delays, preflight
        self.preflight_fault, self.slow_fault = preflight_fault, slow_fault
        self.lock = Lock()
        self.preflights = []

    def request(self, **kwargs):
        payload = json.loads(kwargs["body"])
        if kwargs["url"].endswith("/input_tokens"):
            return HttpResponse(200, b'{"object":"response.input_tokens","input_tokens":1000}')
        text = payload["input"]
        if text.startswith("Classify the exact user's chat intent."):
            time.sleep(self.delays["route"])
            return body(ROUTES["lean"], payload, "resp_router")
        if "Set requires_catalog_source true only if" in text:
            with self.lock:
                self.preflights.append(payload)
                number = len(self.preflights)
            time.sleep(self.delays["preflight"])
            if self.preflight_fault == "http":
                return HttpResponse(503, b"{}")
            cut = self.preflight_fault == "cut" and payload["max_output_tokens"] < 6000
            return body(self.preflight, payload, f"resp_preflight_{number}",
                        "incomplete" if cut else "completed")
        if "ROLE: Act as an adversarial" in text:
            time.sleep(self.delays["review"])
            if self.slow_fault:
                return HttpResponse(503, b"{}")
            return body(copy.deepcopy(self.verdict), payload, "resp_review_b")
        time.sleep(self.delays["assessment"])
        return body(copy.deepcopy(self.verdict), payload, "resp_assessment_a")


FAST = {"assessment": 0.08, "review": 0.15, "route": 0.02, "preflight": 0.02}


def run(*, early=False, non_reuse=False, miss=True, delays=FAST, preflight=PREFLIGHT,
        fault=None, slow_fault=False, metered=True, parallel=True):
    request, batch, verdict = inputs()
    request = dict(request, generation_model="gpt-6.1-terra")
    if miss:
        verdict = dict(verdict, **NONREUSE, action="miss")
    provider = Provider(verdict, delays=delays, preflight=preflight, preflight_fault=fault,
                        slow_fault=slow_fault)
    client = OpenAIResponsesClient(
        api_key="test", transport=provider, sleep=lambda _: None, max_output_tokens=6000,
    )

    class Denying(Ledger):
        def permit_token_call(self, payload, *, timeout_seconds):
            if (
                fault == "denied" and payload["model_role"] == "proof_reuse_judge"
                and payload["output_token_bound"] < 6000
            ):
                raise PalsApiError("denied", status_code=402, error_code="token_budget_exceeded")
            super().permit_token_call(payload, timeout_seconds=timeout_seconds)

    ledger = Denying([])
    meter = TokenMeter(ledger, OP, request["id"], batch["claim_id"], time.monotonic() + 30)
    runtime = ChatRuntime(
        client, ProofReuseRuntime(client, CatalogBoundary()), parallel_intent=parallel,
        early_preflight=early, early_non_reuse=non_reuse,
    )

    def answer():
        return runtime.answer(
            request, lambda sources: [], recipe_batch=lambda: batch, claim_id=batch["claim_id"],
        )

    started = time.monotonic()
    with usage_scope(lambda record: None):
        if metered:
            with token_meter_scope(meter):
                result = answer()
        else:
            result = answer()
    return result, provider, ledger, meter, time.monotonic() - started


def comparable(result):
    """Everything but the per-run ids."""
    ids = {"session_id", "call_id", "provider_request_id"}

    def strip(value):
        if isinstance(value, dict):
            return {key: strip(item) for key, item in value.items() if key not in ids}
        return [strip(item) for item in value] if isinstance(value, list) else value

    return (result.outcome, result.error_code, result.question, result.answer,
            strip(result.private_evidence))


FLAGS = [{"early": True}, {"non_reuse": True}, {"early": True, "non_reuse": True}]


@pytest.mark.parametrize("metered", [True, False])
@pytest.mark.parametrize("flags", FLAGS)
def test_same_result_and_calls_as_serial(flags, metered):
    serial, before, _, _, _ = run(metered=metered)
    early, after, ledger, meter, _ = run(metered=metered, **flags)
    assert serial.private_evidence["preflight"] == PREFLIGHT
    assert "recipe_semantic_attempt" in serial.private_evidence
    assert comparable(early) == comparable(serial)
    assert len(after.preflights) == len(before.preflights) == 1
    lower = after.preflights[0]["max_output_tokens"]
    assert lower == (2000 if flags.get("early") else 6000)
    assert dict(after.preflights[0], max_output_tokens=6000) == before.preflights[0]
    if metered:
        assert len(ledger.permits) == len(ledger.receipts) == 4
        assert all(receipt["status"] == "success" for receipt in ledger.receipts)
        assert not meter.failed and len(meter.completed_calls) == 4


def test_overlap_shortens_the_wait():
    # 1/20 of: assessment 7 s, review 9.6 s, router 5 s, preflight 5 s.
    delays = {"assessment": 0.35, "review": 0.48, "route": 0.25, "preflight": 0.25}
    seconds = {
        name: run(delays=delays, **flags)[4]
        for name, flags in (
            ("base", {}), ("preflight", {"early": True}), ("non_reuse", {"non_reuse": True}),
            ("both", {"early": True, "non_reuse": True}),
        )
    }
    print({name: round(value, 3) for name, value in seconds.items()})
    assert seconds["base"] >= 0.72
    assert seconds["preflight"] < seconds["base"] - 0.15
    assert seconds["non_reuse"] < seconds["base"] - 0.08
    assert seconds["both"] < seconds["base"] - 0.15


@pytest.mark.parametrize("fault", ["denied", "cut"])
def test_refused_or_cut_off_early_preflight_is_made_again(fault):
    result, provider, ledger, meter, _ = run(early=True, fault=fault)
    assert result.private_evidence["preflight"] == PREFLIGHT and not meter.failed
    assert provider.preflights[-1]["max_output_tokens"] == 6000
    assert all(receipt["status"] == "success" for receipt in ledger.receipts)


def test_spent_early_preflight_that_failed_fails_as_the_serial_call():
    with pytest.raises(TokenMeterError):
        run(early=True, fault="http")
    early = run(early=True, fault="http", metered=False)
    serial = run(fault="http", metered=False)
    assert early[0].error_code == serial[0].error_code is not None
    assert len(early[1].preflights) == len(serial[1].preflights)


def test_failed_early_preflight_leaves_the_reused_answer():
    """Unmetered only. A metered failure after its permit leaves an unknown receipt, which the
    API ledger does not settle; see the pull request."""
    delays = dict(FAST, assessment=0.1, review=0.1)
    serial = run(miss=False, delays=delays, metered=False)[0]
    result, provider, _, _, _ = run(
        early=True, miss=False, delays=delays, fault="http", metered=False,
    )
    assert result.outcome == "answered" and comparable(result) == comparable(serial)
    assert {call["max_output_tokens"] for call in provider.preflights} == {2000}


@pytest.mark.parametrize("metered", [True, False])
def test_second_judge_failure_still_fails_the_request(metered):
    if metered:
        for flags in ({}, {"non_reuse": True}, {"non_reuse": True, "early": True}):
            with pytest.raises(TokenMeterError, match="accounting_failed"):
                run(slow_fault=True, delays=dict(FAST, review=0.2), **flags)
        return
    delays = dict(FAST, review=0.2)
    serial = run(slow_fault=True, delays=delays, metered=False)[0]
    early = run(slow_fault=True, delays=delays, metered=False, non_reuse=True, early=True)[0]
    assert comparable(early) == comparable(serial)
    assert early.error_code == "chat_provider_unavailable"


def test_budget_refusal_beside_a_running_judge_is_asked_again():
    request, batch, _ = inputs()

    class Full(Ledger):
        def permit_token_call(self, payload, *, timeout_seconds):
            # No room for the preflight while a judge still reserves its output limit.
            if payload["model_role"] == "proof_reuse_judge" and len(self.receipts) < 3:
                raise PalsApiError("denied", status_code=402, error_code="token_budget_exceeded")
            super().permit_token_call(payload, timeout_seconds=timeout_seconds)

    provider = Provider(
        dict(inputs()[2], **NONREUSE, action="miss"), delays=dict(FAST, review=0.3),
        preflight=PREFLIGHT,
    )
    client = OpenAIResponsesClient(api_key="test", transport=provider, sleep=lambda _: None)
    meter = TokenMeter(Full([]), OP, request["id"], batch["claim_id"], time.monotonic() + 30)
    runtime = ChatRuntime(
        client, ProofReuseRuntime(client, CatalogBoundary()), parallel_intent=True,
        early_non_reuse=True,
    )
    with usage_scope(lambda record: None), token_meter_scope(meter):
        result = runtime.answer(
            request, lambda sources: [], recipe_batch=lambda: batch, claim_id=batch["claim_id"],
        )
    assert result.private_evidence["preflight"] == PREFLIGHT and not meter.failed


@pytest.mark.parametrize(("name", "flag"), [
    ("PALS_CHAT_EARLY_PREFLIGHT_ENABLED", chat_early_preflight_enabled),
    ("PALS_RECIPE_EARLY_NON_REUSE_ENABLED", recipe_early_non_reuse_enabled),
])
def test_flags_are_off_by_default_and_strict(monkeypatch, name, flag):
    monkeypatch.delenv(name, raising=False)
    assert flag() is False
    monkeypatch.setenv(name, "true")
    assert flag() is True
    monkeypatch.setenv(name, "1")
    with pytest.raises(ValueError):
        flag()
