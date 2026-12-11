"""A push of this repository must produce the check the release sign gate requires.

The gate (pals-infra, scripts/release_sign_gate.py: CI_WORKFLOW and CI_MINIMUM) reads `.github/workflows/application-regression.yml` at the release commit and waits
for a successful check run of each job under the name it derives from the file. A renamed job, a matrix, a computed name or a job skipped on a push
makes the release impossible to sign, and was first seen on the release day (2026-12-11). Changing these names needs the pals-infra change first.
"""
import re
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/application-regression.yml"
REQUIRED = "agent-regression"
SAME_REPOSITORY_ONLY = "github.event_name != 'pull_request' || github.event.pull_request.head.repo.id == github.event.repository.id"


def jobs(text: str) -> dict:
    """{job id: its name/if/strategy lines}, read the way the gate reads it: by indentation, without a YAML library."""
    found, job = {}, None
    for line in text.split("\njobs:\n", 1)[1].splitlines():
        if line and not line.startswith((" ", "#")):
            break
        if head := re.fullmatch(r"  ([A-Za-z0-9_-]+):\s*(#.*)?", line):
            job = found.setdefault(head[1], {})
        elif job is not None and (key := re.fullmatch(r"    (name|if|strategy):\s*(.*?)\s*", line)):
            job[key[1]] = key[2].strip("\"'")
    return found


def test_a_push_produces_the_checks_the_release_sign_gate_requires():
    text = WORKFLOW.read_text()
    assert re.search(r"^  push:\n    branches: \[[^\]]*\bmain\b", text, re.M), "a push to main must run this workflow"
    found = jobs(text)
    assert REQUIRED in found
    for job_id, job in found.items():
        assert "strategy" not in job, f"{job_id}: a matrix has no single check name"
        assert job.get("if", SAME_REPOSITORY_ONLY) == SAME_REPOSITORY_ONLY, f"{job_id}: a job skipped on a push blocks signing"
        name = job.get("name", job_id)
        if "${{" in name:
            assert job_id == REQUIRED and name.endswith(f"|| '{job_id}' }}}}"), f"{job_id}: the gate cannot derive this name"
        elif job_id == REQUIRED:
            assert name == job_id
