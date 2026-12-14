"""A catalog above the 32-entry snapshot bound is reused through the API-ranked window."""

import copy
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta

import pytest

from pals_agent.chat_runtime import ChatRuntime
from pals_agent.http_transport import HttpResponse
from pals_agent.openai import OpenAIResponsesClient
from pals_agent.proof_request_worker import ProofRequestProcessor
from pals_agent.proof_reuse import ProofReuseRuntime
from pals_agent.recipe_semantic import SemanticReuseError, attempt
from pals_agent.recipe_semantic_contract import digest
from tests.unit.test_proof_request_worker import ApiBoundary
from tests.unit.test_proof_reuse import CatalogBoundary
from tests.unit.test_recipe_semantic import Provider, inputs


def overflow(batch):
    return dict(
        batch,
        complete=False,
        truncated=True,
        reason="count_limit",
        total_count=None,
        recipes=[],
        batch_sha256=None,
    )


def window_of(batch, *, catalog_count=40):
    """Five distinct entries in rank order, the matching one last and not in hash order."""
    rows = []
    for index in range(4):
        row = copy.deepcopy(batch["recipes"][0])
        row["recipe_id"] = f"other-{index}"
        row["entry_sha256"] = hashlib.sha256(row["recipe_id"].encode()).hexdigest()
        rows.append(row)
    rows.append(copy.deepcopy(batch["recipes"][0]))
    window = {
        key: value
        for key, value in batch.items()
        if key not in {"truncated", "total_count", "recipes"}
    }
    window.update(
        schema_version="pals.recipe-catalog-window.v1",
        complete=True,
        reason=None,
        catalog_count=catalog_count,
        catalog_sha256="a" * 64,
        retrieval_profile="pals.recipe-retrieval.char-ngram-bm25.v1",
        recipes=rows,
    )
    return seal(window)


def seal(window):
    window["batch_sha256"] = digest(
        {
            "schema_version": "pals.recipe-catalog-window-content.v1",
            **{
                key: window[key]
                for key in (
                    "output_language",
                    "toolchain_sha256",
                    "catalog_count",
                    "catalog_sha256",
                    "retrieval_profile",
                    "recipes",
                )
            },
        }
    )
    return window


def process(batch_reply, window_reply, request, claim_id, verdict):
    class Api(ApiBoundary):
        window_calls = 0

        def acquire_proof_request_claim(self, **kwargs):
            return {
                "status": "acquired",
                "request": dict(request, status="assessing"),
                "claim_id": claim_id,
                "lean_flow": True,
                "math_conventions": request["math_conventions"],
                "lease_expires_at": (datetime.now(UTC) + timedelta(seconds=240)).isoformat(),
            }

        def get_proof_request_recipe_batch(self, **kwargs):
            return batch_reply

        def get_proof_request_recipe_window(self, **kwargs):
            assert kwargs == {
                "request_id": request["id"],
                "claim_id": claim_id,
                "output_language": "ja",
            }
            self.window_calls += 1
            return window_reply

        def search_proof_request_recipes(self, **kwargs):
            return []

    api = Api()
    provider = Provider(verdict)
    client = OpenAIResponsesClient(api_key="test", transport=provider)
    engine = ChatRuntime(client, ProofReuseRuntime(client, CatalogBoundary()))
    ProofRequestProcessor(api, engine).process(request["id"], claim_id, lambda _: None)
    return api, provider


def test_catalog_above_snapshot_bound_is_reused_with_only_five_candidates_per_judge():
    request, batch, verdict = inputs()
    window = window_of(batch)
    api, provider = process(overflow(batch), window, request, batch["claim_id"], verdict)

    assert api.window_calls == 1
    payload = api.settlements[0]
    assert payload["outcome"] == "answered"
    assert payload["answer"]["lean"]["recipe_id"] == batch["recipes"][0]["recipe_id"]
    receipt = payload["private_evidence"]["recipe_semantic_correspondence"]
    assert receipt["batch_sha256"] == window["batch_sha256"]
    assert len(provider.calls) == 2
    for call in provider.calls:
        data = call["input"].split("CATALOG_DATA:\n")[1].split("\nROLE: ")[0]
        catalog = json.loads(data)
        assert catalog["catalog_candidate_count"] == 40
        assert catalog["shown_candidate_count"] == 5
        assert catalog["candidate_scope"] == "retrieved_subset_not_complete_catalog"
        assert [row["recipe_id"] for row in catalog["candidates"]] == [
            row["recipe_id"] for row in window["recipes"]
        ]


def test_complete_batch_never_requests_a_window():
    request, batch, verdict = inputs()
    api, provider = process(batch, None, request, batch["claim_id"], verdict)
    assert api.window_calls == 0 and len(provider.calls) == 2
    assert api.settlements[0]["outcome"] == "answered"


def run_attempt(request, window, provider):
    return attempt(
        OpenAIResponsesClient(api_key="test", transport=provider),
        request,
        window["claim_id"],
        lambda: window,
        deadline=time.monotonic() + 30,
    )


@pytest.mark.parametrize("reason", ["catalog_limit", "byte_limit"])
def test_refused_window_is_the_ordinary_route_without_model_calls(reason):
    request, batch, verdict = inputs()
    window = window_of(batch)
    window.update(complete=False, reason=reason, recipes=[], batch_sha256=None)
    provider = Provider(verdict)
    assert run_attempt(request, window, provider) is None
    assert not provider.calls


@pytest.mark.parametrize(
    "mutation", ["digest", "sixth", "duplicate", "count", "profile", "source", "context"]
)
def test_tampered_window_fails_before_any_model_call(mutation):
    request, batch, verdict = inputs()
    window = window_of(batch)
    if mutation == "digest":
        window["catalog_sha256"] = "b" * 64
    elif mutation == "sixth":
        extra = dict(window["recipes"][0], recipe_id="other-9", entry_sha256="9" * 64)
        window["recipes"].append(extra)
        seal(window)
    elif mutation == "duplicate":
        window["recipes"][1] = window["recipes"][0]
        seal(window)
    elif mutation == "count":
        window["catalog_count"] = 4
        seal(window)
    elif mutation == "profile":
        window["retrieval_profile"] = "unknown"
        seal(window)
    elif mutation == "source":
        window["recipes"][0]["lean_code"] += "-- changed"
        seal(window)
    else:
        window["request_context_sha256"] = "0" * 64
    provider = Provider(verdict)
    with pytest.raises(SemanticReuseError, match="proof_reuse_recipe_invalid"):
        run_attempt(request, window, provider)
    assert not provider.calls


def test_window_client_sends_only_claim_and_language_to_the_authenticated_endpoint():
    from pals_agent.api_client import PalsApiClient

    request, batch, _ = inputs()
    window = window_of(batch)

    class Transport:
        def request(self, **kwargs):
            self.sent = kwargs
            return HttpResponse(200, json.dumps(window).encode())

    transport = Transport()
    client = PalsApiClient("https://api.invalid", "isolated", transport=transport)
    assert (
        client.get_proof_request_recipe_window(
            request_id=request["id"], claim_id=batch["claim_id"], output_language="ja"
        )
        == window
    )
    assert transport.sent["url"].endswith(f"/{request['id']}/recipe-window")
    assert json.loads(transport.sent["body"]) == {
        "claim_id": batch["claim_id"],
        "output_language": "ja",
    }
    assert transport.sent["headers"]["X-PALS-Worker-Secret"] == "isolated"
