"""Shared skip condition for tests that run the pinned Lean toolchain through `lake`."""

from __future__ import annotations

import shutil

import pytest

# Only the toolchain's presence decides: where `lake` is installed the test runs unchanged,
# and nothing here weakens what it asserts (pals#565).
requires_lake = pytest.mark.skipif(
    shutil.which("lake") is None,
    reason="the pinned Lean toolchain (`lake` on PATH) is not installed",
)
