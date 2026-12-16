"""Intake accounting overlap: deferred usage/receipt writes and prefetched token counts.

Only the order in time may change. Real client, meter, processor and runtime; fake HTTP and API with
a fixed delay per call, never a paid call. Both switches are off by default.
"""

import copy
import json
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from pals_agent.api_client import PalsApiError
from pals_agent.chat_runtime import ChatRuntime
from pals_agent.factory import token_count_prefetch_enabled, token_deferred_accounting_enabled
from pals_agent.http_transport import HttpResponse
from pals_agent.openai import OpenAIResponsesClient
from pals_agent.proof_request_worker import ProofRequestProcessor
from pals_agent.token_meter import (
    TokenMeter,
    TokenMeterError,
    optional_token_calls,
    token_meter_scope,
)
from pals_agent.usage import usage_scope
from tests.unit.test_chat_speculative_intent import Proof, Provider, body
from tests.unit.test_recipe_semantic import NONREUSE, inputs
from tests.unit.test_token_meter import CLAIM, OP, REQUEST, Ledger
from tests.unit.test_token_meter import Provider as MeterProvider

EXPLAIN_ROUTE = {
    "route": "explanation", "rationale": "concept", "extracted_statement": None, "question": None,
}
DELAY = 0.3  # every mocked API call and every mocked token count


def meter_threads():
    return [t for t in threading.enumerate() if t.name.startswith("pals-meter")]


def no_meter_threads(timeout=3.0):
    end = time.monotonic() + timeout
    while meter_threads() and time.monotonic() < end:
        time.sleep(0.01)
    return not meter_threads()


class SlowApi:
    """Claim, batch, permit, receipt, atomic result, usage and settlement, each DELAY slow."""

    def __init__(self, request, batch, *, delay=DELAY, fail=None):
        self.request, self.batch, self.delay, self.fail = request, batch, delay, fail
        self.order = []
        self.lock = threading.Lock()
        self.permits, self.receipts, self.atomic, self.usage, self.settlements = [], [], [], [], []
        self.threads = set()
        self.settle_saw = None

    def _call(self, name, record=None):
        with self.lock:
            self.order.append(name)
            self.threads.add(threading.current_thread().name)
        time.sleep(self.delay)
        if self.fail == name:
            raise PalsApiError(f"{name} unavailable")
        if record is not None:
            with self.lock:
                record.append(name)

    def acquire_proof_request_claim(self, **kwargs):
        return {
            "status": "acquired", "claim_id": kwargs["claim_id"],
            "request": dict(self.request, status="assessing"),
            "lease_expires_at": (datetime.now(UTC) + timedelta(seconds=240)).isoformat(),
            "billing_operation_id": OP, "lean_flow": True,
        }

    def get_proof_request_recipe_batch(self, **kwargs):
        time.sleep(self.delay)
        return copy.deepcopy(self.batch)

    def permit_token_call(self, payload, *, timeout_seconds):
        self._call("permit")
        self.permits.append(payload)

    def record_token_receipt(self, payload, *, timeout_seconds):
        self._call("receipt")
        self.receipts.append(payload)

    def record_semantic_token_result(self, payload, *, timeout_seconds):
        self._call("atomic")
        self.atomic.append(payload)

    def record_proof_request_usage(self, **kwargs):
        self._call("usage")
        self.usage.append(kwargs["usage"])

    def settle_proof_request(self, *, request_id, payload):
        with self.lock:
            self.settle_saw = (len(self.receipts), len(self.atomic), len(self.usage))
            self.order.append("settle")
        self.settlements.append(payload)
        status = "verifying" if payload["outcome"] == "formal" else payload["outcome"]
        return {"id": request_id, "status": status}


class SlowProvider(Provider):
    def __init__(self, *args, delay=DELAY, count_fault=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.delay, self.count_fault = delay, count_fault
        self.counts = []

    def request(self, **kwargs):
        if kwargs["url"].endswith("/input_tokens"):
            with self.lock:
                self.counts.append(json.loads(kwargs["body"]))
                first = len(self.counts) == 1
            time.sleep(self.delay)
            if self.count_fault and first:
                return HttpResponse(500, b"{}")
            return super().request(**kwargs)
        if self.route == "explanation":
            payload = json.loads(kwargs["body"])
            prompt = payload["input"]
            if prompt.startswith("Classify the exact user's chat intent."):
                return body(EXPLAIN_ROUTE, payload, "resp_router_1")
            if prompt.startswith("Explain the exact concept"):
                return body({"text": "概念の説明です。", "figure_json": None}, payload,
                            "resp_explain_1")
            if prompt.startswith("Independently review an ordinary explanation"):
                return body({"approved": True, "rationale": "正確です。"}, payload, "resp_qa_1")
        return super().request(**kwargs)


def run(*, deferred=False, prefetch=False, fail=None, count_fault=False, route="lean"):
    request, batch, verdict = inputs()
    request = dict(request, generation_model="gpt-6.1-terra", status="assessing")
    verdict = dict(verdict, **NONREUSE, action="miss")
    provider = SlowProvider(verdict, route, count_fault=count_fault)
    client = OpenAIResponsesClient(api_key="test", transport=provider, sleep=lambda _: None)
    api = SlowApi(request, batch, fail=fail)
    processor = ProofRequestProcessor(
        api, ChatRuntime(client, Proof(client, None), count_prefetch=prefetch),
        token_accounting_enabled=True, deferred_accounting=deferred, count_prefetch=prefetch,
    )
    started = time.monotonic()
    processed = processor.process(request["id"], batch["claim_id"], lambda _: None)
    return processed, time.monotonic() - started, api, provider


def roles(api):
    return sorted(permit["model_role"] for permit in api.permits)


@pytest.mark.parametrize("route,outcome", [("lean", "formal"), ("explanation", "answered")])
def test_measure_overlap_with_mocked_delays(capsys, route, outcome):
    """Prints the wall time of one request with every mocked API call / count DELAY slow.

    ``lean``: two reviews, then the router. ``explanation``: the router, an explanation and its QA.
    """
    timings = {}
    for label, flags in {
        "serial": {}, "deferred": {"deferred": True}, "prefetch": {"prefetch": True},
        "both": {"deferred": True, "prefetch": True},
    }.items():
        processed, elapsed, api, _ = run(route=route, **flags)
        assert processed and api.settlements[0]["outcome"] == outcome, api.settlements[0]
        timings[label] = elapsed
    with capsys.disabled():
        print(f"\nintake overlap, route={route} (mock delay {DELAY}s per API call and count):")
        for label, elapsed in timings.items():
            print(f"  {label:9s} {elapsed:5.2f}s  saved {timings['serial'] - elapsed:4.2f}s")
    assert timings["deferred"] < timings["serial"] - 0.2
    assert timings["prefetch"] < timings["serial"] - 0.2
    # Not additive on the lean route: the review's atomic write and the router's count share one
    # 0.3s window.
    assert timings["both"] < timings["serial"] - 0.2


def test_switches_off_keep_the_serial_behaviour():
    processed, _, api, provider = run()
    assert processed and not any(name.startswith("pals-meter") for name in api.threads)
    assert len(provider.counts) == 3  # two reviews and the router, each counted once
    # The router: usage write, then receipt, in this thread, before settlement.
    assert api.order[-3:] == ["usage", "receipt", "settle"]


def test_deferred_writes_finish_before_settlement_in_the_serial_order():
    _, _, serial, _ = run()
    processed, _, api, _ = run(deferred=True)
    assert processed and any(name.startswith("pals-meter") for name in api.threads)
    # (1) nothing outstanding at settlement: both atomic results, the router's receipt and usage.
    assert api.settle_saw == (1, 2, 1) == (
        len(serial.receipts), len(serial.atomic), len(serial.usage)
    )
    # (3) one call's usage precedes its receipt; the router's permit follows both earlier calls'
    # writes, as before.
    assert api.order.index("usage") < api.order.index("receipt")
    router_permit = len(api.order) - 1 - api.order[::-1].index("permit")
    assert api.order[:router_permit].count("atomic") == 2
    assert api.order[-1] == "settle"
    # The result and the accounting are those of the serial run.
    assert (api.settlements[0]["outcome"], roles(api)) == (
        serial.settlements[0]["outcome"], roles(serial)
    )
    assert len(api.settlements[0]["usage"]) == len(serial.settlements[0]["usage"])
    assert no_meter_threads()


@pytest.mark.parametrize("failing", ["receipt", "atomic"])
def test_a_failed_deferred_write_fails_the_request_like_an_inline_one(failing):
    serial_ok, _, serial, _ = run(fail=failing)
    processed, _, api, provider = run(deferred=True, fail=failing)
    assert processed == serial_ok
    result = api.settlements[0]
    assert result["outcome"] == serial.settlements[0]["outcome"] == "failed"
    assert result["error_code"] == "proof_reuse_token_accounting_failed"
    assert result["answer"] is None
    # (2) not swallowed; the paid calls' usage is still reported, as in the inline path.
    assert len(result["usage"]) >= 1 and api.usage
    assert no_meter_threads()


def test_a_failed_usage_write_stays_non_fatal_as_before():
    serial_ok, _, serial, _ = run(fail="usage")
    processed, _, api, _ = run(deferred=True, fail="usage")
    assert processed and serial_ok
    assert api.settlements[0]["outcome"] == serial.settlements[0]["outcome"] == "formal"


def test_prefetched_count_replaces_the_routers_own_count_with_the_same_permit():
    _, _, serial, serial_provider = run()
    processed, _, api, provider = run(prefetch=True)
    assert processed and len(provider.counts) == len(serial_provider.counts) == 3
    assert api.permits[-1]["input_token_bound"] == serial.permits[-1]["input_token_bound"]
    assert api.permits[-1]["payload_sha256"] == serial.permits[-1]["payload_sha256"]
    assert api.settlements[0]["outcome"] == "formal"
    assert no_meter_threads()


def test_failed_prefetch_falls_back_to_the_ordinary_count():
    # The first count of the run is the prefetch (it starts first) and it fails.
    processed, _, api, provider = run(prefetch=True, count_fault=True)
    assert processed and api.settlements[0]["outcome"] == "formal"
    assert len(provider.counts) == 4  # the failed prefetch, then the router counts itself
    assert roles(api) == sorted(["recipe_semantic_assessment", "token_answer_qa", "chat_intent"])


def metered(deferred=False, prefetch=False, *, receipt_error=False, delay=0.2):
    events = []

    class SlowLedger(Ledger):
        def record_token_receipt(self, payload, *, timeout_seconds):
            time.sleep(delay)
            super().record_token_receipt(payload, timeout_seconds=timeout_seconds)

    api = SlowLedger(events, receipt_error=receipt_error)
    provider = MeterProvider(events)
    meter = TokenMeter(
        api, OP, REQUEST, CLAIM, time.monotonic() + 60, deferred=deferred, count_prefetch=prefetch
    )
    client = OpenAIResponsesClient(api_key="test", transport=provider, max_output_tokens=40)
    return events, api, provider, meter, client


def generate(client, prompt="数学の命題"):
    return client.generate(model="gpt-6-luna", prompt=prompt, timeout_seconds=20)


def test_next_permit_waits_for_the_previous_receipt_but_the_call_returns_first():
    events, api, _, meter, client = metered(deferred=True)
    with usage_scope(lambda record: None), token_meter_scope(meter):
        started = time.monotonic()
        assert generate(client) == "answer"
        assert time.monotonic() - started < 0.15  # did not wait for the receipt (0.2s)
        assert meter.completed_calls  # provisional: the QA binding reads it right away
        assert generate(client, "別の命題") == "answer"
        # The first receipt finished before the second permit.
        assert events.index("receipt") < len(events) - 1 - events[::-1].index("permit")
        meter.join()
    assert events.count("receipt") == 2 and len(api.receipts) == 2 and not meter.failed


def test_optional_permit_also_waits_for_the_previous_receipt():
    events, api, _, meter, client = metered(deferred=True)
    with usage_scope(lambda record: None), token_meter_scope(meter):
        assert generate(client) == "answer"
        with optional_token_calls():
            assert generate(client, "別の命題") == "answer"
        assert events.index("receipt") < len(events) - 1 - events[::-1].index("permit")
        meter.join()
    assert len(api.receipts) == 2 and not meter.failed


def test_scope_exit_after_an_exception_waits_for_writes_and_leaves_no_thread():
    events, api, _, meter, client = metered(deferred=True)

    class Boom(Exception):
        pass

    with pytest.raises(Boom), usage_scope(lambda record: None), token_meter_scope(meter):
        generate(client)
        raise Boom
    assert len(api.receipts) == 1  # the receipt was not abandoned
    assert no_meter_threads()


def test_deferred_receipt_failure_is_raised_by_join_and_stops_later_calls():
    events, api, provider, meter, client = metered(deferred=True, receipt_error=True)
    with usage_scope(lambda record: None), token_meter_scope(meter):
        assert generate(client) == "answer"  # the call itself succeeded; its write fails later
        with pytest.raises(TokenMeterError):
            meter.join()
        assert meter.failed
        with pytest.raises(TokenMeterError):
            generate(client, "次")
    assert len([c for c in provider.calls if not c["url"].endswith("/input_tokens")]) == 1
    assert no_meter_threads()


def test_prefetch_is_used_only_for_the_identical_input():
    events, api, provider, meter, client = metered(prefetch=True)
    with usage_scope(lambda record: None), token_meter_scope(meter):
        client.prefetch_count(model="gpt-6-luna", prompt="数学の命題", timeout_seconds=20)
        client.prefetch_count(model="gpt-6-luna", prompt="別の入力", timeout_seconds=20)
        assert generate(client) == "answer"
        assert generate(client, "第三の入力") == "answer"
    counts = [c for c in provider.calls if c["url"].endswith("/input_tokens")]
    # two prefetches (one unused), the third input counted by itself; the first call reused one.
    assert len(counts) == 3
    assert api.permits[0]["input_token_bound"] == 23
    assert no_meter_threads()


def test_prefetch_does_nothing_without_the_switch_or_a_meter():
    _, _, provider, meter, client = metered(prefetch=False)
    client.prefetch_count(model="gpt-6-luna", prompt="x")  # no meter in scope
    with token_meter_scope(meter):
        client.prefetch_count(model="gpt-6-luna", prompt="x")
    assert provider.calls == []


def test_flags_are_off_by_default_and_strict(monkeypatch):
    for name, check in (
        ("PALS_METER_DEFERRED_ACCOUNTING_ENABLED", token_deferred_accounting_enabled),
        ("PALS_METER_COUNT_PREFETCH_ENABLED", token_count_prefetch_enabled),
    ):
        monkeypatch.delenv(name, raising=False)
        assert check() is False
        monkeypatch.setenv(name, "true")
        assert check() is True
        monkeypatch.setenv(name, "1")
        with pytest.raises(ValueError):
            check()
        monkeypatch.delenv(name)
    assert TokenMeter(None, OP, REQUEST, CLAIM, 1.0).deferred is False
    assert ChatRuntime(None, None).count_prefetch is False
    assert ProofRequestProcessor(None, None).deferred_accounting is False
