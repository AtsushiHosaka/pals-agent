"""The receive loop of ``SqsProofWorker``.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]

from pals_agent._worker import facade as _api
from pals_agent._worker.constants import (
    _SQS_BACKOFF_MAX_SECONDS,
    _SQS_FAILED_DELIVERY_LIMIT,
    _SQS_OUTAGE_LIMIT_SECONDS,
)
from pals_agent._worker.finalize_stage import _FinalizeStageMixin
from pals_agent._worker.ports import WorkerSqsUnavailableError


class _LoopMixin(_FinalizeStageMixin):
    """The receive loop of ``SqsProofWorker``."""

    __slots__ = ()

    def run_forever(self) -> None:
        # Drain only at delivery boundaries; never interrupt a model call or
        # acknowledge a delivery merely because shutdown was requested.
        failures = 0
        outage_started = 0.0
        failed_deliveries = 0
        received = False

        def receive_succeeded() -> None:
            # A later error on this delivery may come after a long job, not a continuous outage.
            nonlocal failures, received
            failures = 0
            received = True

        while not self.stop_requested():
            received = False
            try:
                processed = self.run_once(on_received=receive_succeeded)
            except (BotoCoreError, ClientError) as error:
                # SQS was unreachable. An undeleted receipt returns after its visibility timeout
                # and the API claim fences a repeat, so waiting here loses nothing.
                if received:
                    failed_deliveries += 1
                    consecutive = failed_deliveries
                    if failed_deliveries >= _SQS_FAILED_DELIVERY_LIMIT:
                        raise WorkerSqsUnavailableError("SQS delivery failure limit") from error
                else:
                    if failures == 0:
                        outage_started = self.monotonic()
                    failures += 1
                    consecutive = failures
                    if self.monotonic() - outage_started >= _SQS_OUTAGE_LIMIT_SECONDS:
                        raise WorkerSqsUnavailableError("SQS outage limit exceeded") from error
                delay = min(_SQS_BACKOFF_MAX_SECONDS, 2.0 ** min(consecutive, 8))
                _api._logger.error(
                    "worker_sqs_unavailable lane=%s error=%s consecutive=%d delay_seconds=%.0f",
                    self.lane, type(error).__name__, consecutive, delay,
                )
                self._sleep_until_stop(delay)
                continue
            failures = 0
            if processed:
                failed_deliveries = 0
            if not processed and not self.stop_requested():
                self.sleep(self.settings.worker_idle_sleep_seconds)

    def _sleep_until_stop(self, seconds: float) -> None:
        deadline = self.monotonic() + seconds
        while not self.stop_requested():
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                return
            self.sleep(min(1.0, remaining))
