"""The static screen of textbook cards; passing it says nothing about mathematical correctness."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "testdata" / "textbook-recipes-v1"
SPEC = importlib.util.spec_from_file_location("textbook_screen", ROOT / "screen.py")
screen = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(screen)

PADDING = "両辺の差をとって展開すると平方の和になるので、値は0以上である。" * 4


def card(answer, level=3, cites=False):
    return {"answer": answer + PADDING, "level": level, "cites_library_result": cites}


@pytest.mark.parametrize(
    "answer",
    [
        "$a,b$を実数とする。$a+b=b+a$である。",
        "任意の$\\varepsilon>0$をとる。整数$n$で$1/n<\\varepsilon$となる。",
        "$M=2n+1$とおく。ただし$n$は自然数とする。$M$は奇数である。",
        "$\\sum_{k=1}^{3}k=6$であり、$\\int_0^1 x\\,dx=1/2$である。",
    ],
)
def test_introduced_symbols_pass(answer):
    assert screen.failures(card(answer)) == ()


def test_each_check_reports_its_own_failure():
    assert screen.failures(card("よって$a+b$は偶数である。")) == ("unintroduced_symbol",)
    assert screen.failures(card("以下は概略である。")) == ("outline_only",)
    assert screen.failures({**card(""), "answer": "明らかである。"}) == ("outline_only",)
    assert screen.failures(card("", level="high", cites=True)) == ("beginner_library_citation",)
    assert screen.failures(card("", level=3, cites=True)) == ()


def test_recorded_first_batch_is_what_the_screen_selects():
    cards = screen.publication.load_cards()
    recorded = screen.FIRST_BATCH.read_text().split()
    assert recorded == screen.select(cards)
    assert 100 <= len(set(recorded)) == len(recorded) <= 200
    by_id = {item["id"]: item for item in cards}
    assert all(screen.failures(by_id[identifier]) == () for identifier in recorded)
