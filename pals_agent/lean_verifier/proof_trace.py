"""Explanations of verified proofs (pals#568), made inside the verifier. Off unless enabled.

The translator is a separate program that only some images carry; this module runs its command
line and nothing else. Extraction elaborates the source again, so it runs Lean under the limits of
a compile, only for a source this process has verified, one at a time, and it is killed as soon as
a compile arrives. It never changes a verification result.

The extractor shares a process with the source it elaborates, so its output can be forged: it is
bounded here, bound to the requested source and checked again by the API.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import re
import shutil
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final, cast

from pals_agent.lean import LeanCompileInterrupted, _run_limited_process
from pals_agent.lean_profiles import DEFAULT_PROFILE_NAME
from pals_agent.lean_source_policy import (
    final_example_span,
    strip_lean_comments_and_strings,
)
from pals_agent.lean_verifier.proof_trace_lean import (
    LEAN_VARIABLE,
    SCRATCH_VARIABLE,
    TIMEOUT_VARIABLE,
)

LOGGER: Final = logging.getLogger("pals_agent.lean_verifier.proof_trace")
TRANSLATOR_MODULE: Final = "lean_translator"
LEAN_WRAPPER: Final = "pals-proof-trace-lean"
TRACE_SCHEMA_VERSION: Final = "pals.proof-trace.v1"
LANGUAGES: Final = ("en", "ja")
TIMEOUT_SECONDS: Final = 90.0
# The API's upload limit for one language.
MAX_DOCUMENT_BYTES: Final = 2 * 1024 * 1024
_MAX_OUTPUT_BYTES: Final = 8 * 1024 * 1024
_MAX_RAW_BYTES: Final = 8 * 1024 * 1024
_MAX_STEPS: Final = 2000
_MAX_DEPTH: Final = 32
_MAX_REMEMBERED_SOURCES: Final = 256
_PREEMPT_WAIT_SECONDS: Final = 10.0
# Library profile of this verifier -> the translator's name for the same pinned workspace.
_TRANSLATOR_PROFILES: Final = {
    DEFAULT_PROFILE_NAME: "mathlib-4.32",
    "stacks-4.35": "stacks-4.35",
}
# The translator explains a declaration by name, so an ``example`` is named in its copy.
_EXAMPLE_NAME: Final = "pals_example"
_SCOPE_OR_THEOREM: Final = re.compile(
    r"^[ \t]*(?:(?P<open>namespace|section)(?:[ \t]+(?P<opened>\S+))?[ \t]*$"
    r"|(?P<close>end)(?:[ \t]+\S+)?[ \t]*$)"
    r"|(?<![\w.«'])(?:theorem|lemma)\s+(?P<theorem>(?:[^\s(){}\[\]⦃⦄:«»]|«[^»]*»)+)",
    re.MULTILINE,
)


class ProofTraceError(Exception):
    """No explanation was produced. ``status`` is a closed word that is safe to log."""

    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


class ExtractionGate:
    """At most one extraction, and none while a compile runs."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._compiles = 0
        self._running: threading.Event | None = None

    @contextmanager
    def compile(self) -> Iterator[None]:
        """Kill a running extraction and wait for it to be gone before compiling."""
        with self._changed:
            self._compiles += 1
            if self._running is not None:
                self._running.set()
                self._changed.wait_for(lambda: self._running is None, _PREEMPT_WAIT_SECONDS)
        try:
            yield
        finally:
            with self._changed:
                self._compiles -= 1

    @contextmanager
    def extraction(self) -> Iterator[threading.Event | None]:
        """Yield the event that cancels this extraction, or ``None`` when it may not start."""
        with self._changed:
            cancel = None if self._compiles or self._running is not None else threading.Event()
            if cancel is not None:
                self._running = cancel
        try:
            yield cancel
        finally:
            if cancel is not None:
                with self._changed:
                    self._running = None
                    self._changed.notify_all()

    def cancel(self) -> None:
        with self._changed:
            if self._running is not None:
                self._running.set()


def qualified_theorem_name(source: str) -> str | None:
    """The full name of the last ``theorem`` or ``lemma``, the statement a proof is about."""
    scopes: list[str | None] = []
    name: str | None = None
    for match in _SCOPE_OR_THEOREM.finditer(strip_lean_comments_and_strings(source)):
        if match.group("open") is not None:
            opened = match.group("opened")
            scopes.append(opened if match.group("open") == "namespace" else None)
        elif match.group("close") is not None:
            if scopes:
                scopes.pop()
        else:
            written = match.group("theorem").split(".{")[0].rstrip(".")
            if written.startswith("_root_."):
                name = written.removeprefix("_root_.")
            else:
                name = ".".join([*(scope for scope in scopes if scope), written])
    return name


@dataclass(frozen=True)
class _Renamed:
    """Where the translator's copy differs from the verified source, in UTF-8 bytes."""

    text: str
    start: int
    old_length: int
    new_length: int

    def original_offset(self, offset: int) -> int:
        if offset >= self.start + self.new_length:
            return offset - self.new_length + self.old_length
        return min(offset, self.start)


def _name_example(source: str) -> _Renamed | None:
    span = final_example_span(source)
    if span is None:
        return None
    begin, end = span
    name, suffix = _EXAMPLE_NAME, 1
    while name in source:
        name, suffix = f"{_EXAMPLE_NAME}_{suffix}", suffix + 1
    declaration = f"theorem {name}"
    return _Renamed(
        text=source[:begin] + declaration + source[end:],
        start=len(source[:begin].encode("utf-8")),
        old_length=len(source[begin:end].encode("utf-8")),
        new_length=len(declaration),
    )


def _restore(value: object, renamed: _Renamed) -> None:
    """Point every byte offset of one rendering back into the verified source."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key in ("startByte", "endByte") and isinstance(child, int):
                value[key] = renamed.original_offset(child)
            else:
                _restore(child, renamed)
    elif isinstance(value, list):
        for child in value:
            _restore(child, renamed)


@dataclass(slots=True)
class ProofTraceExtractor:
    project_dir: Path
    scratch_dir: Path
    translator_profile: str
    lean_wrapper: str
    lean_binary: str = "lean"
    lake_binary: str = "lake"
    command: tuple[str, ...] = (sys.executable, "-I", "-m", TRANSLATOR_MODULE)
    timeout_seconds: float = TIMEOUT_SECONDS
    child_path: str = "/opt/elan/bin:/usr/local/bin:/usr/bin:/bin"
    elan_home: str = "/opt/elan"
    _verified: OrderedDict[str, None] = field(default_factory=OrderedDict, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def remember_verified(self, lean_code: str) -> None:
        with self._lock:
            key = _sha256(lean_code)
            self._verified[key] = None
            self._verified.move_to_end(key)
            while len(self._verified) > _MAX_REMEMBERED_SOURCES:
                self._verified.popitem(last=False)

    def was_verified(self, lean_code: str) -> bool:
        with self._lock:
            return _sha256(lean_code) in self._verified

    def extract(self, lean_code: str, cancel: threading.Event) -> dict[str, dict[str, Any]]:
        """Run the translator once over Lean, then render the saved trace in each language."""
        started = time.monotonic()
        status = "failed"
        try:
            documents = self._extract(lean_code, cancel, started + self.timeout_seconds)
            status = "extracted"
            return documents
        except ProofTraceError as error:
            status = error.status
            raise
        finally:
            LOGGER.info(
                "lean_proof_trace status=%s elapsed_ms=%.0f",
                status, (time.monotonic() - started) * 1000,
            )

    def _extract(
        self, lean_code: str, cancel: threading.Event, deadline: float
    ) -> dict[str, dict[str, Any]]:
        renamed = _name_example(lean_code)
        text = lean_code if renamed is None else renamed.text
        theorem = qualified_theorem_name(text)
        if theorem is None or theorem.startswith("-"):
            raise ProofTraceError("no_theorem")
        lean_binary = shutil.which(self.lean_binary)
        if lean_binary is None:
            raise ProofTraceError("lean_unavailable")
        with TemporaryDirectory(prefix="pals-lean-", dir=self.scratch_dir) as directory:
            scratch = Path(directory)
            source = scratch / "Main.lean"
            source.write_text(text, encoding="utf-8")
            source.chmod(0o400)
            raw = scratch / "raw.json"
            environment = {
                "PATH": self.child_path,
                "HOME": str(scratch),
                "TMPDIR": str(scratch),
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "ELAN_HOME": self.elan_home,
                SCRATCH_VARIABLE: str(scratch),
                LEAN_VARIABLE: lean_binary,
                TIMEOUT_VARIABLE: str(self.timeout_seconds),
            }
            english = self._run(
                [
                    str(source), theorem, "--format", "artifact", "--language", "en",
                    "--profile", self.translator_profile,
                    "--workspace", str(self.project_dir),
                    "--lean", self.lean_wrapper, "--lake", self.lake_binary,
                    "--raw-output", str(raw),
                ],
                environment, cancel, deadline,
            )
            documents = {"en": _document(english, "en", text)}
            # The other language needs no Lean; without it the English one is still useful.
            try:
                if raw.is_symlink() or raw.stat().st_size > _MAX_RAW_BYTES:
                    raise ProofTraceError("output_too_large")
                japanese = self._run(
                    ["--from-raw", str(raw), "--format", "artifact", "--language", "ja"],
                    environment, cancel, deadline,
                )
                documents["ja"] = _document(japanese, "ja", text)
            except (ProofTraceError, OSError):
                if cancel.is_set():
                    raise ProofTraceError("preempted") from None
                LOGGER.info("lean_proof_trace_language status=skipped language=ja")
        if renamed is not None:
            for document in documents.values():
                _restore(document, renamed)
                document["source"].update(text=lean_code, sha256=_sha256(lean_code))
        return documents

    def _run(
        self,
        arguments: list[str],
        environment: dict[str, str],
        cancel: threading.Event,
        deadline: float,
    ) -> str:
        remaining = deadline - time.monotonic()
        if cancel.is_set():
            raise ProofTraceError("preempted")
        if remaining <= 0:
            raise ProofTraceError("timeout")
        try:
            completed = _run_limited_process(
                [*self.command, *arguments],
                cwd=self.project_dir,
                environment=environment,
                timeout_seconds=remaining,
                output_limit_bytes=_MAX_OUTPUT_BYTES,
                cancel=cancel,
            )
        except (LeanCompileInterrupted, OSError):
            raise ProofTraceError("preempted" if cancel.is_set() else "failed") from None
        if cancel.is_set():
            raise ProofTraceError("preempted")
        if completed.timed_out:
            raise ProofTraceError("timeout")
        if completed.output_limited:
            raise ProofTraceError("output_too_large")
        if completed.returncode != 0:
            # The translator's messages quote the source and its own internals: never logged.
            raise ProofTraceError("failed")
        return completed.stdout


def _document(output: str, language: str, lean_code: str) -> dict[str, Any]:
    """One rendering, if it is about this source and within the API's limits."""
    try:
        value = json.loads(output)
        size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (ValueError, RecursionError):
        raise ProofTraceError("output_invalid") from None
    if size > MAX_DOCUMENT_BYTES:
        raise ProofTraceError("output_too_large")
    source = value.get("source") if isinstance(value, dict) else None
    if (
        not isinstance(source, dict)
        or value.get("schemaVersion") != TRACE_SCHEMA_VERSION
        or value.get("language") != language
        or source.get("text") != lean_code
        or source.get("sha256") != _sha256(lean_code)
    ):
        raise ProofTraceError("output_invalid")
    pending = [(value.get("steps"), 1)]
    steps = 0
    while pending:
        children, depth = pending.pop()
        if not isinstance(children, list) or (children and depth > _MAX_DEPTH):
            raise ProofTraceError("output_invalid")
        steps += len(children)
        if steps > _MAX_STEPS:
            raise ProofTraceError("output_too_large")
        for child in children:
            if not isinstance(child, dict):
                raise ProofTraceError("output_invalid")
            pending.append((child.get("children"), depth + 1))
    return cast(dict[str, Any], value)


def build_proof_trace_extractor(
    *, project_dir: Path, scratch_dir: Path, library_profile: str
) -> ProofTraceExtractor | None:
    """``None``, with a warning, when this image or profile cannot explain proofs."""
    profile = _TRANSLATOR_PROFILES.get(library_profile)
    wrapper = shutil.which(LEAN_WRAPPER)
    reason = (
        "translator_missing" if importlib.util.find_spec(TRANSLATOR_MODULE) is None
        else "wrapper_missing" if wrapper is None
        else "profile_unsupported" if profile is None
        else None
    )
    if reason is not None or wrapper is None or profile is None:
        LOGGER.warning("lean_proof_trace status=unavailable reason=%s", reason)
        return None
    return ProofTraceExtractor(
        project_dir=project_dir,
        scratch_dir=scratch_dir,
        translator_profile=profile,
        lean_wrapper=wrapper,
    )


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
