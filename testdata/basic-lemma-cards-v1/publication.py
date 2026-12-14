"""Prepare unsealed search candidates for this batch.

The closed manifest, receipt binding and entry format are those of requested-math-seeds-v1;
only the directory holding the corpus and manifests differs.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location(
    "requested_seed_publication", ROOT.parent / "requested-math-seeds-v1/publication.py"
)
shared = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(shared)
shared.ROOT = ROOT


if __name__ == "__main__":
    raise SystemExit(shared.main())
