"""Recognition of the x² continuity request and of a sufficient epsilon-delta argument for it.

Moved without change from ``pals_agent/explanations.py`` (pals#493); ``pals_agent.explanations``
re-exports every name.
"""

from __future__ import annotations

import re

from pals_agent.lean_target import extract_single_target_declaration, matches_x_squared_continuity

# A request that names another property of x² (derivative, uniform continuity, ...).
_OTHER_PROPERTY_PATTERN = re.compile(r"導関数|微分|一様|derivative|differentiab|uniform")
# Wording that adds a second function, a sum or another proposition to the request.
_NOT_ONLY_X_SQUARED_PATTERN = re.compile(
    r"x\^(?!2(?![0-9]))|x\^\{(?!2\})|[³⁴⁵⁶⁷⁸⁹]"  # another power
    r"|x(?:\^2|²)[+\-−*/×÷]|[+\-−*/×÷]x(?:\^2|²)"  # x² combined with something
    r"|\(x[+\-−]"  # (x-1)^2 and the like
    r"|sin|cos|exp|log|sqrt|√"  # other functions
)


def _asks_about_x_squared_continuity(theorem_statement: str) -> bool:
    """The request mentions both x² and continuity (it may also name another property)."""
    compact = re.sub(r"\s+", "", theorem_statement).lower()
    return "連続" in compact and ("x²" in compact or "x^2" in compact)


def _names_another_property(theorem_statement: str) -> bool:
    return _OTHER_PROPERTY_PATTERN.search(re.sub(r"\s+", "", theorem_statement).lower()) is not None


# Kept for explanation_v2 (flag off by default). The production line gates x² epsilon-delta in the
# output reviewer instead, so the parse path no longer calls this.
def _has_x_squared_epsilon_delta(text: str) -> bool:
    compact = (
        re.sub(r"\s+", "", text)
        .replace("\\varepsilon", "ε")
        .replace("\\epsilon", "ε")
        .replace("\\delta", "δ")
        .replace("\\lvert", "|")
        .replace("\\rvert", "|")
        .replace("\\vert", "|")
        .replace("\\cdot", "*")
        .replace("\\times", "*")
        .replace("≤", "<=")
        .replace("\\{", "(")
        .replace("\\}", ")")
        .replace("\\min", "min")
        .replace("²", "^2")
    )
    compact = re.sub(r"\\(?:left|right|quad|qquad|[,;:!])", "", compact)
    compact = re.sub(r"\\leq?(?![A-Za-z])", "<=", compact)
    compact = re.sub(r"\\lt(?![A-Za-z])", "<", compact)
    compact = re.sub(r"\\frac\{ε\}\{([^{}]*)\}", r"ε/(\1)", compact)
    compact = compact.replace("{", "").replace("}", "")
    construction = re.search(r"δ(?::=|=)(?P<choice>[^$。、；;]{1,200})", compact)
    has_delta_construction = construction is not None and "ε" in construction.group("choice")
    has_sufficient_delta_choice = (
        construction is not None
        and _is_sufficient_x_squared_delta_choice(construction.group("choice"))
    )
    has_positive_delta = (
        "δ>0" in compact
        or "0<δ" in compact
        or (construction is not None and re.search(r">0", construction.group("choice")) is not None)
        # "δ=min(...) は正です" / "positive": the same fact stated in words after the choice.
        or re.search(r"δ[^。]{0,200}?(?:は正(?![しと])|正の数|正である|positive)", compact) is not None
    )
    factorization = re.search(
        (
            r"\|x\^2-a\^2\|="
            r"(?:\|x-a\|\*?\|x\+a\||\|x\+a\|\*?\|x-a\|)"
        ),
        compact,
    )
    neighborhood_position = compact.find("|x-a|<δ")
    applies_delta_neighborhood = (
        factorization is not None and 0 <= neighborhood_position < factorization.start()
    )
    # The final bound is a statement about |x²-a²|, either "|x²-a²|<ε" or a chain such as
    # "|x²-a²|≤|x-a|(2|a|+1)<ε/(2|a|+1)(2|a|+1)=ε" that ends at ε. It sits in its own $...$
    # span, so each span after the factorization is searched on its own; a bound that is
    # still divided by something ("<ε/(...)") is not the final bound.
    applies_epsilon_bound = factorization is not None and any(
        re.search(
            r"\|(?:x\^2-a\^2|a\^2-x\^2|f\(x\)-f\(a\)|f\(a\)-f\(x\))\|[^$]*?(?:<=?|=)ε(?![/(A-Za-z0-9*^\\])",
            span,
        )
        is not None
        for span in compact[factorization.end() :].split("$")
    )
    return (
        has_delta_construction
        and has_sufficient_delta_choice
        and has_positive_delta
        and applies_delta_neighborhood
        and applies_epsilon_bound
        and re.search(
            r"(?:連続|continuous|continuity)",
            compact[factorization.end() if factorization is not None else 0 :],
            re.IGNORECASE,
        )
        is not None
    )


def _is_sufficient_x_squared_delta_choice(choice: str) -> bool:
    denominator = (
        r"(?:"
        r"(?P<a_coefficient_first>\d+)\*?\|a\|\+(?P<constant_last>\d+)"
        r"|"
        r"(?P<constant_first>\d+)\+(?P<a_coefficient_last>\d+)\*?\|a\|"
        r"|"
        r"(?P<outer_factor>\d+)\*?\(\|a\|\+(?P<inner_constant>\d+)\)"
        r")"
    )
    direct = re.fullmatch(
        rf"min\(1,ε/\({denominator}\)\)(?:>0)?",
        choice,
    )
    fraction = re.fullmatch(
        rf"min\(1,\\fracε{denominator}\)(?:>0)?",
        choice,
    )
    matched = direct if direct is not None else fraction
    if matched is None:
        return False
    outer_factor = matched.group("outer_factor")
    if outer_factor is not None:
        factor = int(outer_factor)
        return factor >= 2 and factor * int(matched.group("inner_constant")) >= 1
    a_coefficient = matched.group("a_coefficient_first") or matched.group("a_coefficient_last")
    constant = matched.group("constant_last") or matched.group("constant_first")
    return int(a_coefficient) >= 2 and int(constant) >= 1


def _is_x_squared_continuity(theorem_statement: str) -> bool:
    """Conservative wording check: the request asks only for the continuity of x².

    Used when the Lean target cannot be read as one declaration (for example a helper lemma
    plus the main theorem). It is deliberately biased towards False: wrongly requiring an
    epsilon-delta proof makes a correct explanation of another claim fail review, while
    missing the requirement only leaves the general review in force. It is False when the
    request names another property (derivative, uniform continuity), another power or
    function, an expression combined with x², or says 連続 more than once (several claims).
    """
    compact = re.sub(r"\s+", "", theorem_statement).lower()
    return (
        _asks_about_x_squared_continuity(theorem_statement)
        and not _names_another_property(theorem_statement)
        and _NOT_ONLY_X_SQUARED_PATTERN.search(compact) is None
        and compact.count("連続") == 1
    )


def _requires_epsilon_delta(theorem_statement: str, lean_code: str) -> bool:
    """Whether the explanation must be an epsilon-delta proof of the continuity of x².

    The verified Lean statement decides when it can be read: `Continuous (fun x : ℝ => x ^ 2)`
    is recognised whatever language or notation the learner used. The wording of the learner's
    request is consulted only when the artifact has no single readable target.
    """
    target = extract_single_target_declaration(lean_code)
    if target is not None:
        return matches_x_squared_continuity(target.proposition)
    return _is_x_squared_continuity(theorem_statement)
