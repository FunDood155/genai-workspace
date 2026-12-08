import re
from dataclasses import dataclass, field
from math import isfinite, sqrt

import httpx
from flask import current_app

from .model_router import GENERATION_MODELS, HEAVY_MODEL

EMBEDDING = "gemini-embedding-001"
DIMENSION = 768
MODEL_VERSION = f"{EMBEDDING}:{DIMENSION}:v1"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"


class ProviderError(Exception):
    def __init__(self, message, *, tokens=0):
        super().__init__(message)
        self.tokens = tokens


class InvalidToolRequest(ProviderError):
    pass


class ModelUnavailable(ProviderError):
    pass


@dataclass
class Reply:
    text: str = ""
    tokens: int = 0
    calls: list[dict] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    @property
    def message(self):
        return {"role": "assistant", "content": self.text or None, "tool_calls": self.calls}


def valid_usage(usage):
    if not isinstance(usage, dict):
        return 0
    total = usage.get("total_tokens")
    return total if type(total) is int and 0 <= total <= 2_000_000 else 0


def groq_reply(result):
    tokens = valid_usage(result.get("usage")) if isinstance(result, dict) else 0
    try:
        choice = result["choices"][0]
        message = choice["message"]
        text = message.get("content")
        raw_calls = message.get("tool_calls")
        if ((text is not None and not isinstance(text, str))
                or (raw_calls is not None and not isinstance(raw_calls, list))):
            raise ValueError
        # Ignore provider reasoning fields and strip inline reasoning if a model emits it anyway.
        text = re.sub(r"<think\b[^>]*>.*?(?:</think\s*>|\Z)", "", text or "",
                      flags=re.IGNORECASE | re.DOTALL).replace("\x00", "").strip()
        text.encode("utf-8")
        calls, ids = [], set()
        for call in raw_calls or []:
            identity, function = call["id"], call["function"]
            name, arguments = function["name"], function["arguments"]
            if (call["type"] != "function" or not re.fullmatch(r"[\w-]{1,128}", identity, re.ASCII)
                    or identity in ids or not re.fullmatch(r"[\w-]{1,64}", name, re.ASCII)
                    or not isinstance(arguments, str)):
                raise ValueError
            arguments.encode("utf-8")
            ids.add(identity)
            calls.append({"id": identity, "type": "function",
                          "function": {"name": name, "arguments": arguments}})
        if choice.get("finish_reason") == "length":
            raise ProviderError("Groq reached its reply limit. Try a shorter or narrower request.", tokens=tokens)
        if choice.get("finish_reason") == "content_filter" or not (text or calls):
            raise ValueError
        return Reply(text, tokens, calls)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        raise ProviderError("Groq returned no usable reply. Try rephrasing or try again later.",
                            tokens=tokens) from None


def groq_rejection(response, model):
    status = response.status_code
    try:
        detail = response.json()["error"]
        code = detail.get("code")
        message = detail.get("message")
        invalid_tool = code == "tool_use_failed" or "failed_generation" in detail
    except (AttributeError, KeyError, TypeError, ValueError):
        code, message, invalid_tool = None, None, False
    unavailable_codes = (
        "model_not_found", "model_decommissioned", "model_not_available", "model_not_allowed",
        "model_permission_blocked_org", "model_permission_blocked_project", "model_permission_denied",
        "model_access_denied", "model_disabled",
    )
    explicit_model_denial = isinstance(message, str) and re.search(
        rf"`?{re.escape(model)}`?\s+(?:is\s+)?(?:disabled|blocked|restricted|"
        r"unavailable|not (?:found|available|allowed)|does not exist|decommissioned)\b",
        message, re.IGNORECASE,
    )
    if status in (400, 403, 404) and (code in unavailable_codes or explicit_model_denial):
        return ModelUnavailable("The selected Groq model is unavailable. Check model access in GroqCloud.")
    if status == 401:
        return ProviderError("Groq rejected the API key. Check the server's Groq credential.")
    if status in (403, 404):
        return ProviderError("Groq denied access to the requested resource. Check the key and model permissions.")
    if status == 429:
        retry = response.headers.get("retry-after", "")
        wait = (f" Try again in about {int(retry)} seconds." if re.fullmatch(r"[0-9]{1,5}", retry)
                and 1 <= int(retry) <= 86400 else " Wait before trying again.")
        return ProviderError("Groq's provider rate limit was reached." + wait + " Manual tools are available.")
    if status in (400, 422) and invalid_tool:
        return InvalidToolRequest("Groq returned an invalid tool request. Try a narrower request.")
    if status >= 500:
        return ProviderError("Groq is temporarily unavailable. Try again later.")
    return ProviderError("Groq could not process this request. Try rephrasing or using a shorter prompt.")


class Groq:
    def __init__(self):
        self.key = current_app.config["GROQ_API_KEY"]

    def generate(self, system, history, tools, model, timeout):
        if model not in GENERATION_MODELS:
            raise ValueError("Use an allowlisted Groq model.")
        payload = {
            "model": model,
            "messages": [{"role": "system", "content": system}, *history],
            "max_completion_tokens": 1600,
            "temperature": 0.2,
            "reasoning_format": "hidden",
        }
        if model.startswith("openai/"):
            payload["reasoning_effort"] = "medium" if model == HEAVY_MODEL else "low"
        if tools:
            payload["tools"] = [{"type": "function", "function": tool} for tool in tools]
            payload["tool_choice"] = "auto"
        try:
            response = current_app.extensions["workspace_connections"].http("groq").post(
                GROQ_CHAT_URL, headers={"Authorization": f"Bearer {self.key}"}, json=payload,
                timeout=httpx.Timeout(timeout, connect=min(3, timeout)),
            )
            response.raise_for_status()
            return groq_reply(response.json())
        except httpx.HTTPStatusError as exc:
            raise groq_rejection(exc.response, model) from None
        except httpx.TimeoutException:
            raise ProviderError("Groq timed out. Try again later.") from None
        except httpx.RequestError:
            raise ProviderError("The workspace could not reach Groq. Try again later.") from None
        except ValueError:
            raise ProviderError("Groq returned no usable reply. Try again later.") from None


class GeminiEmbeddings:
    def __init__(self):
        self.key = current_app.config["GEMINI_API_KEY"]

    def embed(self, texts, task):
        payload = {"requests": [
            {"model": f"models/{EMBEDDING}", "content": {"parts": [{"text": text}]},
             "taskType": task, "outputDimensionality": DIMENSION} for text in texts
        ]}
        try:
            response = current_app.extensions["workspace_connections"].http("gemini").post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{EMBEDDING}:batchEmbedContents",
                headers={"x-goog-api-key": self.key}, json=payload, timeout=httpx.Timeout(7, connect=3),
            )
            response.raise_for_status()
            vectors = [normalize_vector(item["values"]) for item in response.json()["embeddings"]]
            if len(vectors) != len(texts):
                raise ValueError
            return vectors
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                raise ProviderError("Gemini embedding capacity or quota is exhausted.") from None
            raise ProviderError("Gemini could not index or search this content. Check embedding access.") from None
        except httpx.RequestError:
            raise ProviderError("The workspace could not reach Gemini embeddings.") from None
        except (KeyError, ValueError, OverflowError, TypeError):
            raise ProviderError("Gemini returned incompatible embeddings.") from None


def normalize_vector(values):
    if len(values) != DIMENSION or not all(isfinite(value) for value in values):
        raise ValueError("Invalid vector")
    norm = sqrt(sum(value * value for value in values))
    if not norm or not isfinite(norm):
        raise ValueError("Invalid vector norm")
    return [value / norm for value in values]


def vector_param(values):
    return "[" + ",".join(str(value) for value in normalize_vector(values)) + "]"


def generation_adapter():
    from .ollama import Ollama
    config = current_app.config
    return (config.get("PROVIDER_FACTORY") or (Ollama if config["AI_PROVIDER"] == "ollama" else Groq))()


def embedding_adapter():
    from .ollama import Ollama
    config = current_app.config
    return (config.get("EMBEDDING_FACTORY") or (
        Ollama if config["EMBEDDING_PROVIDER"] == "ollama" else GeminiEmbeddings))()
