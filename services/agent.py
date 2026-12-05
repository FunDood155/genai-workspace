"""Bounded model-directed loop with explicit, individual write decisions."""
from dataclasses import dataclass, field
import re
from threading import Lock
from time import monotonic

from google.genai import types

from services.database import StateError, problem
from services.gemini import ProviderError, tool_response, user_turn
from services.tools import REGISTRY, read, validate
from services.weather import get_weather

MODEL_LIMIT = 6
TOOL_LIMIT = 8
ACTIVE_LIMIT = 90
PROVIDER_TIMEOUT = 20
READ_TOOLS = {name for name, tool in REGISTRY.items() if not tool.write}


@dataclass
class Session:
    history: list
    calls: list = field(default_factory=list)
    responses: list = field(default_factory=list)
    rejected: list = field(default_factory=list)
    weather_seen: bool = False
    rain_chance: int | float | None = None
    active_seconds: float = 0
    usage: dict = field(default_factory=dict)
    started_at: float = 0
    has_reads: bool = False
    write_failed: bool = False

    def elapsed(self):
        return self.active_seconds + monotonic() - self.started_at


class Agent:
    def __init__(self, store, provider, weather=get_weather):
        self.store = store
        self.provider = provider
        self.weather = weather
        self.sessions = {}
        self.action_lock = Lock()

    def _locked(self):
        if not self.action_lock.acquire(blocking=False):
            raise StateError("The agent is busy. Wait for the current action to return.")

    def start(self, prompt, request_id):
        self._locked()
        try:
            run_id, fresh = self.store.start(prompt, request_id)
            if fresh:
                memory = self.store.relevant_memory(prompt)
                self.sessions[run_id] = Session([user_turn(prompt, memory)])
                self.store.record(run_id, "memory_loaded", data={"preference_keys": [entry["key"] for entry in memory]})
                self.advance(run_id)
            return self.store.view(run_id)
        finally:
            self.action_lock.release()

    def decide(self, run_id, approval_id, decision):
        self._locked()
        try:
            session = self.sessions.get(run_id)
            if not session or not session.calls:
                raise StateError("This run no longer has a pending continuation. Start a fresh run if needed.")
            # Applying the stored arguments, consuming the approval and writing the trace
            # happen inside one SQLite transaction.
            started_at = monotonic()
            result = self.store.decide(run_id, approval_id, decision, self.store.write)
            session.active_seconds += monotonic() - started_at
            session.write_failed |= not result["ok"]
            call = session.calls.pop(0)
            if decision == "reject":
                _, args, _ = validate(call.name, call.args if call.args is not None else {})
                session.rejected.append((call.name, args))
            session.responses.append(tool_response(call, result))
            self.advance(run_id)
            return self.store.view(run_id)
        finally:
            self.action_lock.release()

    def cancel(self, run_id):
        self.store.end(run_id, "cancelled", "Run cancelled. Review the trace for any actions that already finished.")
        # If a provider call is in flight, advance() performs cleanup after it returns.
        if self.action_lock.acquire(blocking=False):
            self.sessions.pop(run_id, None)
            self.action_lock.release()
        return self.store.view(run_id)

    def advance(self, run_id):
        session = self.sessions[run_id]
        session.started_at = monotonic()
        try:
            self._drive(run_id, session)
        except ProviderError as error:
            self.store.end(run_id, "failed", str(error))
        except Exception:
            self.store.end(run_id, "failed", "The agent could not finish this run. Review the recorded actions.")
        finally:
            session.active_seconds = session.elapsed()
            self.store.save_stats(run_id, round(session.active_seconds * 1000), session.usage)
            if self.store.status(run_id) != "awaiting_approval":
                self.sessions.pop(run_id, None)

    def _drive(self, run_id, session):
        while self.store.status(run_id) == "running":
            remaining = ACTIVE_LIMIT - session.elapsed()
            if remaining <= 0:
                self.store.end(run_id, "limit_reached", "The run reached its active time budget.")
                return
            if session.calls:
                if not self._tool(run_id, session, min(PROVIDER_TIMEOUT, remaining)):
                    return
                continue
            if session.responses:
                session.history.append(types.Content(role="user", parts=session.responses))
                session.responses = []
            if not self.store.count(run_id, "model_calls", MODEL_LIMIT):
                self.store.end(run_id, "limit_reached", "The run reached its model-call limit.")
                return
            started = monotonic()
            turn = self.provider.next(session.history, min(PROVIDER_TIMEOUT, remaining))
            for metric, value in turn.usage.items():
                if type(value) is int and value >= 0:
                    previous = session.usage.get(metric, {"tokens": 0, "reported_calls": 0})
                    session.usage[metric] = {"tokens": previous["tokens"] + value,
                                             "reported_calls": previous["reported_calls"] + 1}
            self.store.record(run_id, "model_response", data={"duration_ms": round((monotonic() - started) * 1000)})
            if self.store.status(run_id) != "running":
                return
            if session.elapsed() >= ACTIVE_LIMIT:
                self.store.end(run_id, "limit_reached", "The run reached its active time budget.")
                return
            # Keep the exact role, order, signatures and IDs in memory for Gemini only.
            session.history.append(turn.content)
            session.calls = [part.function_call for part in turn.content.parts if part.function_call is not None]
            if not session.calls:
                if not turn.final:
                    raise ProviderError("Gemini returned neither tool requests nor an answer.")
                final = turn.final[:8000].encode("utf-8", errors="replace").decode("utf-8")
                if session.write_failed:
                    final = "The agent finished with a rejected, blocked, or failed write. Review the verified write results below."
                self.store.end(run_id, "completed", final)
                return
            session.has_reads = any(call.name in READ_TOOLS for call in session.calls)

    def _tool(self, run_id, session, timeout):
        if not self.store.count(run_id, "tool_calls", TOOL_LIMIT):
            self.store.end(run_id, "limit_reached", "The run reached its tool-request limit.")
            return False
        call = session.calls[0]
        if not call.name:
            self.store.record(run_id, "tool_requested", data={"classification": "malformed"})
            self.store.record(run_id, "tool_result", data=problem("malformed_call", "Gemini omitted the tool name."))
            raise ProviderError("Gemini returned a malformed tool request.")
        tool, args, result = validate(call.name, call.args if call.args is not None else {})
        trace_name = call.name if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", call.name) else "(unavailable)"
        classification = "unknown" if tool is None else "write" if tool.write else "read"
        self.store.record(run_id, "tool_requested", trace_name, {
            "classification": classification, "arguments": args,
        })
        started = monotonic()
        if result is None and tool.write:
            result = self._write_blocker(session, call.name, args)
            if result is None:
                self.store.pause(run_id, call.name, args, tool.effect)
                return False
        if result is None:
            try:
                result = read(self.store, call.name, args, timeout, self.weather)
            except Exception:
                result = problem("tool_failed", "The tool could not complete its request.")
        if call.name == "get_weather":
            session.weather_seen = True
            session.rain_chance = result.get("result", {}).get("precipitation_probability_max_pct")
        if classification == "write":
            session.write_failed = True
        self.store.record(run_id, "tool_result", trace_name, {
            **result, "classification": classification, "duration_ms": round((monotonic() - started) * 1000),
        })
        session.responses.append(tool_response(call, result))
        session.calls.pop(0)
        return True

    @staticmethod
    def _write_blocker(session, name, args):
        if (name, args) in session.rejected:
            return problem("approval_rejected", "The user already rejected this exact write in this run.")
        if session.has_reads:
            return problem("read_dependency_pending", "Wait for the read results before making a write proposal.")
        if name == "create_task":
            threshold = args["minimum_rain_probability"]
            if session.weather_seen or threshold is not None:
                if threshold is None or session.rain_chance is None:
                    return problem("weather_condition_unverified",
                                   "A stated threshold and an available forecast probability are required.")
                if session.rain_chance < threshold:
                    return problem("weather_condition_false", "The observed rain probability is below the stated threshold.")
        return None
