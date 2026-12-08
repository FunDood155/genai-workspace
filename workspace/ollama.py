"""Native, loopback-only Ollama inference for the optional single-process workspace."""
import asyncio
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from threading import RLock
from time import monotonic
from ipaddress import ip_address
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from flask import current_app

from .provider import InvalidToolRequest, ModelUnavailable, ProviderError, Reply, normalize_vector

CHAT_MODEL = "qwen3:4b-q4_K_M"
EMBED_MODEL = "nomic-embed-text:v1.5"
MODEL_VERSION = f"{EMBED_MODEL}:768:prefix-v1"
LOCAL_SLOT = RLock()
IDENTIFIER = re.compile(r"[\w-]{1,128}", re.ASCII)
PROGRESS = ContextVar("ollama_progress", default=None)
CANCELLED = ContextVar("ollama_cancelled", default=None)
DEADLINE = ContextVar("ollama_deadline", default=None)


@contextmanager
def turn_deadline(deadline):
    token = DEADLINE.set(deadline)
    try:
        yield
    finally:
        DEADLINE.reset(token)


def validate(config):
    if config["AI_PROVIDER"] not in {"groq", "ollama"}:
        raise ValueError("AI_PROVIDER must be groq or ollama.")
    if config["EMBEDDING_PROVIDER"] not in {"gemini", "ollama", "none"}:
        raise ValueError("EMBEDDING_PROVIDER must be gemini, ollama or none.")
    if not local_mode(config):
        return
    try:
        raw = config["OLLAMA_BASE_URL"]
        url = urlsplit(raw)
        host = url.hostname
        if (url.scheme != "http" or not host or url.username is not None or url.password is not None
                or url.path or any(c in raw for c in "?#%\\") or any(c.isspace() for c in raw)
                or not url.port or (host != "localhost" and (not ip_address(host).is_loopback
                    or (":" in host and host != "::1")))):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("OLLAMA_BASE_URL must be loopback HTTP with an explicit port and no path.") from None
    if config["OLLAMA_MODEL"] != CHAT_MODEL or config["EMBEDDING_MODEL"] != EMBED_MODEL:
        raise ValueError("Use the supported installed Qwen and Nomic Ollama model tags.")
    if config["OLLAMA_NUM_CTX"] not in {4096, 8192}:
        raise ValueError("OLLAMA_NUM_CTX must be 4096 or 8192.")
    if not 8 <= config["OLLAMA_TIMEOUT"] <= 180 or not config["OLLAMA_TIMEOUT"] <= config["OLLAMA_TURN_TIMEOUT"] <= 360:
        raise ValueError("Use an Ollama call timeout of 8–180 seconds and a turn timeout up to 360 seconds.")


def local_mode(config):
    return config["AI_PROVIDER"] == "ollama" or config["EMBEDDING_PROVIDER"] == "ollama"


def report(stage):
    callback = PROGRESS.get()
    if callback:
        callback(stage)


def check_cancelled():
    cancel = CANCELLED.get()
    if cancel and cancel():
        raise ProviderError("The connection closed. Review recorded actions before retrying.")


def compact_history(system, history, tools, limit, output):
    def estimate(value):
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return sum(1 for char in body if char.isascii()) // 3 + sum(
            len(char.encode()) for char in body if not char.isascii())
    turns = [i for i, item in enumerate(history) if item["role"] == "user"]
    for start in turns:
        candidate = history[start:]
        if estimate([system, candidate, tools]) + output + 160 <= limit:
            return candidate
    raise ProviderError("Ollama reached its context limit. Narrow this request or start a fresh conversation.")


def native_history(system, history):
    messages = [{"role": "system", "content": system}]
    for item in history:
        role = item["role"]
        native = {"role": role, "content": item.get("content") or ""}
        if role == "tool":
            native["tool_name"] = item["name"]
        if item.get("tool_calls"):
            native["tool_calls"] = [
                {"type": "function", "function": {"index": index, "name": call["function"]["name"],
                              "arguments": json.loads(call["function"]["arguments"])}}
                for index, call in enumerate(item["tool_calls"])
            ]
        messages.append(native)
    return messages


class Ollama:
    def __init__(self):
        self.config = current_app.config

    def call(self, path, payload, timeout, parse):
        if not LOCAL_SLOT.acquire(blocking=False):
            raise ProviderError("Local AI is busy. Wait for the current request to finish and retry.")
        try:
            return asyncio.run(self.request(path, payload, timeout, parse))
        finally:
            LOCAL_SLOT.release()

    async def request(self, path, payload, timeout, parse):
        if DEADLINE.get() is not None:
            timeout = min(timeout, DEADLINE.get() - monotonic())
        if timeout <= 0:
            raise ProviderError("The local AI turn reached its time limit.")

        async def exchange():
            async with httpx.AsyncClient(base_url=self.config["OLLAMA_BASE_URL"],
                                         transport=self.config.get("OLLAMA_TRANSPORT"),
                                         trust_env=False, follow_redirects=False,
                                         timeout=httpx.Timeout(timeout, connect=min(3, timeout))) as client:
                async with client.stream("POST", path, json=payload) as response:
                    if response.status_code == 404:
                        raise ModelUnavailable("The configured model is missing in Ollama. Check ollama list.")
                    if not response.is_success:
                        if response.status_code in (400, 413, 422):
                            raise ProviderError("Ollama rejected the request. Check model support or narrow the context.")
                        raise ProviderError("Ollama could not process the request. Check the local service.")
                    return await parse(response)

        async def watch():
            while True:
                check_cancelled()
                await asyncio.sleep(.2)

        try:
            check_cancelled()
            async with asyncio.timeout(timeout):
                if not CANCELLED.get():
                    return await exchange()
                tasks = {asyncio.create_task(exchange()), asyncio.create_task(watch())}
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    check_cancelled()
                    return next(iter(done)).result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderError("Ollama timed out. Try a shorter request or narrow the task.") from None
        except httpx.RequestError:
            raise ProviderError("Ollama is unreachable. Start the local Ollama service and try again.") from None
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            raise ProviderError("Ollama returned an invalid or incomplete response.") from None

    def generate(self, system, history, tools, model, timeout, *, title=False, complex_turn=False):
        if model != self.config["OLLAMA_MODEL"]:
            raise ValueError("Use the configured Ollama model.")
        output = 32 if title else 560
        think = bool(not title and complex_turn and self.config["OLLAMA_THINK"])
        history = compact_history(system, history, tools, self.config["OLLAMA_NUM_CTX"], output)
        payload = {"model": model, "messages": native_history(system, history), "stream": True,
                   "think": think, "keep_alive": "5m", "options": {"num_ctx": self.config["OLLAMA_NUM_CTX"],
                   "num_predict": output, "temperature": 0.2}}
        if tools:
            payload["tools"] = [{"type": "function", "function": tool} for tool in tools]
        return self.call("/api/chat", payload, timeout, lambda response: chat_reply(response, model))

    def embed(self, texts, task):
        prefix = {"RETRIEVAL_DOCUMENT": "search_document: ", "RETRIEVAL_QUERY": "search_query: "}[task]
        model = self.config["EMBEDDING_MODEL"]
        payload = {"model": model, "input": [prefix + text for text in texts], "truncate": False,
                   "keep_alive": "5m"}

        async def parse(response):
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 512_000:
                    raise ValueError
            result = json.loads(data)
            vectors = result["embeddings"]
            if result["model"] != model or len(vectors) != len(texts):
                raise ValueError
            if not all(isinstance(v, list) and all(type(n) in (int, float) for n in v) for v in vectors):
                raise ValueError
            return [normalize_vector(vector) for vector in vectors]

        return self.call("/api/embed", payload, self.config["OLLAMA_TIMEOUT"], parse)


async def bounded_lines(response):
    buffer = b""
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > 512_000:
            raise ValueError
        lines = (buffer + chunk).split(b"\n")
        buffer = lines.pop()
        for line in lines:
            yield line.strip()
    if buffer.strip():
        yield buffer.strip()


async def chat_reply(response, model):
    parts, calls, ids = [], [], set()
    final = None
    async for line in bounded_lines(response):
        check_cancelled()
        if not line:
            continue
        if final is not None:
            raise ValueError
        row = json.loads(line)
        if "error" in row:
            detail = str(row["error"]).lower()
            if "context" in detail:
                raise ProviderError("Ollama reached its context limit. Narrow the request or start a fresh conversation.")
            raise ProviderError("Ollama could not finish generating this reply.")
        if row["model"] != model or type(row["done"]) is not bool:
            raise ValueError
        message = row["message"]
        if message["role"] != "assistant" or not isinstance(message.get("content", ""), str):
            raise ValueError
        parts.append(message.get("content", ""))
        raw_calls = message.get("tool_calls", [])
        try:
            if not isinstance(raw_calls, list) or len(calls) + len(raw_calls) > 8:
                raise ValueError
            for call in raw_calls:
                identity = call["id"] if "id" in call else uuid4().hex
                function = call["function"]
                name, args = function["name"], function["arguments"]
                if (not IDENTIFIER.fullmatch(identity) or identity in ids or not IDENTIFIER.fullmatch(name)
                        or not isinstance(args, dict)):
                    raise ValueError
                ids.add(identity)
                calls.append({"id": identity, "type": "function",
                              "function": {"name": name, "arguments": json.dumps(args, allow_nan=False)}})
        except (TypeError, KeyError, ValueError, RecursionError):
            raise InvalidToolRequest("Ollama returned an invalid tool request. Try a narrower request.") from None
        if row["done"]:
            final = row
    if final is None:
        raise ValueError
    metrics = {key: final[key] for key in (
        "prompt_eval_count", "eval_count", "total_duration", "load_duration", "prompt_eval_duration", "eval_duration"
    ) if type(final.get(key)) is int and 0 <= final[key] <= 10**12}
    tokens = sum(min(metrics.get(key, 0), 2_000_000) for key in ("prompt_eval_count", "eval_count"))
    if final.get("done_reason") == "length":
        raise ProviderError("Ollama reached its output or context limit. Try a narrower request.", tokens=tokens)
    if final.get("done_reason") not in (None, "stop"):
        raise ValueError
    text = re.sub(r"<think\b[^>]*>.*?(?:</think\s*>|\Z)", "", "".join(parts),
                  flags=re.I | re.S).replace("\x00", "").strip()
    text.encode("utf-8")
    if not (text or calls):
        raise ValueError
    return Reply(text, tokens, calls, metrics)
