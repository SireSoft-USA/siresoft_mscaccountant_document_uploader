"""Step 4: Ollama provider with the HTTP layer mocked (httpx.MockTransport)."""

import base64
import json

import httpx
import pytest
from django.conf import settings
from django.test import override_settings

from document_intake.exceptions import ExtractionError, MalformedModelOutput, ProviderUnavailable
from document_intake.extraction.schemas import RECEIPT_INVOICE_SCHEMA
from document_intake.providers.base import ModelRequest, conform, get_provider
from document_intake.providers.ollama import SCHEMA_INSTRUCTION, OllamaProvider, repair_json

SCHEMA = {
    "type": "object",
    "properties": {"vendor": {"type": ["string", "null"]}, "total": {"type": ["string", "null"]}},
    "required": ["vendor", "total"],
    "additionalProperties": False,
}


def chat_reply(content: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"message": {"role": "assistant", "content": content}})


def make_provider(handler) -> tuple[OllamaProvider, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.Client(base_url="http://ollama.test", transport=httpx.MockTransport(record))
    return OllamaProvider(client=client), seen


def request(**kwargs) -> ModelRequest:
    return ModelRequest(system="sys", user="usr", schema=SCHEMA, **kwargs)


def schema_mode(mode: str):
    return override_settings(
        DOCUMENT_INTAKE={**settings.DOCUMENT_INTAKE, "OLLAMA_SCHEMA_MODE": mode}
    )


def test_success_payload_and_result() -> None:
    provider, seen = make_provider(lambda r: chat_reply('{"vendor": "Costco", "total": "1.00"}'))
    response = provider.complete_json(request(images=(b"PNGDATA",), vision=True))

    assert response.data == {"vendor": "Costco", "total": "1.00"}
    assert response.model_name == "test-vision-model"
    body = json.loads(seen[0].content)
    assert seen[0].url.path == "/api/chat"
    assert body["model"] == "test-vision-model"
    assert body["stream"] is False
    assert body["options"]["temperature"] == 0
    assert body["options"]["num_ctx"] > 2048
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert body["messages"][1]["images"] == [base64.b64encode(b"PNGDATA").decode()]


def vision_num_gpu(value):
    return override_settings(
        DOCUMENT_INTAKE={**settings.DOCUMENT_INTAKE, "OLLAMA_VISION_NUM_GPU": value}
    )


def test_ollama_places_the_model_unless_told() -> None:
    provider, seen = make_provider(lambda r: chat_reply('{"vendor": "A", "total": "1.00"}'))
    provider.complete_json(request(images=(b"PNGDATA",), vision=True))
    assert "num_gpu" not in json.loads(seen[0].content)["options"]


@pytest.mark.parametrize("value", [0, "0"])
def test_page_images_can_be_read_on_the_cpu(value) -> None:
    with vision_num_gpu(value):
        provider, seen = make_provider(lambda r: chat_reply('{"vendor": "A", "total": "1.00"}'))
        provider.complete_json(request(images=(b"PNGDATA",), vision=True))
        provider.complete_json(request())  # text: stays on the GPU
    image_body, text_body = (json.loads(r.content) for r in seen)
    assert image_body["options"]["num_gpu"] == 0
    assert "num_gpu" not in text_body["options"]


def test_prompt_mode_writes_schema_into_message() -> None:
    """Default: no constrained decoding; the schema is in the user message instead."""
    provider, seen = make_provider(lambda r: chat_reply('{"vendor": "A", "total": "1.00"}'))
    provider.complete_json(request())
    body = json.loads(seen[0].content)
    assert "format" not in body
    user = body["messages"][1]["content"]
    assert user.startswith("usr\n\n" + SCHEMA_INSTRUCTION)
    assert json.loads(user.split(SCHEMA_INSTRUCTION, 1)[1]) == SCHEMA


def test_format_mode_sends_schema_as_format() -> None:
    with schema_mode("format"):
        provider, seen = make_provider(lambda r: chat_reply('{"vendor": "A", "total": "1.00"}'))
        provider.complete_json(request())
    body = json.loads(seen[0].content)
    assert body["format"] == SCHEMA
    assert body["messages"][1]["content"] == "usr"


def test_unknown_schema_mode_is_a_config_error() -> None:
    with schema_mode("grammar"):
        provider, seen = make_provider(lambda r: chat_reply("{}"))
        with pytest.raises(ExtractionError, match="OLLAMA_SCHEMA_MODE"):
            provider.complete_json(request())
    assert seen == []


@pytest.mark.parametrize(
    "content",
    [
        '```json\n{"vendor": "A", "total": "1.00"}\n```',
        'Here is the data:\n{"vendor": "A", "total": "1.00"}\nDone.',
        '  {"vendor": "A", "total": "1.00"}  ',
    ],
)
def test_json_wrapped_in_text_is_read(content: str) -> None:
    provider, _ = make_provider(lambda r: chat_reply(content))
    assert provider.complete_json(request()).data == {"vendor": "A", "total": "1.00"}


def test_text_requests_fall_back_to_vision_model() -> None:
    provider, seen = make_provider(lambda r: chat_reply('{"vendor": null, "total": null}'))
    provider.complete_json(request())
    assert json.loads(seen[0].content)["model"] == "test-vision-model"
    assert "images" not in json.loads(seen[0].content)["messages"][1]


def test_text_model_used_when_configured() -> None:
    with override_settings(DOCUMENT_INTAKE={"OLLAMA_VISION_MODEL": "v", "OLLAMA_TEXT_MODEL": "t"}):
        provider, seen = make_provider(lambda r: chat_reply('{"vendor": null, "total": null}'))
        provider.complete_json(request())
    assert json.loads(seen[0].content)["model"] == "t"


def test_missing_keys_become_null_and_extras_dropped() -> None:
    provider, _ = make_provider(lambda r: chat_reply('{"vendor": "A", "note": "extra"}'))
    assert provider.complete_json(request()).data == {"vendor": "A", "total": None}


def test_malformed_json_is_retried_then_raised() -> None:
    provider, seen = make_provider(lambda r: chat_reply("not json {"))
    with pytest.raises(MalformedModelOutput):
        provider.complete_json(request())
    assert len(seen) == 3  # 1 + OLLAMA_MAX_RETRIES


def test_recovers_after_one_bad_answer() -> None:
    answers = iter(["oops", '{"vendor": "A", "total": "2.00"}'])
    provider, seen = make_provider(lambda r: chat_reply(next(answers)))
    assert provider.complete_json(request()).data["total"] == "2.00"
    assert len(seen) == 2


@pytest.mark.parametrize("content", ["", "   ", "[1, 2]", '{"vendor": 5, "total": null}'])
def test_bad_output_shapes(content: str) -> None:
    provider, _ = make_provider(lambda r: chat_reply(content))
    with pytest.raises(MalformedModelOutput):
        provider.complete_json(request())


def test_missing_message_field() -> None:
    provider, _ = make_provider(lambda r: httpx.Response(200, json={"done": True}))
    with pytest.raises(MalformedModelOutput):
        provider.complete_json(request())


def test_timeout_is_provider_unavailable() -> None:
    def boom(r):
        raise httpx.ReadTimeout("slow", request=r)

    provider, seen = make_provider(boom)
    with pytest.raises(ProviderUnavailable, match="timed out"):
        provider.complete_json(request())
    assert len(seen) == 3


def test_connection_error_is_provider_unavailable() -> None:
    def refuse(r):
        raise httpx.ConnectError("refused", request=r)

    provider, _ = make_provider(refuse)
    with pytest.raises(ProviderUnavailable, match="not reachable"):
        provider.complete_json(request())


def test_server_error_is_retried() -> None:
    provider, seen = make_provider(lambda r: httpx.Response(503))
    with pytest.raises(ProviderUnavailable):
        provider.complete_json(request())
    assert len(seen) == 3


def test_model_not_pulled_is_not_retried() -> None:
    provider, seen = make_provider(lambda r: httpx.Response(404, json={"error": "not found"}))
    with pytest.raises(ExtractionError, match="not available"):
        provider.complete_json(request())
    assert len(seen) == 1


def test_bad_request_is_not_retried() -> None:
    provider, seen = make_provider(lambda r: httpx.Response(400))
    with pytest.raises(ExtractionError, match="rejected"):
        provider.complete_json(request())
    assert len(seen) == 1


def test_no_model_configured() -> None:
    with override_settings(DOCUMENT_INTAKE={"OLLAMA_VISION_MODEL": ""}):
        provider, seen = make_provider(lambda r: chat_reply("{}"))
        with pytest.raises(ExtractionError, match="No Ollama model"):
            provider.complete_json(request())
    assert seen == []


def test_list_models() -> None:
    provider, _ = make_provider(
        lambda r: httpx.Response(200, json={"models": [{"name": "a:latest"}, {"name": "b:7b"}]})
    )
    assert provider.list_models() == ["a:latest", "b:7b"]


def test_out_of_gpu_memory_is_not_retried() -> None:
    calls = []

    def crash(r: httpx.Request) -> httpx.Response:
        calls.append(r)
        return httpx.Response(500, json={"error": "cudaMalloc failed: out of memory"})

    provider, _ = make_provider(crash)
    with pytest.raises(ExtractionError, match="INTAKE_MAX_IMAGE_EDGE_PX") as info:
        provider.complete_json(request())
    assert not isinstance(info.value, ProviderUnavailable)
    assert len(calls) == 1


def test_ollama_reason_is_shown() -> None:
    provider, _ = make_provider(
        lambda r: httpx.Response(400, json={"error": "model does not support images"})
    )
    with pytest.raises(ExtractionError, match=r"HTTP 400\): model does not support images\."):
        provider.complete_json(request())


def test_page_image_that_crashes_ollama_twice_stops() -> None:
    calls = []

    def crash(r: httpx.Request) -> httpx.Response:
        calls.append(r)
        return httpx.Response(500, json={"error": "llama runner process has terminated"})

    provider, _ = make_provider(crash)
    with pytest.raises(ExtractionError, match=r"image\. Ollama returned HTTP 500: llama") as info:
        provider.complete_json(request(images=(b"PNG",), vision=True))
    # Not retried by the task either: the same image crashes Ollama again.
    assert not isinstance(info.value, ProviderUnavailable)
    assert len(calls) == 2


def test_one_server_error_on_a_page_image_is_retried() -> None:
    replies = iter([httpx.Response(500), chat_reply('{"vendor": "A", "total": "1.00"}')])
    provider, seen = make_provider(lambda r: next(replies))
    response = provider.complete_json(request(images=(b"PNG",), vision=True))
    assert response.data["vendor"] == "A"
    assert len(seen) == 2


def test_server_errors_on_text_requests_keep_the_retries() -> None:
    provider, seen = make_provider(lambda r: httpx.Response(500))
    with pytest.raises(ProviderUnavailable):
        provider.complete_json(request())
    assert len(seen) == provider.max_retries + 1


def test_list_models_unreachable() -> None:
    provider, _ = make_provider(lambda r: httpx.Response(500))
    with pytest.raises(ProviderUnavailable):
        provider.list_models()


def test_conform_nested_schema() -> None:
    shaped = conform(
        {"vendor_name": "A", "line_items": [{"amount": "1.00"}]}, RECEIPT_INVOICE_SCHEMA
    )
    assert shaped["total"] is None
    assert shaped["line_items"][0] == {
        "description": None,
        "quantity": None,
        "unit_price": None,
        "amount": "1.00",
        "tax": None,
    }
    assert conform({"line_items": None}, RECEIPT_INVOICE_SCHEMA)["line_items"] == []


def test_get_provider_uses_setting() -> None:
    hook = "document_intake.tests.fakes.FakeProvider"
    with override_settings(DOCUMENT_INTAKE={"PROVIDER_CLASS": hook}):
        assert get_provider().name == "fake"


def test_default_client_uses_short_connect_timeout() -> None:
    provider = OllamaProvider()
    assert provider._client.timeout.connect == 10
    assert provider._client.timeout.read == 5  # OLLAMA_TIMEOUT_SECONDS in test settings


def test_connect_timeout_reports_unreachable() -> None:
    def hang(r):
        raise httpx.ConnectTimeout("no route", request=r)

    provider, _ = make_provider(hang)
    with pytest.raises(ProviderUnavailable, match=r"not reachable at http://ollama\.test"):
        provider.complete_json(request())


# ------------------------------------------------------------------- document chat

TOOLS = [{"type": "function", "function": {"name": "list_documents", "parameters": {}}}]


def test_chat_sends_tools_to_the_text_model_and_reads_tool_calls() -> None:
    def reply(r: httpx.Request) -> httpx.Response:
        message = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"function": {"name": "list_documents", "arguments": {"search": "rbc"}}},
                {"function": {"name": "document_facts", "arguments": '{"document": "x"}'}},
                {"function": {"arguments": {}}},  # no name: dropped
            ],
        }
        return httpx.Response(200, json={"message": message})

    provider, seen = make_provider(reply)
    answer = provider.chat([{"role": "user", "content": "hi"}], TOOLS)

    body = json.loads(seen[0].content)
    assert body["model"] == provider.model_for(vision=False)
    assert body["tools"] == TOOLS
    assert body["options"]["temperature"] == 0
    assert "format" not in body
    assert [(c.name, c.arguments) for c in answer.tool_calls] == [
        ("list_documents", {"search": "rbc"}),
        ("document_facts", {"document": "x"}),
    ]
    assert answer.content == ""


def test_chat_answer_without_tools(settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "CHAT_MODEL": "chat-model"}
    provider, seen = make_provider(lambda r: chat_reply("Two documents."))
    answer = provider.chat([{"role": "user", "content": "hi"}], [])
    body = json.loads(seen[0].content)
    assert "tools" not in body
    assert body["model"] == "chat-model"
    assert (answer.content, answer.tool_calls, answer.model_name) == (
        "Two documents.",
        (),
        "chat-model",
    )


def test_chat_with_a_model_without_tool_calling_says_so() -> None:
    provider, _ = make_provider(
        lambda r: httpx.Response(400, json={"error": "model does not support tools"})
    )
    with pytest.raises(ExtractionError, match="does not support tools"):
        provider.chat([{"role": "user", "content": "hi"}], TOOLS)


def test_chat_is_not_retried() -> None:
    provider, seen = make_provider(lambda r: httpx.Response(503, json={"error": "busy"}))
    with pytest.raises(ProviderUnavailable):
        provider.chat([{"role": "user", "content": "hi"}], TOOLS)
    assert len(seen) == 1


# ------------------------------------------------------------------ JSON a model got wrong
# Seen on the server (qwen2.5:7b, a scanned invoice): an inch mark in a description,
# written without its backslash, broke the JSON on every attempt.


def test_an_inch_mark_in_a_description_is_repaired() -> None:
    answer = '{"vendor": "Sample Supply", "total": "Bags - Black - 35"x47\\""}'
    provider, seen = make_provider(lambda r: chat_reply(answer))
    data = provider.complete_json(request()).data
    assert data == {"vendor": "Sample Supply", "total": 'Bags - Black - 35"x47"'}
    assert len(seen) == 1


@pytest.mark.parametrize(
    ("broken", "expected"),
    [
        ('{"a": "21" Hairnets"}', {"a": '21" Hairnets'}),
        ('{"a": "6\'2" tall", "b": "x"}', {"a": "6'2\" tall", "b": "x"}),
        ('{"a": "line one\nline two"}', {"a": "line one\nline two"}),
        ('{"a": [1, 2, ], "b": "x",}', {"a": [1, 2], "b": "x"}),
        ('{"a": "already \\"fine\\""}', {"a": 'already "fine"'}),
        (
            '{"a": "comma, inside", "b": "colon: inside"}',
            {"a": "comma, inside", "b": "colon: inside"},
        ),
    ],
)
def test_repair_json(broken: str, expected: dict) -> None:
    assert json.loads(repair_json(broken)) == expected


def test_valid_json_is_not_changed_by_repair() -> None:
    text = json.dumps({"a": 'Bags 35"x47"', "b": [1, {"c": "d, e"}], "f": None})
    assert repair_json(text) == text


def test_output_that_cannot_be_repaired_is_asked_again_with_constrained_json() -> None:
    answers = iter(["not json {", '{"vendor": "A", "total": "2.00"}'])
    provider, seen = make_provider(lambda r: chat_reply(next(answers)))
    assert provider.complete_json(request()).data["total"] == "2.00"
    first, second = (json.loads(r.content) for r in seen)
    assert "format" not in first
    assert second["format"] == SCHEMA
    # The schema stays in the message too: only the decoding is constrained.
    assert SCHEMA_INSTRUCTION in second["messages"][1]["content"]


def test_an_answer_that_misses_the_schema_is_also_asked_again_constrained() -> None:
    answers = iter(['{"vendor": 5, "total": null}', '{"vendor": "A", "total": null}'])
    provider, seen = make_provider(lambda r: chat_reply(next(answers)))
    assert provider.complete_json(request()).data["vendor"] == "A"
    assert "format" in json.loads(seen[1].content)


def test_constrained_retry_keeps_page_images_and_their_options(settings) -> None:
    settings.DOCUMENT_INTAKE = {**settings.DOCUMENT_INTAKE, "OLLAMA_VISION_NUM_GPU": 0}
    answers = iter(["oops", '{"vendor": "A", "total": "1.00"}'])
    provider, seen = make_provider(lambda r: chat_reply(next(answers)))
    provider.complete_json(request(images=(b"PNG",), vision=True))
    second = json.loads(seen[1].content)
    assert second["format"] == SCHEMA
    assert second["messages"][1]["images"]
    assert second["options"]["num_gpu"] == 0
