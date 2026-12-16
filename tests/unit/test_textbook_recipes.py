"""Contract checks for the textbook cards; Lean compilation is a separate run (verify.py)."""

import importlib.util
import json
import re
import sys
from pathlib import Path

TESTDATA = Path(__file__).resolve().parents[2] / "testdata"
ROOT = TESTDATA / "textbook-recipes-v1"
FIELDS = {
    "answer", "assumptions", "cites_library_result", "conclusion", "hard_negative", "id",
    "kind", "level", "outline", "proof", "quantifiers", "statement", "target", "topic",
}  # fmt: skip


def _publication():
    spec = importlib.util.spec_from_file_location("textbook_publication", ROOT / "publication.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_cards_are_complete_japanese_and_free_of_unproved_shortcuts():
    cards = _publication().load_cards()
    identifiers = [card["id"] for card in cards]
    assert len(identifiers) == len(set(identifiers)) > 3000
    for path in (ROOT / "cards").glob("*.jsonl"):
        for line in path.read_text().splitlines():
            assert json.loads(line)["id"].startswith(f"textbook.{path.stem}.")
    for card in cards:
        assert set(card) == FIELDS, card["id"]
        assert card["proof"].startswith("by"), card["id"]
        for field in ("statement", "answer"):
            assert re.search(r"[ぁ-んァ-ヶ一-龠]", card[field]), card["id"]
        source = card["target"] + card["proof"]
        banned = r"\b(?:sorry|sorryAx|admit|unsafe|native_decide)\b"
        assert not re.search(banned, source), card["id"]
        assert not re.search(r"^\s*axiom\s", source, re.M), card["id"]


def test_every_card_source_is_the_one_that_compiled():
    publication = _publication()
    record = json.loads((ROOT / "verified.json").read_bytes())
    current = {
        card["id"]: publication.shared.sha(
            publication.shared.materialize(publication.manifest(card))
        )
        for card in publication.load_cards()
    }
    # An edited or new card must be recompiled with verify.py before it is recorded.
    assert current == record


def test_no_card_repeats_another_corpus():
    identifiers, targets = set(), set()
    for name in ("requested-math-seeds-v1/publication", "basic-lemma-cards-v1/publication",
                 "recovered-recipes-v1/manifests"):  # fmt: skip
        for path in (TESTDATA / name).glob("*.json"):
            manifest = json.loads(path.read_bytes())
            identifiers.add(manifest["recipe_id"])
            targets.add(" ".join(manifest["target_source"].split()))
    cards = _publication().load_cards()
    assert not identifiers & {card["id"] for card in cards}
    assert not targets & {" ".join(card["target"].split()) for card in cards}
    assert len({" ".join(card["target"].split()) for card in cards}) == len(cards)


def test_stored_answer_splits_paragraphs_at_sentence_ends():
    answer = "第一段落である。\n第二段落で\n$x=1$\nである。\n\n第三段落である。\n"
    assert _publication().stored_answer({"answer": answer}) == (
        "第一段落である。\n\n第二段落で\n$x=1$\nである。\n\n第三段落である。"
    )
