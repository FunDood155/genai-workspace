import json
from collections import deque
from time import monotonic
from uuid import UUID

import httpx
import pytest
from werkzeug.exceptions import Forbidden, ServiceUnavailable, TooManyRequests

from conftest import post_json, send, tool_call
from workspace import create_app
from workspace import agent, knowledge
from workspace.db import transaction
from workspace.model_router import GENERATION_MODELS, HEAVY_MODEL, LIGHT_MODELS, Route, route_turn
from workspace.models import Turn
from workspace.provider import DIMENSION, GROQ_CHAT_URL, GeminiEmbeddings, Groq, InvalidToolRequest, ModelUnavailable, ProviderError
from workspace.quota import allowed


@pytest.mark.parametrize(("mode", "prompt", "light"), [
    ("discuss", "Hi", True),
    ("discuss", "What is an iterable?", True),
    ("discuss", "How do I start a timer?", True),
    ("discuss", "Summarize this note", True),
    ("discuss", "List my pending tasks", True),
    ("act", "Create a task to revise loops tomorrow", True),
    ("act", "Add tasks: review loops; read chapter three", True),
    ("act", "Create a project", True),
    ("discuss", "Remember that I prefer practical examples", True),
    ("plan", "Hi", False),
    ("discuss", "Debug it", False),
    ("discuss", "Design a two-week learning roadmap with dependencies and tradeoffs", False),
    ("act", "Investigate a failing multi-step workflow and plan recovery", False),
    ("act", "Review multiple dependent tasks and knowledge sources and create a coordinated plan", False),
    ("act", "List my tasks and then update the first", False),
    ("act", "Do that again", False),
])
def test_local_routing(mode, prompt, light):
    route = route_turn(mode, prompt, UUID(int=18), 0)
    assert route.model in (LIGHT_MODELS if light else (HEAVY_MODEL,))
    assert route == route_turn(mode, prompt, UUID(int=18), 0)
    assert route_turn(mode, prompt, UUID(int=18), 10_000).model == HEAVY_MODEL


def test_balanced_routine_models():
    selected = [route_turn("act", "List tasks", UUID(int=n), 100).model for n in range(256)]
    assert set(selected) == set(LIGHT_MODELS)
    assert all(95 <= selected.count(model) <= 161 for model in LIGHT_MODELS)


def completion(text=None, calls=None, tokens=19):
    return {"choices": [{"message": {"role": "assistant", "content": text, "tool_calls": calls,
                                      "reasoning": "private reasoning", "reasoning_content": "private reasoning"},
                         "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"total_tokens": tokens}}


def mock_http(app, service, monkeypatch, responses):
    requests = []
    responses = deque(responses)

    def respond(request):
        requests.append(request)
        response = responses.popleft()
        if isinstance(response, Exception):
            raise response
        return response

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setitem(app.extensions["workspace_connections"]._http, service, client)
    return requests


@pytest.mark.parametrize("model", sorted(GENERATION_MODELS))
def test_native_wire_and_continuation(model, monkeypatch):
    app = create_app({"GROQ_API_KEY": "synthetic-key"})
    calls = [tool_call("current_time", {}, "tool-1")]
    if model == LIGHT_MODELS[1]:
        calls.append(tool_call("list_tasks", {"status": "todo"}, "tool-2"))
    requests = mock_http(app, "groq", monkeypatch, [
        httpx.Response(200, json=completion(calls=calls)),
        httpx.Response(200, json=completion("<think>Never expose this.</think>Visible.")),
    ])
    tools = agent.declare({"current_time", "list_tasks"})
    history = [{"role": "user", "content": "Earlier question"},
               {"role": "assistant", "content": "Earlier answer"},
               {"role": "user", "content": "List tasks and show the current time"}]
    with app.app_context():
        provider = Groq()
        reply = provider.generate("System", history, tools, model, 7)
        assert reply.text == "" and reply.calls == calls and reply.tokens == 19
        tool_results = [{"role": "tool", "tool_call_id": call["id"], "name": call["function"]["name"],
                         "content": '{"result": "Ok"}'} for call in calls]
        reply = provider.generate("System", [*history, reply.message, *tool_results], [], model, 7)
        assert reply.text == "Visible." and not reply.calls
    first, second = [json.loads(request.content) for request in requests]
    assert all(str(request.url) == GROQ_CHAT_URL for request in requests)
    assert requests[0].headers["Authorization"] == "Bearer synthetic-key"
    assert first["model"] == second["model"] == model
    assert first["messages"] == [{"role": "system", "content": "System"}, *history]
    assert first["reasoning_format"] == "hidden"
    assert first["tools"] == [{"type": "function", "function": tool} for tool in tools]
    assert first["tool_choice"] == "auto" and "parallel_tool_calls" not in first
    assert "tools" not in second and "tool_choice" not in second
    assert second["messages"][4:] == [{"role": "assistant", "content": None, "tool_calls": calls}, *tool_results]
    assert b"private reasoning" not in requests[1].content


@pytest.mark.parametrize(("response", "error", "fragment"), [
    (httpx.Response(401, text="synthetic secret"), ProviderError, "API key"),
    (httpx.Response(403, text="synthetic secret"), ProviderError, "permissions"),
    (httpx.Response(403, json={"error": {"message": f"{LIGHT_MODELS[1]} is blocked"}}), ModelUnavailable, "unavailable"),
    (httpx.Response(403, json={"error": {"code": "model_permission_blocked_project"}}),
     ModelUnavailable, "unavailable"),
    (httpx.Response(403, json={"error": {"code": "model_permission_blocked_org"}}),
     ModelUnavailable, "unavailable"),
    (httpx.Response(404, json={"error": {"code": "model_not_found"}}), ModelUnavailable, "unavailable"),
    (httpx.Response(400, json={"error": {"message": f"Feature not supported by {LIGHT_MODELS[1]}"}}),
     ProviderError, "could not process"),
    (httpx.Response(400, json={"error": {"code": "tool_use_failed", "failed_generation": "synthetic secret"}}),
     InvalidToolRequest, "invalid tool request"),
    (httpx.Response(429, text="synthetic secret"), ProviderError, "rate limit"),
    (httpx.Response(503, text="synthetic secret"), ProviderError, "temporarily unavailable"),
    (httpx.ReadTimeout("synthetic secret"), ProviderError, "timed out"),
    (httpx.Response(200, text="<html>synthetic secret</html>"), ProviderError, "usable reply"),
    (httpx.Response(200, json=completion()), ProviderError, "usable reply"),
    (httpx.Response(200, json=completion(calls=[tool_call("current_time", {}, "dup")] * 2)),
     ProviderError, "usable reply"),
])
def test_provider_failures_are_safe(response, error, fragment, monkeypatch):
    app = create_app({"GROQ_API_KEY": "synthetic-key"})
    requests = mock_http(app, "groq", monkeypatch, [response])
    with app.app_context():
        with pytest.raises(error, match=fragment) as failure:
            Groq().generate("System", [], [], LIGHT_MODELS[1], 7)
        assert type(failure.value) is error
        assert "synthetic secret" not in str(failure.value)
        with pytest.raises(ValueError, match="allowlisted"):
            Groq().generate("System", [], [], "arbitrary-model", 7)
    assert len(requests) == 1


def test_private_config_and_embedding_wire(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "legacy/model")
    monkeypatch.setenv("GROQ_API_KEY", "  synthetic-groq  ")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    app = create_app({"AI_ENABLED": True})
    settings = {"ai_allowed": True, "share_context": True}
    with app.app_context():
        assert app.config["GROQ_API_KEY"] == "synthetic-groq"
        allowed(settings)
        with pytest.raises(ServiceUnavailable, match="optional Gemini"):
            allowed(settings, context=True, embedding=True)
        app.config["GEMINI_API_KEY"] = "synthetic-embedding"
        allowed(settings, context=True, embedding=True)
        with pytest.raises(Forbidden, match="saved context"):
            allowed(settings | {"share_context": False}, context=True, embedding=True)
        requests = mock_http(app, "gemini", monkeypatch, [
            httpx.Response(200, json={"embeddings": [{"values": [2] + [0] * (DIMENSION - 1)}]}),
        ])
        assert GeminiEmbeddings().embed(["sample"], "RETRIEVAL_QUERY") == [[1] + [0] * (DIMENSION - 1)]
        app.config["GROQ_API_KEY"] = ""
        with pytest.raises(ServiceUnavailable, match="Groq API key"):
            allowed(settings)
        app.config["AI_ENABLED"] = False
        with pytest.raises(ServiceUnavailable, match="disabled"):
            allowed(settings, context=True, embedding=True)
    request = requests[0]
    assert request.url.path.endswith("/gemini-embedding-001:batchEmbedContents")
    assert request.headers["x-goog-api-key"] == "synthetic-embedding"
    assert json.loads(request.content)["requests"][0]["outputDimensionality"] == 768


@pytest.mark.parametrize(("model", "first", "blocking", "attempted"), [
    (LIGHT_MODELS[1], "unavailable", False, [LIGHT_MODELS[1], LIGHT_MODELS[0]]),
    (LIGHT_MODELS[0], "unavailable", False, [LIGHT_MODELS[0], LIGHT_MODELS[1]]),
    (HEAVY_MODEL, "unavailable", False, [HEAVY_MODEL]),
    (LIGHT_MODELS[1], "unavailable", True, [LIGHT_MODELS[1]]),
    (LIGHT_MODELS[1], "rate limit", False, [LIGHT_MODELS[1]]),
])
def test_only_unavailable_light_model_switches(monkeypatch, model, first, blocking, attempted):
    app = create_app({"AI_ENABLED": True, "GROQ_API_KEY": "synthetic"})
    failure_code = 404 if first == "unavailable" else 429
    requests = mock_http(app, "groq", monkeypatch, [
        httpx.Response(failure_code, json={"error": {"code": "model_not_found"}}),
        httpx.Response(200, json=completion("Yes.")),
    ])
    reservations = []

    def reserve(*args, **kwargs):
        if blocking and reservations:
            raise TooManyRequests("Workspace AI limit reached.")
        reservations.append(kwargs["route"]["model"])

    monkeypatch.setattr(agent, "reserve", reserve)
    turn = Turn(request_id=UUID(int=1), message="Hi", mode="discuss", temporary=True)
    with app.app_context():
        result, tokens = agent.generate("actor", turn, None, None, None, [], set(), "system",
                                        monotonic() + 10, False, Route(model, "test reason"))
    assert [json.loads(request.content)["model"] for request in requests] == reservations == attempted
    assert result["status"] == ("completed" if len(attempted) == 2 else "failed")
    assert tokens == (19 if len(attempted) == 2 else 0)


@pytest.mark.parametrize("arguments", ["[]", "{", '{"title":"first","title":"second"}', '{"v":NaN}'])
def test_malformed_arguments_are_rejected(arguments):
    with pytest.raises(ValueError):
        agent.tool_arguments(arguments)


def test_real_adapter_run_serial_tools_keyword_fallback_and_safe_failure(app, signed, ready, monkeypatch):
    app.config.update(PROVIDER_FACTORY=None, EMBEDDING_FACTORY=None, GROQ_API_KEY="synthetic", GEMINI_API_KEY="")
    initial, qwen = LIGHT_MODELS
    monkeypatch.setattr(agent, "route_turn", lambda *args: Route(initial, "Routine request"))
    bad = tool_call("create_tasks", {}, "bad")
    bad["function"]["arguments"] = "{"
    responses = [
        httpx.Response(404, json={"error": {"code": "model_not_found"}}),
        httpx.Response(200, json=completion(calls=[
            tool_call("search_knowledge", {"query": "session"}, "search"),
            tool_call("create_tasks", {"tasks": [{"title": "Migration check"}]}, "create"),
            tool_call("unsupported_change", {}, "unknown"),
            bad,
        ])),
        httpx.Response(404, json={"error": {"code": "model_not_found"}}),
    ]
    requests = mock_http(app, "groq", monkeypatch, responses)
    client = signed[0]
    with app.app_context(), transaction(ready) as db:
        knowledge.upload(db, None, "Synthetic.txt", b"Session checks")
        db.execute("update workspace_private.settings set action_policy='low_risk' where owner_id=%s", (ready,))
    assert b"The Groq assistant is available." in client.get("/settings").data
    request_id = str(UUID(int=7))
    result = send(client, "Create task Migration check", mode="act", allow_auto=True, request_id=request_id)
    assert result.status_code == 200
    assert result.json["status"] == "failed"
    assert "Review execution details" in result.json["html"]
    assert result.json["model_calls"] == 3 and result.json["provider_tokens"] == 19
    assert [json.loads(request.content)["model"] for request in requests] == [initial, qwen, qwen]
    tool_messages = json.loads(requests[2].content)["messages"][-4:]
    assert [item["tool_call_id"] for item in tool_messages] == ["search", "create", "unknown", "bad"]
    assert [item["name"] for item in tool_messages] == ["search_knowledge", "create_tasks", "unsupported_change", "create_tasks"]
    search, create, unknown, malformed = [json.loads(item["content"])["result"] for item in tool_messages]
    assert search["mode"] == "keyword" and "optional Gemini" in search["fallback"]
    assert search["passages"][0]["title"] == "Synthetic.txt"
    assert [create["status"], unknown["status"], malformed["status"]] == ["saved", "denied", "failed"]
    events = result.json["events"]
    assert [item["detail"]["model"] for item in events if item["kind"] == "model_attempt"] == [
        initial, qwen, qwen,
    ]
    assert [item["detail"]["model"] for item in events if item["kind"] == "model_response"] == [qwen]
    replay = post_json(client, "/api/turns", {"request_id": request_id, "message": "Create task Migration check",
                                               "mode": "act", "allow_auto": True})
    assert replay.json["id"] == result.json["id"] and len(requests) == 3
    with app.app_context(), transaction(ready) as db:
        assert len(db.all("select id from tasks where title='Migration check'")) == 1
        assert db.one("select used from workspace_private.user_budget")["used"] == 3
