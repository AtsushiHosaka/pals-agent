"""The router started beside the Recipe review. Real client and meter, fake HTTP, no paid calls."""

import copy
import json
import time
from dataclasses import replace
from threading import Event, Lock

import pytest

from pals_agent import chat_speculative_intent
from pals_agent.chat_runtime import ChatRuntime
from pals_agent.factory import chat_parallel_intent_enabled
from pals_agent.http_transport import HttpResponse
from pals_agent.openai import OpenAIResponsesClient
from pals_agent.proof_reuse import ProofReuseRuntime
from pals_agent.token_meter import TokenMeter, TokenMeterError, token_meter_scope
from pals_agent.usage import usage_scope
from tests.unit.test_proof_reuse import CatalogBoundary
from tests.unit.test_recipe_semantic import NONREUSE, inputs
from tests.unit.test_token_meter import OP, Ledger

QUESTION = {"text": "どの命題ですか？", "options": []}
ROUTES = {
    "lean": {"route": "lean", "rationale": "proof", "extracted_statement": "示せ。",
             "question": None},
    "needs_input": {"route": "needs_input", "rationale": "unclear", "extracted_statement": None,
                    "question": QUESTION},
}


def body(value, payload, identifier, status="completed"):
    return HttpResponse(200, json.dumps({
        "object": "response",
        "status": status,
        "model": payload["model"],
        "id": identifier,
        "error": None,
        "incomplete_details": (
            None if status == "completed" else {"reason": "max_output_tokens"}
        ),
        "usage": {
            "input_tokens": 100, "output_tokens": 60,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
        "output": [{"type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": json.dumps(value)}]}],
    }).encode())


class Provider:
    """Judges and router. With ``overlap`` the judges answer only once the router was sent."""

    def __init__(self, verdict, route="lean", *, overlap=False, router_fault=None):
        self.verdict = verdict
        self.route = route
        self.overlap = overlap
        self.router_fault = router_fault
        self.router_sent = Event()
        self.lock = Lock()
        self.judges = []
        self.routers = []

    def request(self, **kwargs):
        payload = json.loads(kwargs["body"])
        if kwargs["url"].endswith("/input_tokens"):
            return HttpResponse(200, b'{"object":"response.input_tokens","input_tokens":1000}')
        if payload["input"].startswith("Classify the exact user's chat intent."):
            with self.lock:
                self.routers.append(payload)
                number = len(self.routers)
            self.router_sent.set()
            if self.router_fault == "http":
                return HttpResponse(503, b"{}")
            cut = self.router_fault == "cut" and payload["max_output_tokens"] < 6000
            return body(ROUTES[self.route], payload, f"resp_router_{number}",
                        "incomplete" if cut else "completed")
        if self.overlap:
            assert self.router_sent.wait(4), "the router did not start during the review"
        review = "ROLE: Act as an adversarial" in payload["input"]
        with self.lock:
            self.judges.append(payload)
        return body(copy.deepcopy(self.verdict), payload,
                    "resp_review_b" if review else "resp_assessment_a")


class Proof(ProofReuseRuntime):
    """The proof stage after routing is not under test."""

    def answer(self, request, *args, **kwargs):
        from pals_agent.proof_reuse import ProofReuseResult

        return ProofReuseResult("formal", None, None, None, {}, {"kind": "dsp", "statement": "s"})


def run(*, parallel, miss=True, route="lean", router_fault=None, overlap=False, deny=(),
        metered=True):
    request, batch, verdict = inputs()
    request = dict(request, generation_model="gpt-6.1-terra")
    if miss:
        verdict = dict(verdict, **NONREUSE, action="miss")
    provider = Provider(verdict, route, overlap=overlap, router_fault=router_fault)
    client = OpenAIResponsesClient(
        api_key="test", transport=provider, sleep=lambda _: None,
    )

    class Denying(Ledger):
        def permit_token_call(self, payload, *, timeout_seconds):
            if payload["model_role"] in deny and payload["output_token_bound"] < 6000:
                from pals_agent.api_client import PalsApiError

                raise PalsApiError(
                    "denied", status_code=402, error_code="token_budget_exceeded"
                )
            super().permit_token_call(payload, timeout_seconds=timeout_seconds)

    ledger = Denying([])
    meter = TokenMeter(ledger, OP, request["id"], batch["claim_id"], time.monotonic() + 30)
    runtime = ChatRuntime(client, Proof(client, CatalogBoundary()), parallel_intent=parallel)

    def answer():
        return runtime.answer(
            request, lambda sources: [], recipe_batch=lambda: batch, claim_id=batch["claim_id"],
        )

    with usage_scope(lambda record: None):
        if metered:
            with token_meter_scope(meter):
                result = answer()
        else:
            result = answer()
    return result, provider, ledger, meter


def routed(result):
    value = dict(result.private_evidence["chat_route"])
    value.pop("session_id")
    return value


@pytest.mark.parametrize("metered", [True, False])
@pytest.mark.parametrize("route", ["lean", "needs_input"])
def test_miss_keeps_the_serial_result_and_overlaps_the_review(route, metered):
    serial, before, _, _ = run(parallel=False, route=route, metered=metered)
    early, after, ledger, meter = run(parallel=True, route=route, overlap=True, metered=metered)
    assert (early.outcome, early.formal_plan) == (serial.outcome, serial.formal_plan)
    assert early.question == serial.question
    assert routed(early) == routed(serial)
    assert not meter.failed and len(after.routers) == 1
    # The same prompt, schema, model and effort; only the reserved output limit is lower.
    assert after.routers[0]["max_output_tokens"] == 2000
    assert dict(after.routers[0], max_output_tokens=6000) == before.routers[0]
    if metered:
        assert len(ledger.permits) == len(ledger.receipts) == 3
        assert all(receipt["status"] == "success" for receipt in ledger.receipts)


def test_approved_catalog_answer_does_not_use_the_router():
    serial, before, _, _ = run(parallel=False, miss=False)
    early, after, ledger, meter = run(parallel=True, miss=False, overlap=True)
    assert serial.outcome == early.outcome == "answered"
    assert early.answer == serial.answer
    assert "chat_route" not in early.private_evidence
    assert len(before.routers) == 0 and len(after.routers) == 1
    # The extra call is settled like the two reviews, so settlement sees no unknown call.
    assert [receipt["status"] for receipt in ledger.receipts] == ["success"] * 3
    assert not meter.failed


def test_refused_early_permit_is_asked_again_after_the_review():
    result, provider, ledger, meter = run(parallel=True, deny={"chat_intent"})
    assert result.outcome == "formal" and not meter.failed
    assert [call["max_output_tokens"] for call in provider.routers] == [6000]
    assert len(ledger.permits) == len(ledger.receipts) == 3


@pytest.mark.parametrize("metered", [True, False])
def test_cut_off_early_reply_is_asked_again_with_the_serial_limit(metered):
    result, provider, ledger, meter = run(parallel=True, router_fault="cut", metered=metered)
    assert result.outcome == "formal" and not meter.failed
    assert [call["max_output_tokens"] for call in provider.routers] == [2000, 6000]
    assert all(receipt["status"] == "success" for receipt in ledger.receipts)


def test_spent_router_call_that_failed_is_not_repeated():
    with pytest.raises(TokenMeterError):
        run(parallel=True, router_fault="http")
    result, provider, _, _ = run(parallel=True, router_fault="http", metered=False)
    serial, before, _, _ = run(parallel=False, router_fault="http", metered=False)
    assert result.error_code == serial.error_code == "chat_provider_unavailable"
    assert len(provider.routers) == len(before.routers)  # no second early-path attempt


def test_failed_review_fails_the_request_without_routing():
    request, batch, _ = inputs()
    provider = Provider({}, overlap=False)
    client = OpenAIResponsesClient(api_key="test", transport=provider)
    runtime = ChatRuntime(client, Proof(client, CatalogBoundary()), parallel_intent=True)
    result = runtime.answer(
        request, lambda sources: [], recipe_batch=lambda: {}, claim_id=batch["claim_id"],
    )
    assert result.error_code == "proof_reuse_recipe_invalid"
    assert provider.routers == []


def test_only_short_fresh_plain_japanese_requests_are_routed_early():
    request, _, _ = inputs()
    assert chat_speculative_intent.eligible(request)
    for change in (
        {"output_language": "en"}, {"revision": 2}, {"chat_history": [{}]},
        {"attachment_ids": ["a"]}, {"project_id": "p"}, {"statement": "あ" * 700},
    ):
        assert not chat_speculative_intent.eligible(dict(request, **change)), change


def test_flag_is_off_by_default_and_strict(monkeypatch):
    monkeypatch.delenv("PALS_CHAT_PARALLEL_INTENT_ENABLED", raising=False)
    assert chat_parallel_intent_enabled() is False
    assert replace(ChatRuntime(None, None)).parallel_intent is False
    monkeypatch.setenv("PALS_CHAT_PARALLEL_INTENT_ENABLED", "true")
    assert chat_parallel_intent_enabled() is True
    monkeypatch.setenv("PALS_CHAT_PARALLEL_INTENT_ENABLED", "1")
    with pytest.raises(ValueError):
        chat_parallel_intent_enabled()
