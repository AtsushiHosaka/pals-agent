"""Static screening of cards and the deterministic choice of a first batch. No model, no Lean.

The checks read text only. They miss real gaps and reject sound answers, so a selected card
is only a candidate for mathematical review: nothing here reviews, admits or publishes it.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FIRST_BATCH = ROOT / "first-batch-ids.txt"
BATCH_SIZE = 150
BEGINNER_LEVELS = {"middle", "high", 1}
MINIMUM_ANSWER_CHARACTERS = 100
_SPEC = importlib.util.spec_from_file_location("screened_cards", ROOT / "publication.py")
publication = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(publication)

_MATH = re.compile(r"\$\$?([^$]+)\$\$?")
_GREEK = (
    "alpha|beta|gamma|delta|epsilon|varepsilon|zeta|eta|theta|kappa|lambda|mu|nu|xi|rho|sigma|tau|"
    "phi|varphi|chi|psi|omega|Gamma|Delta|Theta|Lambda|Xi|Sigma|Phi|Psi|Omega"
)
# Arguments that name something, and superscripts that mark complement or transpose.
_NAMED = re.compile(
    r"\\(?:text|textrm|mathrm|operatorname|mathbb|mathfrak|begin|end)\*?\s*\{[^{}]*\}"
    r"|\^\{?(?:c|\\top|\\mathsf\s*\{?T\}?)\}?"
)
# Usually constants or the differential, so an unintroduced one is not reported.
_CONSTANTS = {"d", "e", "i"}
_RELATION = re.compile(
    r"\\(?:in|subseteq|subset|colon|coloneqq|to|mapsto|leq|le|geq|ge|neq|ne|equiv)(?![A-Za-z])"
    r"|[=:<>]"
)
_BINDER = re.compile(
    r"(?:\\(?:sum|prod|lim|sup|inf|max|min|bigcup|bigcap|bigoplus)_\{?|\\(?:forall|exists)\s*)"
    rf"\s*(\\(?:{_GREEK})|[A-Za-z])"
)
# "整数$a$", "任意の$x$", "ある$y$"
_BEFORE = re.compile(r"(?:[一-龠々ァ-ヶー]|任意の|ある|各|すべての|全ての)\s*$")
# "$x$をとる", "$a,b$を実数とする", "$M=2n+1$とおく", "$x$に対し", "$m\times n$行列"
_AFTER = re.compile(
    r"^\s*(?:と[しすお書表]|について|に対し|が存在|行列|を[^。]*?(?:と[しすおる]|とり|定め|固定))"
)
_OMITTED = re.compile(r"概略|省略|略する|略す|証明しない|証明は与えない|引用して|既知と")


def symbols(math: str) -> set[str]:
    """Variable letters of one formula; names such as Hom or sin are not variables."""
    math = _NAMED.sub(" ", math)
    found = set(re.findall(rf"\\({_GREEK})(?![A-Za-z])", math))
    rest = re.sub(r"\\[A-Za-z]+", " ", math)
    for run in re.findall(r"[A-Za-z]+", rest):
        # A short run is a product (ab) and a capital run is a figure (ABC).
        if len(run) < 3 or run.isupper():
            found.update(run)
    return found - _CONSTANTS


def unintroduced_symbols(answer: str) -> set[str]:
    """Letters that no formula or phrase of the answer itself appears to introduce."""
    used: set[str] = set()
    introduced: set[str] = set()
    for match in _MATH.finditer(answer):
        math = match[1]
        used |= symbols(math)
        introduced |= {name.lstrip("\\") for name in _BINDER.findall(math)}
        introduced |= symbols(" ".join(re.findall(r"(?<![A-Za-z])d\s*([a-z])(?![a-z])", math)))
        relation = _RELATION.search(math)
        if relation:
            introduced |= symbols(math[: relation.start()])
        if _BEFORE.search(answer[: match.start()]) or _AFTER.search(answer[match.end() :]):
            introduced |= symbols(math)
    # A polynomial indeterminate is used without introduction.
    if "多項式" in answer:
        introduced.add("X")
    return used - introduced


def failures(card: dict) -> tuple[str, ...]:
    """Names of the checks this card fails, empty when it passes all of them."""
    failed = []
    if unintroduced_symbols(card["answer"]):
        failed.append("unintroduced_symbol")
    length = len("".join(card["answer"].split()))
    if length < MINIMUM_ANSWER_CHARACTERS or _OMITTED.search(card["answer"]):
        failed.append("outline_only")
    if card["level"] in BEGINNER_LEVELS and card["cites_library_result"]:
        failed.append("beginner_library_citation")
    return tuple(failed)


def select(cards: list[dict], size: int = BATCH_SIZE) -> list[str]:
    """Passing beginner cards first, taken in turn from each domain; then the other levels."""

    def key(card: dict) -> str:
        return hashlib.sha256(card["id"].encode()).hexdigest()

    chosen: list[str] = []
    for beginner in (True, False):
        domains: dict[str, list[dict]] = collections.defaultdict(list)
        for card in sorted(cards, key=key):
            if (card["level"] in BEGINNER_LEVELS) is beginner and not failures(card):
                domains[card["id"].split(".")[1]].append(card)
        queues = [domains[name] for name in sorted(domains)]
        while len(chosen) < size and any(queues):
            chosen += [queue.pop(0)["id"] for queue in queues if queue][: size - len(chosen)]
    return chosen


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="rewrite first-batch-ids.txt")
    args = parser.parse_args()
    cards = publication.load_cards()
    results = [failures(card) for card in cards]
    print("cards", len(cards), "passing", sum(not failed for failed in results))
    print(dict(collections.Counter(name for failed in results for name in failed)))
    if args.write:
        FIRST_BATCH.write_text("".join(f"{identifier}\n" for identifier in select(cards)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
