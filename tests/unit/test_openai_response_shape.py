"""The Responses API body shape end to end: text, model identity and usage records.

The first fixture is synthetic, written after the documented response format (a reasoning item
before the assistant message, nested usage breakdowns, no top-level ``output_text``). The second
is a recording of one real call with its identifiers replaced.
"""

import json
from pathlib import Path

import pytest

from pals_agent.http_transport import HttpResponse
from pals_agent.openai import OpenAIError, OpenAIResponsesClient
from pals_agent.proof_reuse_catalog import BoundedEmbeddingModel
from pals_agent.usage import usage_scope

FIXTURE = Path(__file__).parent.parent / "fixtures" / "openai_responses_shape_v1.json"
RECORDED = FIXTURE.with_name("openai_responses_recorded_v1.json")
PROMPT = "利用者の依頼の本文"
ANSWER = '{"answer":5}'
SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "integer"}},
    "required": ["answer"],
    "additionalProperties": False,
}


class Transport:
    def __init__(self, body):
        self.body = body

    def request(self, **kwargs):
        return HttpResponse(status_code=200, body=json.dumps(self.body).encode())


def response(**changes):
    return {**json.loads(FIXTURE.read_text(encoding="utf-8")), **changes}


def generate(body, records, schema=None):
    client = OpenAIResponsesClient(api_key="test", transport=Transport(body))
    with usage_scope(records.append):
        return client.generate(model="gpt-6-luna", prompt=PROMPT, response_schema=schema)


def assert_one_failure_without_content(caplog):
    assert caplog.text.count("event=usage_record_failed") == 1
    assert PROMPT not in caplog.text and ANSWER not in caplog.text


@pytest.mark.parametrize("schema", [None, SCHEMA])
def test_documented_response_shape_yields_text_and_one_usage_record(schema, caplog):
    records = []
    assert generate(response(), records, schema) == ANSWER
    [record] = records
    assert record["model"] == "gpt-6-luna"
    assert record["provider_request_id"] == response()["id"]
    assert (
        record["input_tokens"],
        record["cached_input_tokens"],
        record["output_tokens"],
        record["reasoning_output_tokens"],
    ) == (36, 0, 87, 64)
    assert "event=usage_record_failed" not in caplog.text


@pytest.mark.parametrize("missing", [False, True])
def test_null_or_absent_usage_is_logged_and_the_text_is_kept(missing, caplog):
    body = response(usage=None)
    if missing:
        del body["usage"]
    records = []
    assert generate(body, records) == ANSWER
    assert not records
    assert_one_failure_without_content(caplog)


def test_a_dated_model_name_is_rejected_and_its_unrecorded_cost_is_logged(caplog):
    records = []
    with pytest.raises(OpenAIError) as error:
        generate(response(model="gpt-6-luna-2099-01-01"), records)
    assert error.value.private_diagnostics["stage"] == "model"
    assert not records
    assert_one_failure_without_content(caplog)


def embed(records, **changes):
    body = {
        "object": "list",
        "data": [{"object": "embedding", "index": 0, "embedding": [0.5, 0.5]}],
        "model": "text-embedding-3-small",
        "usage": {"prompt_tokens": 8, "total_tokens": 8},
        **changes,
    }
    model = BoundedEmbeddingModel(
        api_key="test", revision="test", dimension=2, transport=Transport(body)
    )
    with usage_scope(records.append):
        return model.embed(PROMPT)


@pytest.mark.parametrize("usage", [None, {}])
def test_embedding_without_usage_is_logged(usage, caplog):
    records = []
    assert embed(records, usage=usage) == [0.5, 0.5]
    assert not records
    assert_one_failure_without_content(caplog)


def test_embedding_from_another_model_still_logs_the_unrecorded_cost(caplog):
    records = []
    with pytest.raises(RuntimeError, match="identity"):
        embed(records, model="text-embedding-9")
    assert not records
    assert_one_failure_without_content(caplog)


def test_recorded_response_yields_text_and_one_usage_record(caplog):
    """A recording of one real call (2026-12-20, "2+3"); identifiers were replaced before saving."""
    body = json.loads(RECORDED.read_text(encoding="utf-8"))
    records = []
    assert generate(body, records, SCHEMA) == ANSWER
    [record] = records
    assert record["model"] == "gpt-6-luna"
    assert record["provider_request_id"] == body["id"]
    assert (
        record["input_tokens"],
        record["cached_input_tokens"],
        record["output_tokens"],
        record["reasoning_output_tokens"],
    ) == (44, 0, 17, 0)
    assert "event=usage_record_failed" not in caplog.text
