"""Start the chat router while the Recipe correspondence review is still running.

Only the order in time changes (PALS_CHAT_PARALLEL_INTENT_ENABLED, default off). The review's
verdict and the router's prompt, schema, model and validation are those of the serial path, and
an approved catalog reuse is returned exactly as before, without the router's answer.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Event
from typing import Any

from pals_agent.openai import OpenAIError
from pals_agent.recipe_semantic import SemanticAttempt
from pals_agent.recipe_semantic_contract import fresh_plain_request
from pals_agent.token_meter import (
    TokenMeterError,
    active_token_meter,
    optional_token_calls,
    permit_observer,
)

# A long statement is repeated in extracted_statement and may not fit the reduced output limit.
MAX_STATEMENT_BYTES = 2000
# A permit reserves the whole output limit. The serial limit (6000) reserved next to the two
# reviews can exceed a paid request's token cap, so the early call reserves less. A cut-off
# reply is asked again with the serial limit.
MAX_OUTPUT_TOKENS = 2000

Routed = tuple[dict[str, Any], str]


def eligible(request: dict[str, Any]) -> bool:
    """Only the fresh plain requests that reach the Recipe review at all."""
    return (
        fresh_plain_request(request)
        and len(request["statement"].encode()) <= MAX_STATEMENT_BYTES
    )


def review_with_route(
    review: Callable[[Callable[[], None]], SemanticAttempt | None],
    route: Callable[[bool], Routed],
    follow: Callable[[Routed], None] | None = None,
) -> tuple[SemanticAttempt | None, Routed | None]:
    """Run ``review`` here and ``route(early=True)`` beside it, after the review's own permits.

    The second value is None only when the review approved a catalog answer. An early call that
    never received a token permit, or whose reply was cut off, is repeated as ``route(False)``;
    any other failure of it fails the request as the serial call would.
    """
    metered = active_token_meter() is not None
    released, abandoned, permitted, reviewed = Event(), Event(), Event(), Event()

    def early() -> Routed | None:
        released.wait()
        if abandoned.is_set():
            return None
        # Optional: a refused or failed early call must not cancel the required review calls.
        with optional_token_calls():
            with permit_observer(permitted.set):
                routed = route(True)
            # Ahead of the review only; afterwards the serial call is just as early.
            if follow is not None and not reviewed.is_set() and not abandoned.is_set():
                follow(routed)
            return routed

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="pals-chat-intent") as pool:
        future = pool.submit(copy_context().run, early)
        answered = True  # a raising review must not start the router
        try:
            semantic = review(released.set)
            answered = semantic is not None and semantic.answer is not None
            reviewed.set()
        finally:
            if answered:
                abandoned.set()
            released.set()
        if answered:
            return semantic, None  # leaving the pool waits for a started call and its receipt
        try:
            routed = future.result()
        except OpenAIError as error:
            if error.failure_kind != "incomplete" and (not metered or permitted.is_set()):
                raise
        except TokenMeterError:
            if permitted.is_set():
                raise
        else:
            if routed is not None:
                return semantic, routed
    return semantic, route(False)
