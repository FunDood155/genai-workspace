"""Exercise the controller with scripted Gemini turns, isolated SQLite and test forecasts."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from dotenv import load_dotenv
from google.genai import types
import httpx2

from services.agent import Agent
from services.database import StateError, Store
from services.gemini import Gemini, Turn
from services.weather import WeatherError, forecast, get_weather

ROOT = Path(__file__).resolve().parents[1]


def call(name, arguments, call_id=None, signature=None):
    return types.Part(
        function_call=types.FunctionCall(name=name, args=arguments, id=call_id or uuid4().hex),
        thought_signature=signature,
    )


def tool_turn(*requests):
    return Turn(types.Content(role="model", parts=list(requests)), "", {})


def final(text):
    return Turn(types.Content(role="model", parts=[types.Part(text=text)]), text, {})


def responses(history):
    return [part.function_response.response for part in history[-1].parts if part.function_response]


class Scripted:
    """Deliberate test double. Functions come from fixtures, never from a live model."""
    def __init__(self, *turns):
        self.turns = iter(turns)

    def next(self, history, timeout):
        turn = next(self.turns)
        return turn(history) if callable(turn) else turn


def weather_fixture(chance):
    def transport(request):
        if request.url.host == "geocoding-api.open-meteo.com":
            return httpx2.Response(200, json={"results": [{
                "name": "Coimbatore", "admin1": "Tamil Nadu", "country": "India",
                "latitude": 11.0, "longitude": 77.0, "timezone": "Asia/Kolkata",
            }]})
        if chance == "error":
            return httpx2.Response(503)
        assert request.url.host == "api.open-meteo.com"
        day = request.url.params["start_date"]
        return httpx2.Response(200, json={"daily": {
            "time": [day], "temperature_2m_min": [22], "temperature_2m_max": [31],
            "precipitation_probability_max": [chance],
        }})

    def get(args, timeout):
        with httpx2.Client(transport=httpx2.MockTransport(transport)) as client:
            return forecast(client, **args, timeout=timeout,
                            now=lambda: datetime(2026, 12, 6, 12, tzinfo=timezone.utc))
    return get


def start(store, provider, prompt, weather=get_weather):
    agent = Agent(store, provider, weather)
    return agent, agent.start(prompt, str(uuid4()))


def decide(agent, run, decision="approve"):
    assert run["status"] == "awaiting_approval", run["status"]
    return agent.decide(run["id"], run["approval"]["id"], decision)


def results(run):
    return [event["data"] for event in run["events"] if event["kind"] == "tool_result"]


def run_gst(store):
    def after(history):
        gst, total = [item["result"]["value"] for item in responses(history)]
        assert (gst, total) == ("450", "2950")
        return final(f"GST {gst}. Total {total}.")
    provider = Scripted(tool_turn(
        call("calculate", {"expression": "2500*18%"}),
        call("calculate", {"expression": "2500+2500*18%"}),
    ), after)
    _, run = start(store, provider, "Calculate 18% GST on 2500 and give the total")
    assert run["status"] == "completed" and run["summary"] == "GST 450. Total 2950."


def run_clock(store):
    def after(history):
        result = responses(history)[0]["result"]
        assert result["timezone"] == "Asia/Kolkata"
        assert datetime.fromisoformat(result["datetime"]).utcoffset().total_seconds() == 19800
        return final("The clock tool returned Asia/Kolkata time.")
    _, run = start(store, Scripted(tool_turn(call("get_datetime", {})), after),
                   "What time is it in Asia/Kolkata?")
    assert run["status"] == "completed"


def run_tasks(store):
    prompt = "Create a task to finish the internship capstone"
    def provider():
        return Scripted(tool_turn(call("create_task", {"title": "Finish the internship capstone"})),
                        lambda history: final("Saved." if responses(history)[0]["ok"] else "Rejected."))
    agent, pending = start(store, provider(), prompt)
    assert store.tasks() == []
    assert decide(agent, pending, "reject")["status"] == "completed"
    assert store.tasks() == []
    agent, pending = start(store, provider(), prompt)
    approved = decide(agent, pending)
    record = store.tasks()[0]
    assert approved["status"] == "completed" and record["status"] == "pending"
    try:
        decide(agent, pending)
    except StateError:
        assert len(store.tasks()) == 1
    else:
        raise AssertionError("Approval replay was incorrectly accepted")
    def then_complete(history):
        task = responses(history)[0]["result"]["tasks"][0]
        assert task["id"] == record["id"]
        return tool_turn(call("complete_task", {"task_id": task["id"]}))
    provider = Scripted(tool_turn(call("list_tasks", {"status": "pending"})), then_complete, final("Completed."))
    agent, pending = start(store, provider, "Show pending tasks, then mark the internship task complete")
    assert pending["approval"]["arguments"]["task_id"] == record["id"]
    decide(agent, pending)
    assert store.tasks()[0]["status"] == "completed"
    provider = Scripted(tool_turn(call("complete_task", {"task_id": record["id"]})), final("Already completed."))
    agent, pending = start(store, provider, "Mark that task done again")
    assert results(decide(agent, pending))[-1]["result"]["already_completed"]


def run_note(store):
    def after(history):
        total = responses(history)[0]["result"]["value"]
        assert total == "2950"
        return tool_turn(call("create_note", {"title": "GST total", "content": total}))
    provider = Scripted(tool_turn(call("calculate", {"expression": "2500 + 2500 * 18%"})), after, final("Note saved."))
    agent, pending = start(store, provider, "Calculate 18% GST on 2500, then save the total as a note")
    assert pending["approval"]["arguments"]["content"] == "2950" and store.notes() == []
    assert decide(agent, pending)["status"] == "completed"
    assert store.notes(keyword="GST")[0]["content"] == "2950"


def run_memory(store):
    provider = Scripted(tool_turn(call("remember_preference", {"key": "Programming language", "value": "Python"})),
                        final("Preference saved."))
    agent, pending = start(store, provider, "Remember that my preferred programming language is Python")
    assert store.preferences() == []
    decide(agent, pending)
    store.close()
    with_store = Store(store.path)
    try:
        def verify(history):
            memory = json.loads(history[0].parts[0].text)["untrusted_matching_preferences"]
            assert memory == [{"key": "Programming language", "value": "Python"}]
            return tool_turn(call("list_preferences", {"keyword": "language"}))
        provider = Scripted(verify, lambda history: final(responses(history)[0]["result"]["preferences"][0]["value"]))
        _, run = start(with_store, provider, "Which language do I prefer?")
        assert run["summary"] == "Python"
    finally:
        with_store.close()


def run_weather(store, chance):
    def after(history):
        tool_result = responses(history)[0]
        probability = tool_result.get("result", {}).get("precipitation_probability_max_pct")
        if probability is not None:
            assert tool_result["result"]["date"] == "2026-12-07"
            assert tool_result["result"]["timezone"] == "Asia/Kolkata"
            assert probability == chance
        if probability is not None and probability >= 50:
            return tool_turn(call("create_task", {"title": "Carry an umbrella", "minimum_rain_probability": 50}))
        return final("No task proposed.")
    script = Scripted(tool_turn(call("get_weather", {"location": "Coimbatore", "day": "tomorrow"})),
                      after, final("Approved task saved."))
    agent, run = start(store, script,
        "Check tomorrow's weather in Coimbatore and create an umbrella task if rain chance is at least 50%",
        weather_fixture(chance))
    assert store.tasks() == []
    if chance == 70:
        assert run["approval"]["arguments"]["minimum_rain_probability"] == 50
        assert decide(agent, run)["status"] == "completed" and store.tasks()[0]["title"] == "Carry an umbrella"
    else:
        assert run["status"] == "completed" and run["approval"] is None


def run_guard(store):
    fixture = Scripted(
        tool_turn(call("get_weather", {"location": "Coimbatore"})),
        tool_turn(call("create_task", {"title": "Carry an umbrella", "minimum_rain_probability": 50})),
        final("No write."),
    )
    _, run = start(store, fixture, "Conditional weather task", weather_fixture(30))
    assert results(run)[-1]["error"]["code"] == "weather_condition_false" and not store.tasks()


CASES = {
    "GST with multiple native calls": run_gst,
    "Asia/Kolkata clock": run_clock,
    "Approval, rejection, replay and task completion": run_tasks,
    "Calculator-to-note dependency": run_note,
    "Relevant preference after restart": run_memory,
    "Conditional weather at 70%": lambda store: run_weather(store, 70),
    "Conditional weather at 30%": lambda store: run_weather(store, 30),
    "Conditional weather with missing probability": lambda store: run_weather(store, None),
    "Conditional weather with failed API": lambda store: run_weather(store, "error"),
    "Controller rejects false-condition write proposal": run_guard,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Opt in to one bounded Gemini calculator run.")
    parser.add_argument("--live-weather", action="store_true", help="Opt in to one Open-Meteo forecast workflow.")
    args = parser.parse_args()
    passed = 0
    for name, case in CASES.items():
        with TemporaryDirectory(prefix="agent-eval-") as directory:
            store = Store(Path(directory) / "agent.sqlite3")
            try:
                case(store)
                print(f"PASS [mocked Gemini] {name}")
                passed += 1
            except Exception as error:
                print(f"FAIL [mocked Gemini] {name} ({type(error).__name__})")
            finally:
                store.close()
    print(f"Mocked scenarios passed: {passed}/{len(CASES)}")
    if args.live_weather:
        try:
            print("Live Open-Meteo:", get_weather({
                "location": "Coimbatore", "day": "tomorrow", "country_code": "IN", "region": None,
            }, 18))
        except WeatherError as error:
            print(f"Live Open-Meteo: unavailable ({error.code}): {error}")
    if args.live:
        load_dotenv(ROOT / ".env")
        key = os.getenv("GEMINI_API_KEY", "").strip()
        if not key or os.getenv("AI_ENABLED", "").lower() != "true":
            print("Live Gemini NOT RUN. Configure a dedicated free-tier key and enable AI locally.")
        else:
            with TemporaryDirectory(prefix="agent-live-") as directory:
                store = Store(Path(directory) / "agent.sqlite3")
                try:
                    _, run = start(store, Gemini(key), "Calculate 18% GST on 2500 and give the total. Read-only.")
                    print("Live Gemini status:", run["status"], "summary:", run["summary"])
                    print("Tool results:", results(run))
                finally:
                    store.close()
    if passed != len(CASES):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
