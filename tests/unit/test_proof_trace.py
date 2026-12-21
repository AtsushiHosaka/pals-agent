"""Proof explanations in the verifier, against a stand-in for the private translator CLI."""

from __future__ import annotations

import hashlib
import io
import logging
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from pals_agent.lean_verifier.http_runtime import _proof_trace_enabled
from pals_agent.lean_verifier.proof_trace import (
    ExtractionGate,
    ProofTraceError,
    ProofTraceExtractor,
    _name_example,
    _restore,
    build_proof_trace_extractor,
    qualified_theorem_name,
)
from pals_agent.lean_verifier.proof_trace_lean import forward, lean_arguments

_SOURCE = "namespace Demo\ntheorem t : True := trivial\nend Demo\n"

# A stand-in for the CLI's documented options; ``mode`` beside it picks a behaviour.
_FAKE_CLI = r'''
import hashlib, json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
mode = (Path(__file__).parent / "mode").read_text()
option = lambda name: args[args.index(name) + 1]
language = option("--language")
if "--from-raw" in args:
    if mode == "no_ja":
        sys.exit(1)
    text = json.loads(Path(option("--from-raw")).read_text())["text"]
else:
    text = Path(args[0]).read_text()
    (Path(__file__).parent / "seen").write_text(json.dumps(
        {"theorem": args[1], "environment": sorted(os.environ), "options": args[2:]}))
    Path(option("--raw-output")).write_text(json.dumps({"text": text}))
if mode == "hang":
    (Path(__file__).parent / "pid").write_text(str(os.getpid()))
    time.sleep(60)
if mode == "fail":
    print("secret translator detail", file=sys.stderr)
    sys.exit(1)
if mode == "flood":
    sys.stdout.write("x" * (9 * 1024 * 1024))
    sys.exit(0)
if mode == "forged":
    text += "-- forged"
step = {"id": "s1", "children": []}
if mode == "deep":
    for _ in range(40):
        step = {"id": "s", "children": [step]}
print(json.dumps({
    "schemaVersion": "pals.proof-trace.v1", "language": language, "steps": [step],
    "source": {"text": text, "sha256": hashlib.sha256(text.encode()).hexdigest()},
}))
'''


def _extractor(root: Path, mode: str, *, timeout_seconds: float = 20) -> ProofTraceExtractor:
    (root / "fake.py").write_text(_FAKE_CLI)
    (root / "mode").write_text(mode)
    (root / "scratch").mkdir(exist_ok=True)
    return ProofTraceExtractor(
        project_dir=root,
        scratch_dir=root / "scratch",
        translator_profile="mathlib-4.32",
        lean_wrapper="/opt/wrapper",
        lean_binary=sys.executable,
        command=(sys.executable, str(root / "fake.py")),
        timeout_seconds=timeout_seconds,
    )


@pytest.mark.parametrize(
    ("source", "name"),
    [
        (_SOURCE, "Demo.t"),
        ("theorem t : True := trivial", "t"),
        ("lemma a : True := trivial\ntheorem b : True := a", "b"),
        ("namespace A\nsection\nend\ntheorem t : True := trivial\nend A", "A.t"),
        ("namespace A\nend A\ntheorem t : True := trivial", "t"),
        ("namespace A\ntheorem _root_.t : True := trivial", "t"),
        ("-- theorem no : False\ntheorem yes.{u} : True := trivial", "yes"),
        ("example : True := trivial", None),  # named in the translator's copy only
    ],
)
def test_the_requested_theorem_is_the_last_one_with_its_namespaces(
    source: str, name: str | None
) -> None:
    assert qualified_theorem_name(source) == name


def test_both_languages_come_from_one_lean_run_with_no_inherited_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PALS_VERIFIER_CA_CERTIFICATE_SECRET_ARN", "not-for-lean")

    documents = _extractor(tmp_path, "ok").extract(_SOURCE, threading.Event())

    assert [documents[language]["language"] for language in ("en", "ja")] == ["en", "ja"]
    seen = (tmp_path / "seen").read_text()
    assert '"theorem": "Demo.t"' in seen and "/opt/wrapper" in seen
    assert "SECRET" not in seen
    assert list((tmp_path / "scratch").iterdir()) == []


@pytest.mark.parametrize(
    ("source", "name"),
    [
        ("example : True := trivial", "pals_example"),
        ("-- é example\nnamespace A\nnoncomputable example : True := trivial\nend A",
         "A.pals_example"),
        ("lemma a : True := trivial\nexample : True := a", "pals_example"),
        ("theorem pals_example : True := trivial\nexample : True := trivial", "pals_example_1"),
    ],
)
def test_a_final_example_is_named_in_the_copy_and_the_result_describes_the_source(
    tmp_path: Path, source: str, name: str
) -> None:
    documents = _extractor(tmp_path, "ok").extract(source, threading.Event())

    assert f'"theorem": "{name}"' in (tmp_path / "seen").read_text()
    for document in documents.values():
        assert document["source"]["text"] == source
        assert document["source"]["sha256"] == hashlib.sha256(source.encode()).hexdigest()


def test_byte_offsets_point_back_into_the_verified_source() -> None:
    source = "-- é\nexample : True := by\n  trivial\n"
    renamed = _name_example(source)
    assert renamed is not None
    copy = renamed.text.encode()
    step = {"sourceSpan": {"startByte": copy.index(b"trivial"), "endByte": len(copy)}}
    _restore([step], renamed)
    span = step["sourceSpan"]
    assert source.encode()[span["startByte"]:span["endByte"]] == b"trivial\n"
    assert _name_example("example : True := trivial\ntheorem t : True := trivial") is None


def test_a_missing_second_language_keeps_the_first(tmp_path: Path) -> None:
    assert list(_extractor(tmp_path, "no_ja").extract(_SOURCE, threading.Event())) == ["en"]


@pytest.mark.parametrize(
    ("mode", "status"),
    [
        ("fail", "failed"),
        ("flood", "output_too_large"),
        ("forged", "output_invalid"),
        ("deep", "output_invalid"),
        ("hang", "timeout"),
    ],
)
def test_a_bad_extraction_is_a_closed_status_and_logs_no_output(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, mode: str, status: str
) -> None:
    extractor = _extractor(tmp_path, mode, timeout_seconds=1.5 if mode == "hang" else 20)

    with caplog.at_level(logging.INFO), pytest.raises(ProofTraceError) as raised:
        extractor.extract(_SOURCE, threading.Event())

    assert raised.value.status == status
    assert f"lean_proof_trace status={status}" in caplog.text
    assert "secret translator detail" not in caplog.text
    assert list((tmp_path / "scratch").iterdir()) == []


def test_a_compile_kills_the_running_extraction_before_it_starts(tmp_path: Path) -> None:
    extractor, gate, statuses = _extractor(tmp_path, "hang"), ExtractionGate(), []

    def extract() -> None:
        with gate.extraction() as cancel:
            assert cancel is not None
            try:
                extractor.extract(_SOURCE, cancel)
            except ProofTraceError as error:
                statuses.append(error.status)

    thread = threading.Thread(target=extract)
    thread.start()
    deadline = time.monotonic() + 10
    while not (tmp_path / "pid").exists() and time.monotonic() < deadline:
        time.sleep(0.01)

    started = time.monotonic()
    with gate.compile():
        assert time.monotonic() - started < 5
        assert list((tmp_path / "scratch").iterdir()) == []
        with gate.extraction() as refused:
            assert refused is None
    thread.join(timeout=5)

    assert statuses == ["preempted"]
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


def test_only_one_extraction_runs_at_a_time() -> None:
    gate = ExtractionGate()
    with gate.extraction() as first:
        assert first is not None
        with gate.extraction() as second:
            assert second is None
    with gate.extraction() as third:
        assert third is not None


def test_only_sources_verified_here_are_remembered(tmp_path: Path) -> None:
    extractor = _extractor(tmp_path, "ok")
    assert not extractor.was_verified(_SOURCE)
    extractor.remember_verified(_SOURCE)
    assert extractor.was_verified(_SOURCE)


def test_an_image_without_the_translator_has_no_extractor(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    built = build_proof_trace_extractor(
        project_dir=tmp_path, scratch_dir=tmp_path, library_profile="mathlib"
    )

    assert built is None
    assert "status=unavailable reason=translator_missing" in caplog.text


@pytest.mark.parametrize(("value", "enabled"), [(None, False), ("false", False), ("true", True)])
def test_the_flag_is_strict_and_off_by_default(
    monkeypatch: pytest.MonkeyPatch, value: str | None, enabled: bool
) -> None:
    if value is None:
        monkeypatch.delenv("PALS_VERIFIER_PROOF_TRACE_ENABLED", raising=False)
    else:
        monkeypatch.setenv("PALS_VERIFIER_PROOF_TRACE_ENABLED", value)
    assert _proof_trace_enabled() is enabled
    monkeypatch.setenv("PALS_VERIFIER_PROOF_TRACE_ENABLED", "1")
    with pytest.raises(ValueError, match="must be true or false"):
        _proof_trace_enabled()


def test_the_wrapper_runs_a_copy_of_the_script_from_the_request_directory(tmp_path: Path) -> None:
    script = tmp_path / "installed.lean"
    script.write_text("-- extractor")
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    arguments = lean_arguments(["--run", str(script), "Main.lean", "t"], scratch)

    assert arguments == ["--threads=1", "--run", str(scratch / "Extractor.lean"), "Main.lean", "t"]
    assert (scratch / "Extractor.lean").read_text() == "-- extractor"
    assert lean_arguments(["--print-prefix"], scratch) == ["--print-prefix"]


def test_the_wrapper_passes_on_no_more_output_than_its_limits() -> None:
    def run(program: str) -> tuple[int, bytes, bytes]:
        out, err = io.BytesIO(), io.BytesIO()
        code = forward(
            [sys.executable, "-c", program], out, err, stdout_limit=10, stderr_limit=4
        )
        return code, out.getvalue(), err.getvalue()

    assert run("import sys; print('ok', end=''); sys.stderr.write('warning')") == (
        0, b"ok", b"warn"
    )
    assert run("import sys\nwhile True: sys.stdout.write('x' * 4096)") == (1, b"x" * 10, b"")
    assert run("raise SystemExit(3)")[0] == 3
