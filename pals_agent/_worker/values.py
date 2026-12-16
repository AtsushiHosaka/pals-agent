"""Small value checks shared by the worker modules: identifiers, bounded text, numbers, hashes.

Moved without change from ``pals_agent/worker.py`` (pals#493); ``pals_agent.worker`` re-exports
every name.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime
from typing import Any

import rfc8785

from pals_agent._worker import facade as _api
from pals_agent._worker.constants import _OUTPUT_LANGUAGES


def _unacked(reason: str) -> bool:
    """Log why a delivery keeps its receipt. `reason` is a closed label, never content."""
    _api._logger.warning("worker_delivery_unacked reason=%s", reason)
    return False


def _is_canonical_uuid4(value: str) -> bool:
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value


def _bounded_text(value: Any, *, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError("bounded text field is invalid")
    return value


def _positive_int(value: Any) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("positive integer field is invalid")
    return value


def _nonnegative_int(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("nonnegative integer field is invalid")
    return value


def _aware_timestamp(value: Any) -> None:
    if not isinstance(value, str):
        raise ValueError("timestamp field is invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("timestamp field is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp field must include a timezone")


def _required_output_language(payload: dict[str, Any]) -> str:
    language = payload.get("output_language")
    if not isinstance(language, str):
        raise ValueError("worker resource output language is invalid")
    _require_output_language_value(language)
    return language


def _required_verification_candidate_id(payload: dict[str, Any]) -> str:
    candidate_id = _required_text(payload, "verification_candidate_id")
    if not _is_canonical_uuid4(candidate_id):
        raise ValueError("worker verification candidate id is invalid")
    return candidate_id


def _required_generation_session_id(payload: dict[str, Any]) -> str:
    session_id = _required_text(payload, "generation_session_id")
    if not _is_canonical_uuid4(session_id):
        raise ValueError("worker proof generation session is invalid")
    return session_id


def _required_sha256(payload: dict[str, Any], key: str) -> str:
    value = _required_text(payload, key)
    if re.fullmatch(r"[0-9a-f]{64}", value, flags=re.ASCII) is None:
        raise ValueError(f"worker {key} is invalid")
    return value


def _require_output_language_value(language: str) -> None:
    if language not in _OUTPUT_LANGUAGES:
        raise ValueError("worker resource output language is invalid")


def _text_sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical_json_sha256(value: dict[str, Any]) -> str:
    return hashlib.sha256(rfc8785.dumps(value)).hexdigest()


def _required_mapping(payload: dict[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"Worker input is missing object field: {key}")
    return value


def _required_text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Worker input is missing text field: {key}")
    return value.strip()
