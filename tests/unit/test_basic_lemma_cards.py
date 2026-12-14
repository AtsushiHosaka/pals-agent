"""Contract checks for the basic lemma cards; Lean compilation is a separate run (verify.py)."""

import importlib.util
import json
import re
from pathlib import Path

import rfc8785

from pals_agent.breadth_evaluation import load_corpus
from pals_agent.lean_target import extract_single_target_declaration

ROOT = Path(__file__).resolve().parents[2] / "testdata/basic-lemma-cards-v1"

# Library results that state the card's own claim. A beginner card must not cite them.
CITES_THE_RESULT = re.compile(
    r"sum_range_id|sum_range_pow|sum_range_sq|sum_range_cube|geom_sum|one_add_mul_le_pow|"
    r"irrational_sqrt|irrational_nrt|exists_infinite_primes|tendsto_(one|const)_div|"
    r"tendsto_inv|geom_mean_le_arith_mean|add_sq_le|two_mul_le_add"
)


def _publication():
    spec = importlib.util.spec_from_file_location("basic_publication", ROOT / "publication.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.shared


def test_manifests_bind_the_compiled_theorem_files():
    publication = _publication()
    corpus = load_corpus(ROOT / "corpus.json")
    assert len(corpus.cases) == 10
    paths = sorted((ROOT / "publication").glob("*.json"))
    assert [path.stem for path in paths] == sorted(case.identifier for case in corpus.cases)
    for case in corpus.cases:
        path = ROOT / "publication" / (case.identifier + ".json")
        manifest = publication.read_object(path)
        assert path.read_bytes() == rfc8785.dumps(manifest)
        assert manifest["toolchain"] == publication.EXPECTED_TOOLCHAIN
        source = publication.materialize(manifest).decode()
        declaration = extract_single_target_declaration(source)
        assert declaration is not None and declaration.proposition == manifest["target_source"]
        assert case.source == (
            f"import Mathlib\n\ntheorem {case.theorem_name} : "
            f"{manifest['target_source']} := {manifest['proof_body']}\n"
        )
        assert not re.search(r"\b(?:sorry|sorryAx|admit|axiom|unsafe)\b", source)
        assert not CITES_THE_RESULT.search(manifest["proof_body"])


def test_japanese_answers_and_unpublished_lifecycle():
    for row in json.loads((ROOT / "corpus.json").read_bytes())["cases"]:
        assert row["question"] == row["statement"]
        for field in ("question", "answer"):
            assert re.search(r"[ぁ-んァ-ヶ一-龠]", row[field])
            assert not re.search(r"\\\\[A-Za-z]", row[field])
        assert row["lifecycle"]["authored"]
        assert not any(value for key, value in row["lifecycle"].items() if key != "authored")
