"""Show the Lean of a direct proof while the model is still writing it (pals#329).

Display only: the model call's final result, usage and metering never read anything from here.
The worker opens ``publish_scope``; the generator marks the call to show with ``lean_call``; the
OpenAI client streams that call and feeds ``active_call().delta``. A separate thread renders the
newest text and sends it, so neither a slow nor a failing send can delay generation. One scope
shows one call at a time: parallel candidates never alternate on the screen.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

PREVIEW_INTERVAL_SECONDS = 2.0
_IDLE_SECONDS = 0.2
_OPENING_FENCE = re.compile(r"```(?:lean4?|Lean)?[ \t]*\n")
_logger = logging.getLogger(__name__)


def partial_lean_code(text: str) -> str:
    """The complete lines of the Lean in a possibly unfinished answer; "" while there is none."""
    opening = _OPENING_FENCE.search(text)
    if opening is not None:
        body = text[opening.end() :]
        closing = body.find("```")
        if closing >= 0:
            return body[:closing].strip()
    else:
        body = text.lstrip()
        if not body.startswith(("import ", "theorem ", "example ")):
            return ""
    return body[: body.rfind("\n") + 1].strip()


class LeanCall:
    """The text of one streamed model call."""

    def __init__(self, publisher: _Publisher, render: Callable[[str], str]) -> None:
        self.publisher = publisher
        self.render = render
        self.chunks: list[str] = []

    def restart(self) -> None:
        """A new provider attempt of the same call: its text starts over."""
        with self.publisher.lock:
            self.chunks.clear()

    def delta(self, text: str) -> None:
        self.publisher.add(self, text)


class _Publisher:
    def __init__(self, send: Callable[[str], None], interval: float) -> None:
        self.send = send
        self.interval = interval
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.owner: LeanCall | None = None
        self.sent = False
        self.thread: threading.Thread | None = None

    def add(self, call: LeanCall, text: str) -> None:
        with self.lock:
            call.chunks.append(text)
            if self.owner is None:
                self.owner = call
            if self.thread is None and not self.stopped.is_set():
                self.thread = threading.Thread(
                    target=self._run, name="pals-lean-preview", daemon=True
                )
                self.thread.start()

    def finish(self, call: LeanCall) -> None:
        """A shown call ending ends the preview; one that showed nothing frees the place."""
        with self.lock:
            if self.owner is not call:
                return
            if self.sent:
                self.stopped.set()
            else:
                self.owner = None

    def _run(self) -> None:
        last = ""
        while not self.stopped.is_set():
            pause = min(_IDLE_SECONDS, self.interval)
            try:
                with self.lock:
                    owner = self.owner
                    raw = "".join(owner.chunks) if owner is not None else ""
                code = owner.render(raw) if owner is not None else ""
                if code and code != last:
                    with self.lock:
                        if self.stopped.is_set() or self.owner is not owner:
                            continue
                        self.sent = True
                    last = code
                    pause = self.interval
                    self.send(code)
            except Exception:  # noqa: BLE001 - a preview must never affect the job
                _logger.warning("lean_stream_preview_failed")  # closed code: no content
            self.stopped.wait(pause)


_publisher: ContextVar[_Publisher | None] = ContextVar("pals_lean_stream", default=None)
_call: ContextVar[LeanCall | None] = ContextVar("pals_lean_stream_call", default=None)


@contextmanager
def publish_scope(
    send: Callable[[str], None], *, interval: float = PREVIEW_INTERVAL_SECONDS
) -> Iterator[None]:
    """Send the Lean of ``lean_call`` blocks run in this context. Never waits for a send."""
    publisher = _Publisher(send, interval)
    token = _publisher.set(publisher)
    try:
        yield
    finally:
        _publisher.reset(token)
        publisher.stopped.set()


@contextmanager
def lean_call(render: Callable[[str], str]) -> Iterator[None]:
    """Mark the model call of this block as one to show; ``render`` turns its text into Lean."""
    publisher = _publisher.get()
    if publisher is None:
        yield
        return
    call = LeanCall(publisher, render)
    token = _call.set(call)
    try:
        yield
    finally:
        _call.reset(token)
        publisher.finish(call)


def active_call() -> LeanCall | None:
    return _call.get()
