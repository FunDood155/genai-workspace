from dataclasses import dataclass
from math import isfinite, sqrt

import httpx
from flask import current_app

EMBEDDING = "gemini-embedding-001"
DIMENSION = 768
MODEL_VERSION = f"{EMBEDDING}:{DIMENSION}:v1"


class ProviderError(Exception):
    pass


@dataclass
class Reply:
    content: dict
    tokens: int = 0

    @property
    def text(self):
        return "\n".join(part["text"] for part in self.content.get("parts", [])
                         if part.get("text") and not part.get("thought"))

    @property
    def calls(self):
        return [part["functionCall"] for part in self.content.get("parts", []) if "functionCall" in part]


class Gemini:
    def __init__(self):
        self.key = current_app.config["GEMINI_API_KEY"]
        self.model = current_app.config["GEMINI_MODEL"]

    def request(self, endpoint, payload):
        try:
            response = current_app.extensions["workspace_connections"].http("gemini").post("https://generativelanguage.googleapis.com/v1beta/models/" + endpoint,
                                  headers={"x-goog-api-key": self.key}, json=payload,
                                  timeout=httpx.Timeout(7, connect=3))
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                raise ProviderError("Gemini capacity or quota is exhausted. Manual tools are available.") from None
            raise ProviderError("Gemini could not accept this request. Check model access and try again.") from None
        except (ValueError, httpx.RequestError):
            raise ProviderError("Gemini did not return a usable response. Try again later.") from None

    def generate(self, system, contents, tools):
        payload = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
                   "generationConfig": {"maxOutputTokens": 1600, "temperature": 0.2}}
        if tools:
            payload["tools"] = [{"functionDeclarations": tools}]
            payload["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
        result = self.request(f"{self.model}:generateContent", payload)
        try:
            content = result["candidates"][0]["content"]
            if not content.get("parts"):
                raise ValueError
            # Gemini continuation signatures remain opaque and are echoed only in this bounded turn.
            return Reply(content, int(result.get("usageMetadata", {}).get("totalTokenCount", 0)))
        except (KeyError, IndexError, ValueError, TypeError):
            raise ProviderError("Gemini returned no usable reply.") from None

    def embed(self, texts, task):
        result = self.request(f"{EMBEDDING}:batchEmbedContents", {"requests": [
            {"model": f"models/{EMBEDDING}", "content": {"parts": [{"text": text}]},
             "taskType": task, "outputDimensionality": DIMENSION} for text in texts
        ]})
        try:
            vectors = [normalize_vector(item["values"]) for item in result["embeddings"]]
            if len(vectors) != len(texts):
                raise ValueError
            return vectors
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


def adapter():
    factory = current_app.config.get("PROVIDER_FACTORY") or Gemini
    return factory()
