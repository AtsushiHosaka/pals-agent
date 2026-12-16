"""Bounded local candidate ranking, never mathematical correspondence evidence.

Fresh full catalog statements and stored answers define the vocabulary. No topic
aliases, question patterns, model calls, cache or proof/answer changes are part of
retrieval. Answers name the method and the objects in words that a symbolic
statement often omits, so paraphrased questions can still reach their entry.
"""

from __future__ import annotations

import collections
import math
import re
import unicodedata
from typing import Any

K = 5

# Catalog text writes LaTeX where a question often types the symbol, or the reverse.
# fmt: off
_SYMBOLS = {
    "sqrt": "√", "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥", "neq": "≠", "ne": "≠",
    "pi": "π", "to": "→", "rightarrow": "→", "mapsto": "→", "infty": "∞", "sum": "Σ",
    "int": "∫", "in": "∈", "circ": "∘", "cdot": "·", "times": "×", "alpha": "α", "beta": "β",
    "varepsilon": "ε", "epsilon": "ε", "delta": "δ", "theta": "θ", "lambda": "λ",
    "forall": "∀", "exists": "∃", "cdots": "…", "ldots": "…", "dots": "…", "quad": " ",
    "qquad": " ", "mathbb": "", "mathrm": "", "mathcal": "", "mathbf": "", "text": "",
    "textrm": "", "left": "", "right": "", "operatorname": "", "displaystyle": "",
}
# fmt: on


_LETTERS = "a-zぁ-んァ-ヶー一-龠々"


def _normalize(text: str) -> str:
    # NFKC turns a superscript two into a plain digit, so spell the power out first.
    text = unicodedata.normalize("NFKC", text.replace("²", "^2"))
    text = re.sub(r"\\[dt]?frac\{([^{}]*)\}\{([^{}]*)\}", r"(\1)/\2", text)
    text = re.sub(r"\\([A-Za-z]+)", lambda m: _SYMBOLS.get(m[1], m[1]), text)
    text = re.sub(r"\\[,;!:{}]|[${}]", "", text)
    text = " ".join(text.casefold().split())
    # Drop spaces inside formulas only; one next to a Latin or Japanese letter separates words.
    return re.sub(rf"(?<![{_LETTERS}]) (?![{_LETTERS}])", "", text)


def _features(text: str) -> collections.Counter[str]:
    return collections.Counter(
        text[i : i + n] for n in (2, 3, 4) for i in range(max(0, len(text) - n + 1))
    )


def _ranked_text(row: dict[str, Any]) -> str:
    return _normalize(f"{row['statement']}\n{row.get('answer', '')}")


def _norm(vector: dict[str, float]) -> float:
    return math.sqrt(math.fsum(value * value for value in vector.values()))


def rank(rows: list[dict[str, Any]], original_question: str) -> tuple[str, ...]:
    """Return up to five entry pins from already validated complete catalog rows.

    Normalization affects ranking only: reviewers receive the untouched original
    question, all selected mathematical fields, Lean source and stored answer.
    """
    if not 1 <= len(rows) <= 32:
        raise ValueError("local_retrieval_count_invalid")
    ordered = sorted(rows, key=lambda row: row["entry_sha256"])
    pins = [row["entry_sha256"] for row in ordered]
    if len(set(pins)) != len(pins):
        raise ValueError("local_retrieval_duplicate_entry")
    for row in ordered:
        pin = row["entry_sha256"]
        if (
            not isinstance(pin, str)
            or len(pin) != 64
            or any(c not in "0123456789abcdef" for c in pin)
            or not isinstance(row["statement"], str)
            or not row["statement"].strip()
            or len(row["statement"].encode()) > 80000
        ):
            raise ValueError("local_retrieval_input_invalid")
    if (
        not isinstance(original_question, str)
        or not original_question.strip()
        or len(original_question.encode()) > 20000
    ):
        raise ValueError("local_retrieval_query_invalid")
    counts = [_features(_ranked_text(row)) for row in ordered]
    frequency = collections.Counter(term for count in counts for term in count)
    idf = {term: math.log((len(rows) + 1) / (count + 1)) + 1 for term, count in frequency.items()}
    vectors = [{term: count * idf[term] for term, count in row.items()} for row in counts]
    norms = [_norm(vector) for vector in vectors]
    # Single-character statements are valid catalog text but have no 2–4-grams.
    # They receive zero scores and the same deterministic entry-hash tie break.
    query_counts = _features(_normalize(original_question))
    query = {term: count * idf[term] for term, count in query_counts.items() if term in idf}
    query_norm = _norm(query)
    scores = []
    for pin, vector, norm in zip(pins, vectors, norms, strict=True):
        score = (
            math.fsum(value * vector.get(term, 0) for term, value in query.items())
            / (query_norm * norm)
            if query_norm and norm
            else 0.0
        )
        if not math.isfinite(score):
            raise ValueError("local_retrieval_score_invalid")
        scores.append((pin, score))
    scores.sort(key=lambda row: (-row[1], row[0]))
    return tuple(pin for pin, _ in scores[: min(K, len(rows))])
