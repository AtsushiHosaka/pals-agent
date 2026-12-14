"""Turn selected cards into the closed authoring manifests of requested-math-seeds-v1.

The cards are stored one per line in cards/<domain>.jsonl. Nothing here reviews, admits,
signs or publishes a card.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path

import rfc8785

ROOT = Path(__file__).resolve().parent
AUTHOR = "pals.principal.v1/claude/textbook-catalog-20261102"
_SPEC = importlib.util.spec_from_file_location(
    "requested_seed_publication", ROOT.parent / "requested-math-seeds-v1/publication.py"
)
shared = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(shared)


def load_cards() -> list[dict]:
    return [
        json.loads(line)
        for path in sorted((ROOT / "cards").glob("*.jsonl"))
        for line in path.read_text().splitlines()
    ]


def manifest(card: dict) -> dict:
    return {
        "author_profile": {
            "schema_version": "pals.recipe-author-profile.v1",
            "source_author_principal": AUTHOR,
        },
        "environment": {"namespace": None, "opens": []},
        "imports": ["Mathlib"],
        "kind": "exact_target_proof",
        "proof_body": card["proof"],
        "recipe_id": card["id"],
        "revision": 1,
        "schema_version": "pals.recipe-authoring-manifest.v1",
        "source_author_principal": AUTHOR,
        "target_source": card["target"],
        "toolchain": shared.EXPECTED_TOOLCHAIN,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    cards = {card["id"]: card for card in load_cards()}
    args.output.mkdir(parents=True, exist_ok=True)
    for identifier in args.ids:
        data = rfc8785.dumps(manifest(cards[identifier]))
        (args.output / f"{identifier}.json").write_bytes(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
