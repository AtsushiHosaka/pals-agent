"""The model catalog keeps every binding and price identity as it was, and fails closed."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from pals_agent import chat_runtime, linked_chat, model_catalog, model_roles
from pals_agent.openai import OpenAIResponsesClient
from pals_agent.usage import PRICE_SNAPSHOTS

SELECTABLE = ("gpt-6-luna", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-5.6-terra")


def test_price_snapshot_identities_are_unchanged() -> None:
    assert list(PRICE_SNAPSHOTS.items()) == [
        ("text-embedding-3-small", "openai-text-embedding-3-small-standard-2026-09-30"),
        ("gpt-6-luna", "openai-gpt-6-luna-standard-upper-bound-2026-09-30"),
        ("gpt-6.1-sol", "openai-gpt-6.1-sol-standard-upper-bound-2026-10-07"),
        ("gpt-6.1-terra", "openai-gpt-6.1-terra-standard-upper-bound-2026-11-01"),
        ("gpt-5.6-terra", "openai-gpt-5.6-terra-standard-upper-bound-2026-09-30"),
        ("gpt-5.4-mini", "openai-gpt-5.4-mini-2026-09-29"),
        ("gpt-5.4-mini-2026-03-17", "openai-gpt-5.4-mini-2026-09-29"),
        ("gpt-5.4-nano", "openai-gpt-5.4-nano-2026-09-29"),
        ("gpt-5.4-nano-2026-03-17", "openai-gpt-5.4-nano-2026-09-29"),
    ]


def test_bindings_outside_the_role_table_are_unchanged() -> None:
    assert model_roles.RELEASE_MODEL == "gpt-6-luna"
    assert model_roles.LEAN_GENERATION_MODEL == model_roles.ESCALATION_MODEL == "gpt-6.1-terra"
    assert chat_runtime.INTENT_MODEL == "gpt-6.1-sol"
    assert model_roles.RECIPE_SEMANTIC_MODEL == "gpt-6-luna"
    assert model_roles.RECIPE_SEMANTIC_REVIEW_MODEL == "gpt-6.1-terra"
    assert model_roles.RECIPE_SEMANTIC_REASONING_EFFORT == "low"
    assert frozenset(SELECTABLE) == linked_chat.GENERATION_MODELS
    assert model_catalog.CATALOG.generation_efforts == ("low", "medium", "high")


@pytest.mark.parametrize("model", [*SELECTABLE, "gpt-5.4-mini", "gpt-6.2-sol"])
@pytest.mark.parametrize("effort", [None, "none", "high", "bogus"])
def test_request_reasoning_settings_are_unchanged(model: str, effort: str | None) -> None:
    client = OpenAIResponsesClient(api_key="test", reasoning_effort=effort)  # type: ignore[arg-type]

    def build() -> dict[str, Any]:
        return client._build_request(
            model=model, prompt="p", response_schema=None, images=(), store=None, annotate=False
        )[0]

    if model not in SELECTABLE:
        assert "reasoning" not in build() and "service_tier" not in build()
    elif effort == "bogus" or (model == "gpt-6.1-sol" and effort == "none"):
        with pytest.raises(ValueError, match="Unsupported reasoning effort"):
            build()
    else:
        default = "low" if model == "gpt-6-luna" else "medium"
        assert build()["reasoning"] == {"effort": effort or default}
        assert build()["service_tier"] == "default"


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-5.4-mini"])
def test_a_model_outside_the_selectable_list_is_refused(model: str) -> None:
    with pytest.raises(ValueError, match="invalid linked generation model"):
        linked_chat.validate_generation_settings({"generation_model": model})


def _document() -> dict[str, Any]:
    path = Path(model_catalog.__file__).with_name("model_catalog.json")
    value: dict[str, Any] = json.loads(path.read_text("utf-8"))
    return value


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["models"]["gpt-6-luna"].pop("price_snapshot"),
        lambda d: d["models"].pop("gpt-6.1-sol"),
        lambda d: d["roles"][0].update(model="gpt-6.2-sol"),
        lambda d: d["roles"][0].update(model="gpt-5.4-mini"),  # priced, not allowed
        lambda d: d["roles"][0].update(reasoning_effort="bogus"),
        lambda d: d["roles"].append(copy.deepcopy(d["roles"][0])),
        lambda d: d["selectable_generation"]["models"].append("gpt-6.2-sol"),
        lambda d: d.update(chat_intent_model="gpt-6.2-sol"),
        lambda d: d["recipe_semantic"].update(review_model="gpt-6.2-sol"),
        lambda d: d["recipe_semantic"].pop("reasoning_effort"),
        lambda d: d.update(schema_version="pals.agent-model-catalog.v2"),
        lambda d: d.update(unknown=1),
    ],
)
def test_an_inconsistent_catalog_does_not_load(mutate: Callable[[dict[str, Any]], object]) -> None:
    model_catalog.parse(_document())
    document = _document()
    mutate(document)
    with pytest.raises(model_catalog.ModelCatalogError):
        model_catalog.parse(document)
