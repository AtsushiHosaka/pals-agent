"""Worker constants, type aliases, queue URL and learner failure messages.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Final, Literal

from pals_agent.model_roles import ModelRole, fixed_model_default
from pals_agent.settings import AgentSettings

ClaimStatus = Literal[
    "acquired",
    "busy",
    "terminal",
    "lease_too_short",
    "not_ready",
]
ResourceKind = Literal["proof_job", "explanation", "clarification"]
VisibilityExtender = Callable[[int], None]
WorkerLane = Literal["all", "proof", "assessment"]
_SQS_BACKOFF_MAX_SECONDS: Final = 60.0
# Long enough to ride out a brownout or credential rotation, short enough that a lane which cannot
# consume does not keep reporting healthy past what an operator would accept as an outage.
_SQS_OUTAGE_LIMIT_SECONDS: Final = 900.0
# Deliveries that came in but could not be finished with SQS, such as a denied delete. A job can
# outlast the outage limit, so these are counted rather than timed.
_SQS_FAILED_DELIVERY_LIMIT: Final = 5


def worker_queue_url(settings: AgentSettings, lane: WorkerLane) -> str:
    """Resolve a lane only after checking the queues provide actual isolation."""
    if lane not in {"all", "proof", "assessment"}:
        raise ValueError("Worker lane must be all, proof, or assessment")
    proof_queue = settings.proof_jobs_queue_url
    if not proof_queue:
        raise RuntimeError("PALS_PROOF_JOBS_QUEUE_URL is required for the worker.")
    if lane == "all":
        return proof_queue
    if lane == "proof" and getattr(settings, "proof_capability", "full") != "full":
        raise RuntimeError("The proof worker lane requires PALS_PROOF_CAPABILITY=full.")
    assessment_queue = getattr(settings, "proof_requests_queue_url", None)
    if not assessment_queue:
        raise RuntimeError("PALS_PROOF_REQUESTS_QUEUE_URL is required for dedicated worker lanes.")
    if assessment_queue == proof_queue:
        raise RuntimeError("Proof and assessment worker lanes require different queue URLs.")
    return assessment_queue if lane == "assessment" else proof_queue

_NON_VERIFIED_TERMINAL_STATES: Final = frozenset({"failed", "canceled"})


@dataclass(slots=True)
class _T2Carry:
    """The T2 lane's calls that outlive one pipeline run inside a single delivery.

    ``explanation`` and ``review`` are model calls started beside the API's compile of exactly one
    candidate source; each is adopted only for that exact source and dropped otherwise.
    ``background`` is the set of calls the lane left running (a race loser). Nothing is kept across
    deliveries: a redelivered job simply generates these again.
    """

    explanation: Any = None
    review: Any = None
    background: Any = None

    def drain(self, timeout: float = 10.0) -> None:
        if self.background is not None:
            with suppress(Exception):
                self.background.drain(timeout)


_T2_CARRY: ContextVar[_T2Carry | None] = ContextVar("pals_worker_t2_carry", default=None)
# The queue receive count of the delivery being processed; None when unknown. Set by
# process_proof_job so the recursion that follows Lean reconciliation sees it too.
_DELIVERY_RECEIVE_COUNT: ContextVar[int | None] = ContextVar(
    "pals_worker_delivery_receive_count", default=None
)


class _EarlyExplainer:
    """An ``explain``-shaped object for ``ProofPipeline.explainer``."""

    def __init__(self, explain: Callable[..., Any]) -> None:
        self.explain = explain
_CLAIM_STATUSES: Final = frozenset({"acquired", "busy", "terminal", "lease_too_short", "not_ready"})
_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$", re.ASCII)
_MODEL_ARTIFACT_URI_RE = re.compile(
    r"^s3://[A-Za-z0-9][A-Za-z0-9.-]{0,254}/proof-jobs/"
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}/result\.lean$",
    re.ASCII,
)
_OPENMATH_ROLE_MODEL = fixed_model_default(ModelRole.OPENMATH)
_TERMINAL_MARGIN_SECONDS: Final = 30.0
# An ordinary candidate settles within five attempts under a 310 s lease plus the API's 425 s of
# interruption backoff. A Recipe candidate can take longer, and a later delivery picks it up.
_CANDIDATE_RECONCILIATION_TIMEOUT_SECONDS: Final = 2000.0
# Each poll is a fresh-process HTTP call of about 0.3 s, so a long sleep dominates the wait. A Lean
# verification usually settles within seconds, so, only with PALS_FAST_CANDIDATE_POLL_ENABLED
# (default off), poll fast at first and slow down for a candidate that is still compiling (the
# API's attempt lease is 310 s). The API opens a database connection per request, so the fast
# interval stays off until a connection pool is in production; the default is a fixed 1 s.
_CANDIDATE_RECONCILIATION_POLL_SCHEDULE: Final = ((30.0, 0.25), (90.0, 0.5))
# A delivery that fails closed for a reason the job's own stored data carries (data any worker
# version rejects) three times in a row can never succeed on a fourth: SQS has redelivered it
# after two full visibility timeouts. The queue's receive count is the only state that survives a
# worker restart. The worker holds no claim and takes none: it tells the API the count and what
# it saw, and the API decides atomically (live claim, pending compile, change since, idle time).
# A refusal or an outage leaves nothing behind, so the next delivery simply asks again; acting at
# the third receive leaves two more before the redrive policy moves the message to the DLQ.
_NO_PROGRESS_TERMINALIZE_RECEIVE_COUNT: Final = 3
# A generation claim the API answers with HTTP 5xx leaves the receipt undeleted, and the claim's
# one-hour visibility (set earlier in the delivery) would hide it for that hour (pals#451). On a
# 5xx, return the receipt after a short delay instead, for the first few deliveries only; a later
# delivery, or one whose receive count is unknown, keeps the long visibility as before. 4xx and
# every other failure are unchanged.
_CLAIM_5XX_RETRY_VISIBILITY_SECONDS: Final = 30
_CLAIM_5XX_RETRY_MAX_RECEIVE_COUNT: Final = 5
# Waits before the second and third try of a progress write (pals-agent#140). One write failing
# must not throw away the generation already paid for. Re-sending is safe: the API accepts the
# same state again from the claim holder, and answers a repeated terminal write as terminal.
_PROGRESS_WRITE_RETRY_DELAYS_SECONDS: Final = (0.5, 1.0)
_NO_PROGRESS_TERMINALIZABLE_STATES: Final = frozenset(
    {
        "queued",
        "retrieving_context",
        "drafting",
        "sketching",
        "proving",
        "compiling",
        "repairing",
        "semantic_review",
    }
)
_CANDIDATE_RECONCILIATION_POLL_SECONDS: Final = 1.0
_CANDIDATE_RECONCILIATION_VISIBILITY_SECONDS: Final = 360
_CANDIDATE_RECONCILIATION_REFRESH_SECONDS: Final = 300.0
_MAX_EXPLANATION_MODEL_CALLS: Final = 5
_STATUS_CONTEXT_SCHEMA: Final = "pals.proof-status-context.v1"
_CLARIFICATION_DISPATCH_SCHEMA_VERSION: Final = "pals.proof-clarification-dispatch.v1"
_SEMANTIC_REVIEW_SCHEMA_VERSION: Final = "pals.proof-semantic-review.v2"
_OUTPUT_REVIEW_SCHEMA_VERSION: Final = "pals.proof-output-review.v2"
_OUTPUT_LANGUAGES: Final = frozenset({"en", "ja", "zh-Hans", "zh-Hant"})
_LEARNER_FAILURE_MESSAGES: Final = {
    "en": {
        "openai.error": "Proof generation failed.",
        "ollama.error": "Proof generation failed.",
        "llm.generation_failed": "Proof generation failed.",
        "pals.repair_generator_unavailable": "Proof generation failed.",
        "llm.empty": "Proof generation returned no usable Lean code.",
        "pals.generation_empty": "Proof generation returned no usable Lean code.",
        "pals.repair_route_invalid_response": "Repair route selection failed.",
        "pals.repair_route_transport_error": "Repair route selection failed.",
        "pals.repair_route_selection_failed": "Repair route selection failed.",
        "pals.openmath_structuring_failed": "The theorem statement could not be structured.",
        "pals.proof_flow_retrieval_failed": "Proof Flow could not provide reusable context.",
        "pals.artifact_checkpoint_failed": "The proof result could not be durably persisted.",
        "pals.artifact_persistence_failed": "The proof result could not be durably persisted.",
        "pals.theorem_alignment_failed": (
            "The generated Lean theorem did not match the requested theorem."
        ),
        "pals.explanation_deadline_exceeded": "Explanation generation exceeded its deadline.",
        "pals.explanation_review_failed": "Explanation review failed.",
        "pals.explanation_failed": "Explanation generation failed.",
        "pals.explanation_reference_mismatch": (
            "Explanation references no longer match the verified proof."
        ),
        "pals.clarification_deadline_exceeded": "Clarification generation exceeded its deadline.",
        "pals.clarification_review_failed": "Clarification review failed.",
        "pals.clarification_failed": "Clarification generation failed.",
        "pals.clarification_reference_mismatch": (
            "Clarification references no longer match the verified proof."
        ),
    },
    "ja": {
        "openai.error": "証明の生成に失敗しました。",
        "ollama.error": "証明の生成に失敗しました。",
        "llm.generation_failed": "証明の生成に失敗しました。",
        "pals.repair_generator_unavailable": "証明の生成に失敗しました。",
        "llm.empty": "利用できる Lean コードを生成できませんでした。",
        "pals.generation_empty": "利用できる Lean コードを生成できませんでした。",
        "pals.repair_route_invalid_response": "修復手順の選択に失敗しました。",
        "pals.repair_route_transport_error": "修復手順の選択に失敗しました。",
        "pals.repair_route_selection_failed": "修復手順の選択に失敗しました。",
        "pals.openmath_structuring_failed": "定理の記述を構造化できませんでした。",
        "pals.proof_flow_retrieval_failed": (
            "Proof Flow から再利用可能な文脈を取得できませんでした。"
        ),
        "pals.artifact_checkpoint_failed": "証明結果を永続的に保存できませんでした。",
        "pals.artifact_persistence_failed": "証明結果を永続的に保存できませんでした。",
        "pals.theorem_alignment_failed": (
            "生成された Lean 定理が要求された定理と一致しませんでした。"
        ),
        "pals.explanation_deadline_exceeded": "説明の生成が期限内に完了しませんでした。",
        "pals.explanation_review_failed": "説明のレビューに失敗しました。",
        "pals.explanation_failed": "説明の生成に失敗しました。",
        "pals.explanation_reference_mismatch": "説明の参照が検証済みの証明と一致しなくなりました。",
        "pals.clarification_deadline_exceeded": "追加回答の生成が期限内に完了しませんでした。",
        "pals.clarification_review_failed": "追加回答のレビューに失敗しました。",
        "pals.clarification_failed": "追加回答の生成に失敗しました。",
        "pals.clarification_reference_mismatch": (
            "追加回答の参照が検証済みの証明と一致しなくなりました。"
        ),
    },
    "zh-Hans": {
        "openai.error": "证明生成失败。",
        "ollama.error": "证明生成失败。",
        "llm.generation_failed": "证明生成失败。",
        "pals.repair_generator_unavailable": "证明生成失败。",
        "llm.empty": "未能生成可用的 Lean 代码。",
        "pals.generation_empty": "未能生成可用的 Lean 代码。",
        "pals.repair_route_invalid_response": "选择修复步骤失败。",
        "pals.repair_route_transport_error": "选择修复步骤失败。",
        "pals.repair_route_selection_failed": "选择修复步骤失败。",
        "pals.openmath_structuring_failed": "无法结构化定理陈述。",
        "pals.proof_flow_retrieval_failed": "Proof Flow 未能提供可复用的上下文。",
        "pals.artifact_checkpoint_failed": "无法持久保存证明结果。",
        "pals.artifact_persistence_failed": "无法持久保存证明结果。",
        "pals.theorem_alignment_failed": "生成的 Lean 定理与请求的定理不匹配。",
        "pals.explanation_deadline_exceeded": "说明生成已超过截止时间。",
        "pals.explanation_review_failed": "说明审核失败。",
        "pals.explanation_failed": "说明生成失败。",
        "pals.explanation_reference_mismatch": "说明中的引用不再与已验证的证明相符。",
        "pals.clarification_deadline_exceeded": "补充回答生成已超过截止时间。",
        "pals.clarification_review_failed": "补充回答审核失败。",
        "pals.clarification_failed": "补充回答生成失败。",
        "pals.clarification_reference_mismatch": "补充回答中的引用不再与已验证的证明相符。",
    },
    "zh-Hant": {
        "openai.error": "證明生成失敗。",
        "ollama.error": "證明生成失敗。",
        "llm.generation_failed": "證明生成失敗。",
        "pals.repair_generator_unavailable": "證明生成失敗。",
        "llm.empty": "未能產生可用的 Lean 程式碼。",
        "pals.generation_empty": "未能產生可用的 Lean 程式碼。",
        "pals.repair_route_invalid_response": "選擇修復步驟失敗。",
        "pals.repair_route_transport_error": "選擇修復步驟失敗。",
        "pals.repair_route_selection_failed": "選擇修復步驟失敗。",
        "pals.openmath_structuring_failed": "無法結構化定理陳述。",
        "pals.proof_flow_retrieval_failed": "Proof Flow 未能提供可重用的脈絡。",
        "pals.artifact_checkpoint_failed": "無法持久保存證明結果。",
        "pals.artifact_persistence_failed": "無法持久保存證明結果。",
        "pals.theorem_alignment_failed": "產生的 Lean 定理與請求的定理不相符。",
        "pals.explanation_deadline_exceeded": "說明生成已超過截止時間。",
        "pals.explanation_review_failed": "說明審核失敗。",
        "pals.explanation_failed": "說明生成失敗。",
        "pals.explanation_reference_mismatch": "說明中的參照不再與已驗證的證明相符。",
        "pals.clarification_deadline_exceeded": "補充回答生成已超過截止時間。",
        "pals.clarification_review_failed": "補充回答審核失敗。",
        "pals.clarification_failed": "補充回答生成失敗。",
        "pals.clarification_reference_mismatch": "補充回答中的參照不再與已驗證的證明相符。",
    },
}
