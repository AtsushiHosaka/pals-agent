from __future__ import annotations

import json
import math
import multiprocessing
import os
import ssl
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from multiprocessing.connection import Connection
from typing import Any, Protocol, cast
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

MAX_HTTP_RESPONSE_BYTES = 1_048_576
# An event stream repeats a few envelope bytes per token, so its raw size is far above the final
# response's; only the final response is held to the response limit.
_EVENT_STREAM_BYTES_PER_RESPONSE_BYTE = 32
_TERMINAL_EVENTS = frozenset({"response.completed", "response.incomplete", "response.failed"})


class HardDeadlineHttpError(RuntimeError):
    """Base class for closed hard-deadline transport failures."""


class HttpDeadlineExceeded(HardDeadlineHttpError):
    pass


class HttpResponseTooLarge(HardDeadlineHttpError):
    pass


class HttpTransportError(HardDeadlineHttpError):
    pass


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status_code: int
    body: bytes
    headers: tuple[tuple[str, str], ...] = ()


class HttpTransport(Protocol):
    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout_seconds: float,
    ) -> HttpResponse: ...


class _ProcessContext(Protocol):
    def Pipe(self, duplex: bool = True) -> tuple[Connection, Connection]: ...

    def Process(
        self,
        *,
        target: Callable[..., object],
        args: tuple[Any, ...],
        daemon: bool,
    ) -> multiprocessing.Process: ...


@dataclass(frozen=True, slots=True)
class HardDeadlineHttpTransport:
    max_response_bytes: int = MAX_HTTP_RESPONSE_BYTES
    process_start_method: str = "spawn"
    # Set by ``streaming``: the request reads an event stream and reports each text delta.
    on_delta: Callable[[str], None] | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if type(self.max_response_bytes) is not int or self.max_response_bytes < 1:
            raise ValueError("max_response_bytes must be a positive integer")
        if self.process_start_method not in {"spawn", "forkserver", "fork"}:
            raise ValueError("unsupported HTTP helper process start method")

    def streaming(self, on_delta: Callable[[str], None]) -> HardDeadlineHttpTransport:
        """This transport for a ``stream: true`` request: same deadline and final response."""
        return replace(self, on_delta=on_delta)

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout_seconds: float,
    ) -> HttpResponse:
        timeout = _positive_timeout(timeout_seconds)
        started_at = time.monotonic()
        deadline = started_at + timeout
        context = cast(
            _ProcessContext,
            multiprocessing.get_context(self.process_start_method),
        )
        parent_connection, child_connection = context.Pipe(duplex=True)
        process = context.Process(
            target=_http_helper,
            args=(child_connection, self.max_response_bytes),
            daemon=True,
        )
        try:
            process.start()
            child_connection.close()
            parent_connection.send(
                {
                    "method": method,
                    "url": url,
                    "headers": headers,
                    "body": body,
                    "socket_timeout": timeout,
                    # Explicitly forward trust for forkserver helpers started before bootstrap.
                    "ssl_cert_file": os.environ.get("SSL_CERT_FILE") or None,
                    **({"stream": True} if self.on_delta is not None else {}),
                }
            )
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not parent_connection.poll(remaining):
                    _terminate_and_reap(process)
                    raise HttpDeadlineExceeded("HTTP request exceeded its hard deadline")
                message = parent_connection.recv()
                if self.on_delta is None or not (
                    isinstance(message, tuple) and len(message) == 2 and message[0] == "delta"
                ):
                    break
                with suppress(Exception):
                    self.on_delta(message[1])
            remaining = deadline - time.monotonic()
            process.join(max(0.0, remaining))
            if process.is_alive() or time.monotonic() >= deadline:
                _terminate_and_reap(process)
                raise HttpDeadlineExceeded("HTTP request exceeded its hard deadline")
        except HardDeadlineHttpError:
            raise
        except (EOFError, OSError, TypeError, ValueError):
            _terminate_and_reap(process)
            raise HttpTransportError("HTTP helper failed") from None
        finally:
            parent_connection.close()
            child_connection.close()

        if not isinstance(message, tuple) or not message:
            raise HttpTransportError("HTTP helper returned an invalid result")
        outcome = message[0]
        if outcome == "response" and len(message) == 4:
            status_code, response_body, response_headers = message[1], message[2], message[3]
            if (
                type(status_code) is not int
                or not isinstance(response_body, bytes)
                or not isinstance(response_headers, tuple)
                or not all(
                    isinstance(name, str) and isinstance(value, str)
                    for name, value in response_headers
                )
            ):
                raise HttpTransportError("HTTP helper returned an invalid response")
            return HttpResponse(
                status_code=status_code,
                body=response_body,
                headers=cast(tuple[tuple[str, str], ...], response_headers),
            )
        if outcome == "too_large":
            raise HttpResponseTooLarge("HTTP response exceeded the byte limit")
        raise HttpTransportError("HTTP request failed")


def _http_helper(connection: Connection, max_response_bytes: int) -> None:
    try:
        message = connection.recv()
        if not isinstance(message, dict):
            connection.send(("transport_error",))
            return
        method = message.get("method")
        url = message.get("url")
        headers = message.get("headers")
        body = message.get("body")
        socket_timeout = message.get("socket_timeout")
        ssl_cert_file = message.get("ssl_cert_file")
        stream = message.get("stream") is True
        if (
            not isinstance(method, str)
            or not isinstance(url, str)
            or not isinstance(headers, dict)
            or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in headers.items()
            )
            or (body is not None and not isinstance(body, bytes))
            or not isinstance(socket_timeout, float)
            or (ssl_cert_file is not None and not isinstance(ssl_cert_file, str))
        ):
            connection.send(("transport_error",))
            return
        request = Request(
            url,
            data=body,
            headers=cast(dict[str, str], headers),
            method=method,
        )
        if urlsplit(url).scheme == "https":
            tls_context = ssl.create_default_context(cafile=ssl_cert_file)
            opener = build_opener(
                ProxyHandler({}), _NoRedirectHandler(), HTTPSHandler(context=tls_context)
            )
        else:
            opener = build_opener(ProxyHandler({}), _NoRedirectHandler())
        try:
            with opener.open(request, timeout=socket_timeout) as response:
                status_code = response.status
                response_headers = tuple(
                    (str(name), str(value)) for name, value in response.headers.items()
                )
                if (
                    stream
                    and status_code == 200
                    and response.headers.get_content_type() == "text/event-stream"
                ):
                    response_body = _relay_event_stream(response, connection, max_response_bytes)
                else:
                    response_body = response.read(max_response_bytes + 1)
        except HTTPError as exc:
            status_code = exc.code
            response_body = exc.read(max_response_bytes + 1)
            response_headers = tuple(
                (str(name), str(value)) for name, value in exc.headers.items()
            )
        if len(response_body) > max_response_bytes:
            connection.send(("too_large",))
            return
        connection.send(("response", status_code, response_body, response_headers))
    except BaseException:
        with suppress(BaseException):
            connection.send(("transport_error",))
    finally:
        connection.close()


def _relay_event_stream(response: Any, connection: Connection, max_response_bytes: int) -> bytes:
    """Forward output text deltas; return the final response object as a non-streamed body.

    A stream that ends, errors or breaks before its terminal event raises: a transport failure,
    exactly like a connection lost while reading a non-streamed body. A stream over the raw limit
    returns an over-long body, which the caller reports as too large.
    """
    limit = max_response_bytes * _EVENT_STREAM_BYTES_PER_RESPONSE_BYTE
    total = 0
    while True:
        line = response.readline(limit - total + 1)
        total += len(line)
        if total > limit:
            return bytes(max_response_bytes + 1)
        if not line.endswith(b"\n"):
            raise ValueError("event stream ended before its terminal event")
        if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
            continue
        event = json.loads(line[5:])
        kind = event.get("type")
        if kind == "response.output_text.delta" and isinstance(event.get("delta"), str):
            connection.send(("delta", event["delta"]))
        elif kind in _TERMINAL_EVENTS and isinstance(event.get("response"), dict):
            return json.dumps(event["response"], ensure_ascii=False).encode("utf-8")
        elif kind == "error":
            raise ValueError("event stream reported an error")


def _terminate_and_reap(process: multiprocessing.Process) -> None:
    if process.pid is None:
        return
    if process.is_alive():
        process.terminate()
        process.join(0.05)
    if process.is_alive():
        process.kill()
    process.join()


class _NoRedirectHandler(HTTPRedirectHandler):
    """Treat every 3xx response as terminal instead of following another origin/path."""

    def redirect_request(
        self,
        req: Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> Request | None:
        del req, fp, code, msg, headers, newurl
        return None


def _positive_timeout(value: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
    ):
        raise ValueError("HTTP timeout must be a positive finite number")
    return float(value)
