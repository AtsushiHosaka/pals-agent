"""Loads ``model_catalog.json``: role bindings, selectable models and price snapshot identities.

The data ships with the package, so changing it still needs a release. No rate lives here; the
API owns billing. Loading fails closed: a model that any role or caller can select must be a
reasoning model with a price snapshot.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "pals.agent-model-catalog.v1"
_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})


class ModelCatalogError(ValueError):
    """The packaged model catalog is inconsistent."""


@dataclass(frozen=True, slots=True)
class CatalogModel:
    price_snapshot: str
    reasoning: bool = False
    rejected_efforts: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class RoleBinding:
    role: str
    model: str
    reasoning_effort: str


@dataclass(frozen=True, slots=True)
class ModelCatalog:
    role_registry_revision: str
    provider: str
    models: Mapping[str, CatalogModel]
    release_model: str
    lean_generation_model: str
    roles: tuple[RoleBinding, ...]
    chat_intent_model: str
    semantic_assessment_model: str
    semantic_review_model: str
    semantic_reasoning_effort: str
    generation_models: tuple[str, ...]
    generation_efforts: tuple[str, ...]


def _require(condition: object, reason: str) -> None:
    if not condition:
        raise ModelCatalogError(reason)


def parse(document: Any) -> ModelCatalog:
    """Validate one catalog document; any missing, unknown or unpriced entry raises."""
    try:
        _require(
            set(document) == {
                "schema_version", "role_registry_revision", "provider", "models",
                "release_model", "lean_generation_model", "roles", "chat_intent_model",
                "recipe_semantic", "selectable_generation",
            },
            "unexpected catalog keys",
        )
        _require(document["schema_version"] == SCHEMA_VERSION, "unknown catalog schema")
        _require(document["provider"] == "openai", "unknown provider")
        models = {}
        for name, entry in document["models"].items():
            _require(
                set(entry) <= {"price_snapshot", "reasoning", "rejected_efforts"},
                f"unexpected model keys: {name}",
            )
            snapshot = entry.get("price_snapshot")
            _require(isinstance(snapshot, str) and snapshot, f"model has no price: {name}")
            rejected = frozenset(entry.get("rejected_efforts", ()))
            _require(rejected <= _EFFORTS, f"unknown effort: {name}")
            models[name] = CatalogModel(snapshot, entry.get("reasoning") is True, rejected)
        semantic = document["recipe_semantic"]
        generation = document["selectable_generation"]
        catalog = ModelCatalog(
            role_registry_revision=document["role_registry_revision"],
            provider=document["provider"],
            models=models,
            release_model=document["release_model"],
            lean_generation_model=document["lean_generation_model"],
            roles=tuple(RoleBinding(**row) for row in document["roles"]),
            chat_intent_model=document["chat_intent_model"],
            semantic_assessment_model=semantic["assessment_model"],
            semantic_review_model=semantic["review_model"],
            semantic_reasoning_effort=semantic["reasoning_effort"],
            generation_models=tuple(generation["models"]),
            generation_efforts=tuple(generation["reasoning_efforts"]),
        )
    except (AttributeError, KeyError, TypeError) as error:
        raise ModelCatalogError("malformed model catalog") from error
    selected: list[tuple[str, str | None]] = [
        (row.model, row.reasoning_effort) for row in catalog.roles
    ]
    selected += [
        (catalog.semantic_assessment_model, catalog.semantic_reasoning_effort),
        (catalog.semantic_review_model, catalog.semantic_reasoning_effort),
    ]
    selected += [(model, None) for model in (
        catalog.release_model, catalog.lean_generation_model, catalog.chat_intent_model,
        *catalog.generation_models,
    )]
    for model, effort in selected:
        bound = models.get(model)
        _require(bound is not None and bound.reasoning, f"model is not allowed: {model}")
        assert bound is not None
        _require(
            effort is None or (effort in _EFFORTS and effort not in bound.rejected_efforts),
            f"unsupported effort for {model}: {effort}",
        )
    names = [row.role for row in catalog.roles]
    _require(len(set(names)) == len(names), "duplicate role")
    _require(set(catalog.generation_efforts) <= _EFFORTS, "unknown effort")
    return catalog


CATALOG = parse(json.loads(Path(__file__).with_name("model_catalog.json").read_text("utf-8")))
