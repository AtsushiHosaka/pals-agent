"""The Lean of a direct proof shown while it is written (pals#329). The provider is a mock."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, ClassVar, cast

import pytest

from pals_agent import lean_stream
from pals_agent import openai as openai_module
from pals_agent._worker.reconciliation import _ReconciliationMixin
from pals_agent.generator import HybridLeanGenerator
from pals_agent.http_transport import (
    HardDeadlineHttpTransport,
    HttpResponse,
    HttpResponseTooLarge,
    HttpTransportError,
)
from pals_agent.lightweight_http_transport import LightweightHttpTransport
from pals_agent.models import ProofRequest
from pals_agent.openai import OpenAIError, OpenAIResponsesClient
from pals_agent.runtime_latency import TimedTransport
from pals_agent.usage import usage_scope

_MODEL = "gpt-6-luna"
_ANSWER = "```lean\nimport Mathlib\n\ntheorem t : 1 = 1 := by\n  rfl\n```\n"


def _final(status: str = "completed", **extra: Any) -> dict[str, Any]:
    return {
        "id": "resp_stream_1", "object": "response", "model": _MODEL, "status": status,
        "output": [{"type": "message", "content": [{"type": "output_text", "text": _ANSWER}]}],
        "usage": {"input_tokens": 11, "output_tokens": 7},
        **extra,
    }


def _events(terminal: str | None, response: dict[str, Any]) -> list[dict[str, Any]]:
    deltas = [
        {"type": "response.output_text.delta", "delta": _ANSWER[start : start + 7]}
        for start in range(0, len(_ANSWER), 7)
    ]
    end = [] if terminal is None else [{"type": terminal, "response": response}]
    return [{"type": "response.created"}, *deltas, *end]


class Provider(BaseHTTPRequestHandler):
    events: ClassVar[list[dict[str, Any]]] = []
    final: ClassVar[dict[str, Any]] = {}
    refuse_stream: ClassVar[bool] = False
    requests: ClassVar[list[dict[str, Any]]] = []

    def do_POST(self) -> None:  # noqa: N802
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append(payload)
        status, kind = 200, "application/json"
        if payload.get("stream") and type(self).refuse_stream:
            status, body = 400, b'{"error":{"code":"unsupported_value"}}'
        elif payload.get("stream"):
            kind = "text/event-stream; charset=utf-8"
            body = "".join(
                f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in self.events
            ).encode()
        else:
            body = json.dumps(type(self).final).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def provider() -> Iterator[str]:
    Provider.final = _final()
    Provider.events = _events("response.completed", Provider.final)
    Provider.refuse_stream = False
    Provider.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()
    server.server_close()


_TRANSPORTS = [HardDeadlineHttpTransport, LightweightHttpTransport]


def _post(transport: Any, url: str) -> HttpResponse:
    return transport.request(
        method="POST", url=url, headers={}, body=b'{"stream": true}', timeout_seconds=30
    )


@pytest.mark.parametrize("kind", _TRANSPORTS)
def test_transport_reports_deltas_and_returns_the_final_response(provider: str, kind: Any) -> None:
    deltas: list[str] = []
    response = _post(kind().streaming(deltas.append), provider)
    assert "".join(deltas) == _ANSWER
    assert response.status_code == 200
    assert json.loads(response.body) == Provider.final


@pytest.mark.parametrize("kind", _TRANSPORTS)
@pytest.mark.parametrize("tail", [[], [{"type": "error", "code": "server_error"}]])
def test_transport_broken_stream_is_a_transport_failure(
    provider: str, kind: Any, tail: list[dict[str, Any]]
) -> None:
    Provider.events = [*_events(None, {}), *tail]
    with pytest.raises(HttpTransportError):
        _post(kind().streaming(lambda _text: None), provider)


@pytest.mark.parametrize("kind", _TRANSPORTS)
def test_transport_limits_the_final_response_not_the_event_bytes(
    provider: str, kind: Any
) -> None:
    size = len(json.dumps(Provider.final).encode())
    Provider.events = _events("response.completed", Provider.final)
    assert _post(kind(max_response_bytes=size).streaming(lambda _t: None), provider)
    with pytest.raises(HttpResponseTooLarge):
        _post(kind(max_response_bytes=size - 1).streaming(lambda _t: None), provider)


def _client(url: str, transport: Any = None) -> OpenAIResponsesClient:
    return OpenAIResponsesClient(
        api_key="test-key", base_url=url, max_attempts=1,
        transport=transport or HardDeadlineHttpTransport(),
    )


def _generate(client: OpenAIResponsesClient, *, shown: bool) -> tuple[str, list[dict[str, Any]]]:
    records: list[dict[str, Any]] = []
    with usage_scope(records.append):
        if shown:
            with lean_stream.publish_scope(lambda _code: None), lean_stream.lean_call(str):
                text = client.generate(model=_MODEL, prompt="p")
        else:
            text = client.generate(model=_MODEL, prompt="p")
    for record in records:
        record.pop("call_id")
    return text, records


def test_streamed_call_has_the_same_result_and_usage(provider: str) -> None:
    client = _client(provider, TimedTransport(HardDeadlineHttpTransport(), "provider", provider))
    plain = _generate(client, shown=False)
    streamed = _generate(client, shown=True)
    assert streamed == plain
    assert plain[0] == _ANSWER and plain[1]
    assert [r.get("stream") for r in Provider.requests] == [None, True]


def test_streamed_incomplete_response_fails_as_an_unstreamed_one(provider: str) -> None:
    Provider.final = _final("incomplete", incomplete_details={"reason": "max_output_tokens"})
    Provider.events = _events("response.incomplete", Provider.final)
    failures = []
    for shown in (False, True):
        with pytest.raises(OpenAIError) as error:
            _generate(_client(provider), shown=shown)
        failures.append((error.value.failure_kind, error.value.private_diagnostics))
    assert failures[0] == failures[1]
    assert failures[0][0] == "incomplete"


def test_interrupted_stream_is_an_unavailable_provider(provider: str) -> None:
    Provider.events = _events(None, {})
    with pytest.raises(OpenAIError) as error:
        _generate(_client(provider), shown=True)
    assert error.value.failure_kind == "unavailable"


def test_refused_stream_is_sent_again_unstreamed(provider: str) -> None:
    Provider.refuse_stream = True
    assert _generate(_client(provider), shown=True)[0] == _ANSWER
    assert [r.get("stream") for r in Provider.requests] == [True, None]


def test_metered_call_is_never_streamed(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    class Meter:
        def request(self, **kwargs: Any) -> HttpResponse:
            sent.append(kwargs["payload"])
            assert kwargs["data"] == json.dumps(kwargs["payload"]).encode()
            return HttpResponse(200, json.dumps(_final()).encode())

    monkeypatch.setattr(openai_module, "active_token_meter", Meter)
    assert _generate(_client("http://127.0.0.1:1/v1"), shown=True)[0] == _ANSWER
    assert "stream" not in sent[0]


def test_partial_lean_is_only_the_complete_lines_of_the_block() -> None:
    partial = lean_stream.partial_lean_code
    assert partial("Here is the proof.\n```le") == ""
    assert partial("```lean\nimport Mathlib\ntheorem t : 1 =") == "import Mathlib"
    assert partial("```lean\ntheorem t : 1 = 1 := by\n  rfl\n``") == (
        "theorem t : 1 = 1 := by\n  rfl"
    )
    assert partial(_ANSWER) == "import Mathlib\n\ntheorem t : 1 = 1 := by\n  rfl"
    assert partial("import Mathlib\ntheorem") == "import Mathlib"


def _until(condition: Any) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def test_slow_send_never_delays_the_call_and_only_the_latest_text_follows() -> None:
    sent: list[str] = []
    release = threading.Event()

    def send(code: str) -> None:
        sent.append(code)
        release.wait(5)
        raise RuntimeError("send failed")

    with lean_stream.publish_scope(send, interval=0.01), lean_stream.lean_call(str):
        call = lean_stream.active_call()
        assert call is not None
        call.delta("a")
        _until(lambda: sent)
        started = time.monotonic()
        for letter in "bcd":
            call.delta(letter)
        assert time.monotonic() - started < 1
        release.set()
        _until(lambda: len(sent) == 2)
    assert sent == ["a", "abcd"]


def test_one_scope_shows_one_call() -> None:
    sent: list[str] = []
    with lean_stream.publish_scope(sent.append, interval=0.01), lean_stream.lean_call(str):
        first = lean_stream.active_call()
        with lean_stream.lean_call(str):
            second = lean_stream.active_call()
            assert first is not None and second is not None
            first.delta("first")
            second.delta("second")
            _until(lambda: sent)
            second.delta(" more")
        first.delta(" proof")
        _until(lambda: len(sent) == 2)
    assert sent == ["first", "first proof"]


def test_direct_proof_shows_its_lean_while_it_is_written() -> None:
    sent: list[str] = []

    class Client:
        def generate(self, **_kwargs: Any) -> str:
            call = lean_stream.active_call()
            assert call is not None
            call.delta("```lean\nimport Mathlib\n\ntheorem t : 1 = 1 := by\n  rf")
            _until(lambda: sent)
            return _ANSWER

    generator = HybridLeanGenerator(model="m", client=cast(Any, Client()))
    with lean_stream.publish_scope(sent.append, interval=0.01):
        proof = generator.generate_direct_proof(ProofRequest(id="job-1", prompt="1 = 1"), None)
    assert proof.lean_code == "import Mathlib\n\ntheorem t : 1 = 1 := by\n  rfl"
    assert sent == ["import Mathlib\n\ntheorem t : 1 = 1 := by"]


@pytest.mark.parametrize(
    ("preview", "stream", "shown"), [(True, True, True), (True, False, False), (False, True, False)]
)
def test_worker_streams_only_with_both_flags(preview: bool, stream: bool, shown: bool) -> None:
    worker = SimpleNamespace(settings=SimpleNamespace(
        progress_preview_enabled=preview, progress_preview_stream_enabled=stream
    ))
    scope = _ReconciliationMixin._lean_stream_scope(
        cast(Any, worker), proof_job_id="job-1", claim_id="claim"
    )
    with scope, lean_stream.lean_call(str):
        assert (lean_stream.active_call() is not None) is shown
