import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from pals_agent.figure_calls import validate_figure_call

ROOT = Path(__file__).parents[2] / "testdata/catalog-figures-v1"
GENERATED = json.loads((ROOT / "recipe-figures-v1.json").read_text())
# pals-api pins the same digest on app/domain/recipe_figures_v1.json.
REGISTRY_SHA256 = "03a3386e1ba624dd376b32cfc5e2a3995dc8c650a2f8a235b87d03fe14a2ae45"


def test_generated_catalog_is_closed_and_unique():
    assert GENERATED["schema_version"] == "pals.recipe-figures.v1"
    keys = [(row["recipe_id"], row["answer_sha256"]) for row in GENERATED["figures"]]
    assert keys and len(keys) == len(set(keys))
    for row in GENERATED["figures"]:
        validate_figure_call(row["visualization"])


def test_generated_catalog_matches_its_source():
    yaml = pytest.importorskip("yaml")
    source = yaml.safe_load((ROOT / "figures.yaml").read_text())["figures"]
    assert {row["recipe_id"]: row["visualization"] for row in GENERATED["figures"]} == source


def test_generated_catalog_binds_the_stored_answers_of_the_cards():
    pytest.importorskip("yaml")
    spec = importlib.util.spec_from_file_location("figure_build", ROOT / "build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    assert build.build() == GENERATED


def test_generated_catalog_is_the_file_the_api_ships():
    data = (ROOT / "recipe-figures-v1.json").read_bytes()
    assert hashlib.sha256(data).hexdigest() == REGISTRY_SHA256
