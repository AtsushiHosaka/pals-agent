"""The preflight started while the Recipe review still runs (PALS_CHAT_EARLY_PREFLIGHT_ENABLED).

The early call sends the serial path's prompt, schema, model and effort with a lower reserved
output limit. The serial step takes its reply only for exactly the same bound input.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event
from typing import Any

from pals_agent.linked_chat import linked_chat_prompt
from pals_agent.openai import OpenAIError
from pals_agent.token_meter import TokenMeterError, active_token_meter, permit_observer

# As for the early router: the serial limit reserved next to the two reviews can exceed a paid
# request's token cap. A cut-off reply is asked again with the serial limit.
MAX_OUTPUT_TOKENS = 2000

_active: ContextVar[EarlyPreflight | None] = ContextVar("pals_early_preflight", default=None)


def _key(prompt: str, schema: dict[str, Any]) -> tuple[str, str]:
    return linked_chat_prompt(prompt), json.dumps(schema, sort_keys=True)


class EarlyPreflight:
    def __init__(self) -> None:
        self._key: tuple[str, str] | None = None
        self._value: dict[str, Any] | None = None
        self._error: Exception | None = None

    def run(
        self, prompt: str, schema: dict[str, Any], call: Callable[[], dict[str, Any]]
    ) -> None:
        """Make the call inside the caller's optional-call and linked-chat scopes. Never raises.

        A call that got no token permit, or whose reply was cut off, is left to the serial step.
        Any other failure is raised there, as the serial call would have failed.
        """
        permitted = Event()
        metered = active_token_meter() is not None
        key = _key(prompt, schema)
        try:
            with permit_observer(permitted.set):
                self._value = call()
        except OpenAIError as error:
            if error.failure_kind == "incomplete" or (metered and not permitted.is_set()):
                return
            self._error = error
        except TokenMeterError as error:
            if not permitted.is_set():
                return
            self._error = error
        except Exception as error:  # noqa: BLE001 - raised by the serial step
            self._error = error
        self._key = key

    def take(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any] | None:
        if self._key is None or self._key != _key(prompt, schema):
            return None
        self._key = None
        if self._error is not None:
            raise self._error
        return self._value


@contextmanager
def early_preflight_scope(early: EarlyPreflight) -> Iterator[None]:
    token = _active.set(early)
    try:
        yield
    finally:
        _active.reset(token)


def take_early_preflight(prompt: str, schema: dict[str, Any]) -> dict[str, Any] | None:
    early = _active.get()
    return None if early is None else early.take(prompt, schema)
