"""pals-agent#141: an unexpected error keeps the process alive; every kept receipt has a label."""

from __future__ import annotations

import ast
import logging
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from pals_agent.worker import SqsProofWorker
from tests.unit.test_worker_lanes import Queue, settings

_PACKAGE = Path(__file__).resolve().parents[2] / "pals_agent"
_STAGE_FILES = [
    _PACKAGE / "_worker" / f"{name}.py"
    for name in ("proof_jobs", "fetch_stage", "generate_stage", "review_stage", "finalize_stage")
]


def test_unexpected_error_keeps_the_receipt_and_the_process(monkeypatch, caplog):
    def get_proof_job(proof_job_id):
        raise RuntimeError("learner text must not be logged")

    queue = Queue(str(uuid4()), attributes={"source": {"StringValue": "test"}})
    monkeypatch.setattr("pals_agent.worker.boto3.client", lambda *a, **kw: queue)
    worker = SqsProofWorker(
        settings=settings(), api_client=SimpleNamespace(get_proof_job=get_proof_job),
        pipeline=None, explainer=None, lane="proof",
    )

    with caplog.at_level(logging.WARNING, logger="pals_agent.worker"):
        assert worker.run_once() is True
        assert worker.run_once() is True

    assert queue.deleted == [] and queue.visibility == []
    assert "worker_delivery_unexpected_error kind=proof error=RuntimeError" in caplog.text
    assert "worker_delivery_unacked reason=unexpected_error" in caplog.text
    assert "learner text" not in caplog.text


def test_every_kept_receipt_exit_of_a_proof_delivery_has_its_own_label():
    trees = [ast.parse(path.read_text(encoding="utf-8")) for path in _STAGE_FILES]
    facade = ast.parse((_PACKAGE / "worker.py").read_text(encoding="utf-8"))
    trees += [
        node for node in ast.walk(facade)
        if isinstance(node, ast.FunctionDef) and node.name == "_process_proof_job"
    ]
    nodes = [node for tree in trees for node in ast.walk(tree)]

    bare = [
        node.lineno for node in nodes
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Constant)
        and node.value.value is False
    ]
    labels = [
        node.args[0].value for node in nodes
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_unacked"
    ]

    assert bare == []
    assert len(labels) == len(set(labels)) >= 36
