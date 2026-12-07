"""Opt-in, loopback-only comparison harness. It can also be copied to the foundation commit."""
import math
import os
from collections import Counter
from contextlib import contextmanager
from statistics import median
from time import perf_counter, sleep
from uuid import uuid4

import psycopg
import pytest

from conftest import ScriptedProvider, form, login, send
from workspace import agent, auth, create_app, db, knowledge, quota, views

pytestmark = pytest.mark.skipif(os.getenv("M06_BENCHMARK") != "1", reason="Opt-in benchmark")


def test_performance_benchmark(local_env, accounts, monkeypatch):
    db_rtt = float(os.getenv("M06_BENCH_DB_MS", "8")) / 1000
    connect_rtt = 3 * db_rtt
    auth_rtt, model_rtt = 0.012, 0.060
    actor = accounts[0]["id"]
    counters = None

    def observe(label, operation, delay=0):
        if counters is None:
            return operation()
        start = perf_counter()
        counters[label] += 1
        try:
            if delay:
                sleep(delay)
            return operation()
        finally:
            counters[label + "_ms"] += (perf_counter() - start) * 1000

    physical = psycopg.Connection.connect
    def connect(*args, **kwargs):
        return observe("physical", lambda: physical(*args, **kwargs), connect_rtt)
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(psycopg.Connection, "connect", staticmethod(connect))

    execute = psycopg.Connection.execute
    def measured_execute(conn, statement, *args, **kwargs):
        if counters is not None and isinstance(statement, str) and (
                "set_config(" in statement or statement.lower().startswith("set local ")):
            counters["setup"] += 1
        return observe("sql", lambda: execute(conn, statement, *args, **kwargs), db_rtt)
    monkeypatch.setattr(psycopg.Connection, "execute", measured_execute)

    @contextmanager
    def count_context(context, metric, *args, **kwargs):
        manager = context(*args, **kwargs)
        # Keep normal rollback and exception propagation of the wrapped context.
        with timed_entry(manager, metric) as result:
            yield result

    @contextmanager
    def timed_entry(manager, metric):
        entered = observe(metric, manager.__enter__)
        try:
            yield entered
        except BaseException as exc:
            if not manager.__exit__(type(exc), exc, exc.__traceback__):
                raise
        else:
            manager.__exit__(None, None, None)

    for name, modules, metric in (
        ("transaction", (db, agent, quota, knowledge, views), "transactions"),
        ("turn_lock", (db, agent, knowledge), "leases"),
        ("checkout", (db,), "checkouts"),
    ):
        original = getattr(db, name, None)
        if original:
            for module in modules:
                if hasattr(module, name):
                    monkeypatch.setattr(module, name,
                        lambda *a, _fn=original, _metric=metric, **kw: count_context(_fn, _metric, *a, **kw))

    auth_request = auth.auth_request
    monkeypatch.setattr(auth, "auth_request", lambda *a, **kw: observe(
        "auth", lambda: auth_request(*a, **kw), auth_rtt))

    class TimedProvider(ScriptedProvider):
        def generate(self, *args):
            call = super().generate
            return observe("generation", lambda: call(*args), model_rtt)

    provider = TimedProvider()

    def new_app():
        return create_app(dict(TESTING=True, DATABASE_URL=local_env["M06_TEST_DB"],
            SUPABASE_URL=local_env["M06_TEST_URL"], SUPABASE_PUBLISHABLE_KEY=local_env["M06_TEST_PUBLISHABLE"],
            SECRET_KEY="test-only-benchmark", AI_ENABLED=True, PROVIDER_FACTORY=lambda: provider,
            AI_APP_MINUTE_CAP=10000, AI_APP_DAILY_CAP=100000, AI_USER_DAILY_CAP=1000))

    def close(app):
        resources = app.extensions.get("workspace_connections")
        if resources:
            resources.close()

    warm = new_app()
    client = login(warm, accounts[0])
    cookies = {key: client.get_cookie(key).value for key in ("workspace_csrf", "workspace_access")}
    with warm.app_context(), db.transaction(actor) as store:
        project = store.insert("projects", title="Synthetic benchmark project")["id"]
        thread = store.insert("conversations", title="Synthetic benchmark thread", project_id=project)["id"]
        store.execute("""insert into workspace_private.settings(owner_id,ai_allowed,share_context,auto_memory)
                         values (%s,true,true,true)""", (actor,))
        run_ids = []
        for number in range(8):
            user = store.insert("messages", conversation_id=thread, role="user", body=f"Question {number}")
            reply = store.insert("messages", conversation_id=thread, role="assistant", body=f"Reply {number}")
            run = store.insert("runs", conversation_id=thread, request_id=uuid4(), user_message_id=user["id"],
                               assistant_message_id=reply["id"], mode="discuss", status="completed")
            run_ids.append(run["id"])
            agent.add_event(store, run["id"], "tool", {"name": "current_time", "result": {"timezone": "UTC"}})
        for index in range(10):
            store.insert("tasks", project_id=project, title=f"Existing task {index}")

    def exercise(name, browser, app):
        if name == "navigation":
            response = browser.get(f"/projects/{project}?tab=tasks")
        elif name == "manual_task_redirect":
            response = form(browser, "/tasks", {"title": "Benchmark create", "project_id": str(project),
                            "return": "project"}, follow_redirects=True)
        elif name == "conversation":
            response = browser.get(f"/assistant?chat={thread}")
        elif name == "history_8_expansions":
            if "pages.history_runs" in app.view_functions:
                response = browser.get(f"/api/conversations/{thread}/runs",
                                       query_string=[("id", rid) for rid in run_ids])
                counters["history_requests"] += 1
                assert len(response.json["runs"]) == 8
            else:
                for rid in run_ids:
                    response = browser.get(f"/api/runs/{rid}")
                    counters["history_requests"] += 1
                    assert response.status_code == 200
        else:
            if name == "tool_turn":
                provider.call("current_time")
            response = send(browser, "Synthetic benchmark question", project=project, chat=thread)
            assert response.json["status"] == "completed"
        assert response.status_code == 200

    columns = ("wall_ms", "auth", "auth_ms", "physical", "physical_ms", "checkouts", "checkouts_ms",
               "transactions", "leases", "sql", "setup", "sql_ms", "generation", "generation_ms", "history_requests")
    baseline = "checkout" not in vars(db)
    print(f"\nArtificial delay: {db_rtt*1000:g} ms/execute, {connect_rtt*1000:g} ms/connect, "
          f"{auth_rtt*1000:g} ms/Auth, {model_rtt*1000:g} ms/fake generation. No WAN, TLS or browser rendering.")
    print("temperature,operation,samples,p95_wall_ms," + ",".join(columns))
    for name in ("navigation", "manual_task_redirect", "conversation", "history_8_expansions", "one_call_turn", "tool_turn"):
        for temperature, samples in (("cold", 7), ("warm", 20)):
            rows = []
            for _ in range(samples):
                app = new_app() if temperature == "cold" else warm
                browser = app.test_client()
                for key, value in cookies.items():
                    browser.set_cookie(key, value)
                counters = Counter()
                start = perf_counter()
                exercise(name, browser, app)
                counters["wall_ms"] = (perf_counter() - start) * 1000
                if baseline:
                    counters["checkouts"] = counters["physical"]
                    counters["checkouts_ms"] = counters["physical_ms"]
                rows.append(counters)
                counters = None
                if name == "manual_task_redirect":
                    with app.app_context(), db.transaction(actor) as store:
                        store.execute("delete from tasks where title='Benchmark create'")
                if temperature == "cold":
                    close(app)
            p95 = sorted(row["wall_ms"] for row in rows)[math.ceil(.95*samples)-1] if samples >= 20 else None
            print(f"{temperature},{name},{samples},{round(p95,1) if p95 else ''}," +
                  ",".join(f"{median(row[key] for row in rows):.1f}" for key in columns))
    close(warm)
