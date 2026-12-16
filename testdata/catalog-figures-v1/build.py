"""Bind figures.yaml to the exact answer bytes of its cards and write recipe-figures-v1.json.

Usage: build.py. Copy the result to pals-api `app/domain/recipe_figures_v1.json`.
A figure that names a point its answer does not mention is rejected here, before review.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import yaml

from pals_agent.figure_calls import figure_labels, labels_occur_in, validate_figure_call

HERE = Path(__file__).parent
SCHEMA_VERSION = "pals.recipe-figures.v1"
_SPEC = importlib.util.spec_from_file_location(
    "textbook_publication", HERE.parent / "textbook-recipes-v1/publication.py"
)
publication = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(publication)


def build() -> dict:
    cards = {card["id"]: card for card in publication.load_cards()}
    source = yaml.safe_load((HERE / "figures.yaml").read_text())
    rows = []
    for recipe_id, call in sorted(source["figures"].items()):
        validate_figure_call(call)
        answer = publication.stored_answer(cards[recipe_id])
        if not labels_occur_in(call, answer):
            missing = sorted(figure_labels(call))
            raise ValueError(f"{recipe_id}: a label of {missing} is not in the stored answer")
        rows.append({
            "recipe_id": recipe_id,
            "answer_sha256": hashlib.sha256(answer.encode("utf-8")).hexdigest(),
            "visualization": call,
        })
    return {"schema_version": SCHEMA_VERSION, "figures": rows}


if __name__ == "__main__":
    document = build()
    target = HERE / "recipe-figures-v1.json"
    target.write_text(json.dumps(document, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    print(f"{len(document['figures'])} figures")
