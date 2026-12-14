"""Ollama HTTP provider: ``POST /api/chat`` at temperature 0, answers checked against a schema.

The schema reaches the model in one of two ways (``OLLAMA_SCHEMA_MODE``):

- ``prompt`` (default): written into the user message; the model writes the JSON itself.
- ``format``: sent as Ollama's ``format``, which constrains every generated token.

Either way the answer is validated with jsonschema before it is used.

In ``prompt`` mode a small model sometimes writes JSON that does not parse: an inch mark
copied into a description (``Bags 35"x47"``) without its backslash, or a comma before a
closing bracket. The answer is repaired first (``repair_json``). When it still does not
parse or match the schema, the next attempt adds ``format``, so Ollama itself keeps the
JSON valid: at temperature 0 the same request would only give the same answer again.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
from typing import Any

import httpx
import jsonschema

from document_intake.conf import intake_settings
from document_intake.exceptions import (
    ContextTooSmall,
    ExtractionError,
    MalformedModelOutput,
    ProviderUnavailable,
)

from .base import (
    ChatReply,
    ExtractionProvider,
    ModelRequest,
    ModelResponse,
    ToolCall,
    conform,
)

logger = logging.getLogger(__name__)

SCHEMA_MODES = ("prompt", "format")
SCHEMA_INSTRUCTION = "Reply with only a JSON object matching this JSON schema:"


class OllamaProvider(ExtractionProvider):
    name = "ollama"

    def __init__(self, client: httpx.Client | None = None) -> None:
        self.base_url = str(intake_settings.OLLAMA_BASE_URL).rstrip("/")
        self.timeout = float(intake_settings.OLLAMA_TIMEOUT_SECONDS)
        self.max_retries = int(intake_settings.OLLAMA_MAX_RETRIES)
        self.backoff = float(intake_settings.OLLAMA_RETRY_BACKOFF_SECONDS)
        # A short connect timeout makes an unreachable server fail fast; the long read
        # timeout leaves room for slow CPU inference.
        timeout = httpx.Timeout(
            self.timeout, connect=float(intake_settings.OLLAMA_CONNECT_TIMEOUT_SECONDS)
        )
        self._client = client or httpx.Client(base_url=self.base_url, timeout=timeout)

    # ------------------------------------------------------------------ public

    def model_for(self, *, vision: bool) -> str:
        vision_model = str(intake_settings.OLLAMA_VISION_MODEL)
        model = vision_model if vision else str(intake_settings.OLLAMA_TEXT_MODEL or vision_model)
        if not model:
            raise ExtractionError("No Ollama model is configured (set OLLAMA_VISION_MODEL).")
        return model

    def complete_json(self, request: ModelRequest) -> ModelResponse:
        model = self.model_for(vision=request.vision)
        last_error: Exception | None = None
        server_errors = 0
        constrained = False
        for attempt in range(self.max_retries + 1):
            if attempt:
                time.sleep(self.backoff * (2 ** (attempt - 1)))
            started = time.monotonic()
            try:
                content, usage = self._post_chat(self._payload(model, request, constrained))
                data = self._parse(content, request.schema)
            except (ProviderUnavailable, MalformedModelOutput) as exc:
                last_error = exc
                logger.warning(
                    "ollama attempt failed",
                    extra={"attempt": attempt + 1, "model": model, "error": exc.code},
                )
                server_errors = server_errors + 1 if isinstance(exc, _ServerError) else 0
                if isinstance(exc, MalformedModelOutput) and not constrained:
                    # Same request, same answer at temperature 0: ask again with Ollama
                    # keeping the JSON valid.
                    constrained = True
                    logger.info("ollama retry with constrained JSON", extra={"model": model})
                if request.vision and server_errors >= 2:
                    # Ollama itself fails on the page image (its runner crashed, or the GPU
                    # cannot hold the image): asking again, here or in a task retry, gives
                    # the same failure, so stop with a message that says where to look.
                    raise ExtractionError(
                        f"Ollama failed twice while reading a page image. {exc} Check the "
                        "Ollama log (journalctl -u ollama). OLLAMA_VISION_NUM_GPU=0 (page images "
                        "on the CPU), a smaller INTAKE_MAX_IMAGE_EDGE_PX or OLLAMA_VISION_MODEL, "
                        "or another Ollama version may help; then choose Reprocess."
                    ) from exc
                continue
            return ModelResponse(
                data=data,
                model_name=model,
                duration_ms=int((time.monotonic() - started) * 1000),
                raw_content=content,
                prompt_tokens=usage[0],
                output_tokens=usage[1],
            )
        if last_error is None:  # pragma: no cover - loop always runs at least once
            raise ExtractionError("Ollama call did not run.")
        raise last_error

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ChatReply:
        """One turn of the document chat, with Ollama's tool calling (text model).

        Not retried: the person asking sees the error and can ask again.
        """
        model = str(intake_settings.CHAT_MODEL or "") or self.model_for(vision=False)
        payload: dict[str, Any] = {
            "model": model,
            "stream": False,
            "messages": messages,
            "options": {"temperature": 0, "num_ctx": int(intake_settings.CHAT_NUM_CTX)},
        }
        if tools:
            payload["tools"] = tools
        body = self._send(payload, timeout=float(intake_settings.CHAT_TIMEOUT_SECONDS))
        message = body.get("message") if isinstance(body, dict) else None
        if not isinstance(message, dict):
            raise MalformedModelOutput("Ollama response had no message.")
        calls = []
        for call in message.get("tool_calls") or []:
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict) or not function.get("name"):
                continue
            arguments = function.get("arguments") or {}
            if isinstance(arguments, str):  # some models send the arguments as JSON text
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    arguments = {}
            calls.append(
                ToolCall(str(function["name"]), arguments if isinstance(arguments, dict) else {})
            )
        content = message.get("content")
        return ChatReply(
            content=content if isinstance(content, str) else "",
            tool_calls=tuple(calls),
            model_name=model,
        )

    def list_models(self) -> list[str]:
        """Names of the models pulled on the Ollama server (``GET /api/tags``)."""
        try:
            response = self._client.get("/api/tags")
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"Ollama is not reachable at {self.base_url}.") from exc
        return [str(m["name"]) for m in response.json().get("models", [])]

    # ----------------------------------------------------------------- helpers

    @staticmethod
    def schema_mode() -> str:
        mode = str(intake_settings.OLLAMA_SCHEMA_MODE).strip().lower()
        if mode not in SCHEMA_MODES:
            raise ExtractionError(
                f"OLLAMA_SCHEMA_MODE must be one of {', '.join(SCHEMA_MODES)}; got '{mode}'."
            )
        return mode

    def _payload(
        self, model: str, request: ModelRequest, constrained: bool = False
    ) -> dict[str, Any]:
        """The /api/chat body. ``constrained``: also send the schema as ``format`` (a retry
        after output that did not parse); the schema stays in the message as well."""
        mode = self.schema_mode()
        user = request.user
        if mode == "prompt":
            user = f"{user}\n\n{SCHEMA_INSTRUCTION}\n{json.dumps(request.schema)}"
        user_message: dict[str, Any] = {"role": "user", "content": user}
        if request.images:
            user_message["images"] = [
                base64.b64encode(img).decode("ascii") for img in request.images
            ]
        options: dict[str, Any] = {
            "temperature": 0,
            "num_ctx": int(intake_settings.OLLAMA_NUM_CTX),
        }
        num_gpu = intake_settings.OLLAMA_VISION_NUM_GPU
        if request.images and num_gpu is not None and str(num_gpu).strip() != "":
            options["num_gpu"] = int(num_gpu)
        payload: dict[str, Any] = {
            "model": model,
            "stream": False,
            "options": options,
            "messages": [{"role": "system", "content": request.system}, user_message],
        }
        if mode == "format" or constrained:
            payload["format"] = request.schema
        return payload

    def _post_chat(self, payload: dict[str, Any]) -> tuple[str, tuple[int | None, int | None]]:
        """The answer's text and its (prompt, output) token counts when Ollama gives them."""
        body = self._send(payload)
        try:
            content = body["message"]["content"]
        except (KeyError, TypeError) as exc:
            raise MalformedModelOutput("Ollama response had no message content.") from exc
        if not isinstance(content, str) or not content.strip():
            raise MalformedModelOutput("The model returned empty output.")
        return content, (_count(body.get("prompt_eval_count")), _count(body.get("eval_count")))

    def _send(self, payload: dict[str, Any], timeout: float | None = None) -> Any:
        """``POST /api/chat`` and the decoded JSON body; Ollama's errors become ours."""
        try:
            if timeout is None:
                response = self._client.post("/api/chat", json=payload)
            else:
                response = self._client.post("/api/chat", json=payload, timeout=timeout)
        except httpx.ConnectTimeout as exc:
            # No connection at all: point the operator at network / OLLAMA_HOST, not the model.
            raise ProviderUnavailable(f"Ollama is not reachable at {self.base_url}.") from exc
        except httpx.TimeoutException as exc:
            raise ProviderUnavailable("Ollama timed out.") from exc
        except httpx.TransportError as exc:
            raise ProviderUnavailable(f"Ollama is not reachable at {self.base_url}.") from exc

        if response.status_code == 404:
            # Ollama answers 404 when the model is not pulled: a config error, not retryable.
            raise ExtractionError(f"Model '{payload['model']}' is not available on Ollama.")
        if response.status_code >= 500 and "out of memory" in response.text.lower():
            # The GPU cannot hold the request (a page image too large for the vision model).
            # Asking again gives the same crash, so this is not retried.
            raise ExtractionError(
                "The model ran out of GPU memory. Lower INTAKE_MAX_IMAGE_EDGE_PX (page image "
                "size) or OLLAMA_NUM_CTX in .env, then choose Reprocess."
            )
        if response.status_code == 500:
            raise _ServerError(f"Ollama returned HTTP {response.status_code}: {_reason(response)}")
        if response.status_code >= 500:
            raise ProviderUnavailable(
                f"Ollama returned HTTP {response.status_code}: {_reason(response)}"
            )
        if response.status_code >= 400:
            reason = _reason(response)
            size = _CONTEXT_SIZE.search(reason)
            if size is not None:
                # Too many page images for the context window: the caller may send fewer.
                raise ContextTooSmall(
                    f"Ollama rejected the request (HTTP {response.status_code}): {reason}",
                    requested=int(size.group(1)),
                    available=int(size.group(2)),
                )
            raise ExtractionError(
                f"Ollama rejected the request (HTTP {response.status_code}): {_reason(response)}"
            )

        try:
            return response.json()
        except ValueError as exc:
            raise MalformedModelOutput("Ollama response had no message content.") from exc

    @staticmethod
    def _json_text(content: str) -> str:
        """The JSON object inside the answer.

        Without constrained decoding a model may wrap the object in prose or a ```json fence;
        take the outermost braces. Anything else is left for json.loads to reject.
        """
        text = content.strip()
        if text.startswith("{"):
            return text
        start, end = text.find("{"), text.rfind("}")
        return text[start : end + 1] if 0 <= start < end else text

    @classmethod
    def _parse(cls, content: str, schema: dict[str, Any]) -> dict[str, Any]:
        text = cls._json_text(content)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            try:
                data = json.loads(repair_json(text))
            except json.JSONDecodeError:
                raise MalformedModelOutput("The model output is not valid JSON.") from exc
            logger.info("model JSON repaired")
        if not isinstance(data, dict):
            raise MalformedModelOutput("The model output is not a JSON object.")
        shaped: dict[str, Any] = conform(data, schema)
        try:
            jsonschema.validate(shaped, schema)
        except jsonschema.ValidationError as exc:
            path = "/".join(str(p) for p in exc.absolute_path) or "(root)"
            raise MalformedModelOutput(
                f"The model output does not match the schema at {path}."
            ) from exc
        return shaped


_CLOSERS = ",}]:"
_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def repair_json(text: str) -> str:
    """JSON a model wrote with the usual slips, made parseable where the intent is clear.

    - A quote inside a string that does not end it (an inch mark: ``35"x47"``): a quote
      ends a string only when the next non-space character is ``,`` ``}`` ``]`` ``:`` or
      the end; any other quote gets its backslash.
    - Line breaks and tabs inside a string are escaped.
    - A comma right before ``}`` or ``]`` is dropped.

    Nothing is guessed beyond that: what still does not parse is rejected as before, and
    what parses is still checked against the schema.
    """
    out: list[str] = []
    in_string = False
    i, n = 0, len(text)
    while i < n:
        char = text[i]
        if in_string:
            if char == "\\":
                out.append(text[i : i + 2])
                i += 2
                continue
            if char == '"':
                j = i + 1
                while j < n and text[j] in " \t\r\n":
                    j += 1
                if j >= n or text[j] in _CLOSERS:
                    in_string = False
                    out.append(char)
                else:
                    out.append('\\"')
            else:
                out.append(_ESCAPES.get(char, char))
        elif char == '"':
            in_string = True
            out.append(char)
        elif char == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j >= n or text[j] not in "}]":
                out.append(char)
        else:
            out.append(char)
        i += 1
    return "".join(out)


# Ollama: "request (17444 tokens) exceeds the available context size (12288 tokens)".
_CONTEXT_SIZE = re.compile(r"\((\d+) tokens\) exceeds the available context size \((\d+) tokens\)")


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class _ServerError(ProviderUnavailable):
    """HTTP 500 from Ollama: an error inside Ollama (a busy server answers 503), retried
    like any unavailable provider, except twice in a row on a page image."""


def _reason(response: httpx.Response) -> str:
    """Ollama's own error message ({"error": "..."}), shortened. It describes the request
    (model, options, context size), not the document, so it can be shown and logged."""
    try:
        body = response.json()
        message = body.get("error") if isinstance(body, dict) else None
    except ValueError:
        message = None
    text = " ".join(str(message or "no reason given").split())
    return text[:200].rstrip(".") + "."
