from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Event, Thread
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import PoolTimeout
from werkzeug.exceptions import Conflict, TooManyRequests

from conftest import login, post_json, send
from workspace import agent, auth, create_app
from workspace.db import checkout, transaction, turn_lock
from workspace.quota import reserve


@contextmanager
def instance(app, **config):
    child = create_app(dict(app.config) | config)
    try:
        yield child
    finally:
        child.extensions["workspace_connections"].close()


def assert_actor_claims(db, actor):
    claims = db.one("""select current_setting('request.jwt.claim.sub') as sub,
                              current_setting('request.jwt.claims')::jsonb->>'sub' as json_sub""")
    assert claims == {"sub": actor, "json_sub": actor}


def test_pooled_two_user_identity_and_rollback(app, accounts):
    first, second = [user["id"] for user in accounts]
    with instance(app, DB_POOL_SIZE=1) as child, child.app_context():
        resources = child.extensions["workspace_connections"]
        assert not resources._pools
        with transaction(first) as db:
            db.insert("projects", title="First owner's record")
            assert_actor_claims(db, first)
            assert db.one("select current_user as role")["role"] == "workspace_backend"
            assert db.one("""select current_setting('TimeZone') zone,current_setting('statement_timeout') statement,
                             current_setting('lock_timeout') lock,current_setting('search_path') path""") == {
                "zone": "UTC", "statement": "4s", "lock": "2s", "path": "pg_catalog, public, extensions"}
        with pytest.raises(psycopg.errors.DivisionByZero), transaction(first) as db:
            db.insert("projects", title="Must roll back")
            db.execute("select 1/0")
        with checkout() as conn:
            row = conn.execute("""select nullif(current_setting('request.jwt.claim.sub',true),'') as sub,
                                  nullif(current_setting('request.jwt.claims',true),'') as claims""").fetchone()
            assert row == {"sub": None, "claims": None}
        with transaction(second) as db:
            assert_actor_claims(db, second)
            assert db.all("select title from projects") == []
            db.insert("projects", title="Second owner's record")
        with transaction(first) as db:
            assert db.all("select title from projects") == [{"title": "First owner's record"}]
        pool = resources.database("work")
        assert pool.get_stats()["connections_num"] == 1
    assert pool.closed


def test_checkout_and_lease_capacity_are_independent(app, accounts):
    first, second = [user["id"] for user in accounts]
    with instance(app, DB_POOL_SIZE=1, DB_LEASE_POOL_SIZE=2, DB_POOL_TIMEOUT=.25) as child:
        def competing_checkout():
            with child.app_context(), pytest.raises(PoolTimeout), checkout():
                pytest.fail("The only checkout is already in use")

        def competing_actor():
            with child.app_context(), pytest.raises(Conflict), turn_lock(first):
                pytest.fail("The first account still owns the advisory lock")

        with ThreadPoolExecutor(max_workers=2) as workers, child.app_context():
            with checkout():
                workers.submit(competing_checkout).result(timeout=3)
            with turn_lock(first):
                workers.submit(competing_actor).result(timeout=3)
                with turn_lock(second):
                    with transaction(second) as db:
                        assert_actor_claims(db, second)
                    with pytest.raises(PoolTimeout), turn_lock(first):
                        pytest.fail("The two lease checkouts are already in use")
            with pytest.raises(ValueError), turn_lock(first):
                raise ValueError("release this lease on rollback")
            with turn_lock(first), transaction(first) as db:
                assert db.settings()["timezone"] == "UTC"
            client = login(child, accounts[0])
            with checkout():
                assert client.get("/projects").status_code == 503
            assert client.get("/projects").status_code == 200


def test_auth_reuses_socket_without_sharing_tokens_or_cookies(app):
    observed = []

    class AuthEndpoint(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            observed.append((self.client_address, self.headers.get("Authorization"), self.headers.get("Cookie")))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.send_header("Set-Cookie", "upstream=session; Path=/")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), AuthEndpoint)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with instance(app, SUPABASE_URL=f"http://127.0.0.1:{server.server_port}") as child, child.app_context():
            resources = child.extensions["workspace_connections"]
            assert not resources._http
            assert auth.auth_request("GET", "user", "synthetic-first").is_success
            assert auth.auth_request("GET", "user", "synthetic-second").is_success
            assert observed[0][0] == observed[1][0]
            assert [entry[1:] for entry in observed] == [("Bearer synthetic-first", None),
                                                         ("Bearer synthetic-second", None)]
            assert len({resources.http(service) for service in ("auth", "groq", "gemini")}) == 3
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


def test_atomic_app_budget_between_two_accounts(app, accounts, ready):
    with app.app_context(), transaction(ready) as db:
        other = accounts[1]["id"]
        before = db.one("""select coalesce(sum(used),0) as used from workspace_private.app_budget
                        where period='day' and bucket=date_trunc('day',now() at time zone 'UTC') at time zone 'UTC'""")["used"]
    with app.app_context(), transaction(other) as db:
        db.execute("insert into workspace_private.settings(owner_id,ai_allowed) values (%s,true)", (other,))
    start = Barrier(2)

    def try_reserve(actor):
        with app.app_context():
            start.wait(timeout=3)
            try:
                reserve(actor)
            except TooManyRequests:
                return False
            return True

    app.config["AI_APP_DAILY_CAP"] = int(before) + 1
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(try_reserve, [ready, other])) == [False, True]
    used = []
    for actor in [ready, other]:
        with app.app_context(), transaction(actor) as db:
            bucket = db.one("select used from workspace_private.user_budget")
            used.append(bucket["used"] if bucket else 0)
    assert sorted(used) == [0, 1]


def test_parallel_turn_and_approval_replays(app, accounts, signed, ready, provider, monkeypatch):
    started = Event()
    release = Event()
    original = provider.generate

    def delayed(*args):
        started.set()
        assert release.wait(timeout=4)
        return original(*args)

    monkeypatch.setattr(provider, "generate", delayed)
    provider.call("create_tasks", tasks=[{"title": "Apply exactly once"}])
    request = str(uuid4())
    first, second = signed[0], login(app, accounts[0])
    with ThreadPoolExecutor(max_workers=2) as workers:
        result = workers.submit(send, first, "Create task", mode="act", request_id=request)
        try:
            assert started.wait(timeout=4)
            assert send(second, "Create task", mode="act", request_id=request).status_code == 409
            pool = app.extensions["workspace_connections"].database("work")
            assert pool.get_stats()["pool_available"] == pool.get_stats()["pool_size"]
        finally:
            release.set()
        run = result.result(timeout=6).json
        replay = send(first, "Create task", mode="act", request_id=request).json
        assert replay["id"] == run["id"] and replay["model_calls"] == 2
        assert replay["provider_tokens"] == 33 and len(provider.requests) == 2
        approval = "/api/approvals/" + run["approvals"][0]["id"]
        a = workers.submit(post_json, first, approval, {"choice": "approve"})
        b = workers.submit(post_json, second, approval, {"choice": "approve"})
        assert sorted((a.result(timeout=6).status_code, b.result(timeout=6).status_code)) == [200, 409]
    with app.app_context(), transaction(ready) as db:
        assert db.all("select title from tasks") == [{"title": "Apply exactly once"}]


def test_history_batch_matches_single_and_filters_out_of_scope(app, accounts, signed, ready):
    def make_run(db, thread, content):
        message = db.insert("messages", conversation_id=thread, role="user", body=content)
        run = db.insert("runs", conversation_id=thread, request_id=uuid4(),
                        user_message_id=message["id"], mode="discuss")
        agent.add_event(db, run["id"], "test", {"note": content})
        return run["id"]

    with app.app_context(), transaction(ready) as db:
        thread = db.insert("conversations", title="Visible")["id"]
        different = db.insert("conversations", title="Other")["id"]
        ids = [make_run(db, thread, str(i)) for i in range(3)]
        out = make_run(db, different, "Filtered")
    with app.app_context(), transaction(accounts[1]["id"]) as db:
        other_thread = db.insert("conversations", title="Other user")["id"]
        private_run = make_run(db, other_thread, "Private")
    client, other = signed
    path = f"/api/conversations/{thread}/runs"
    params = [("id", str(i)) for i in [ids[1], out, private_run, ids[0], ids[2], ids[1]]]
    rows = client.get(path, query_string=params).json["runs"]
    assert rows == [client.get(f"/api/runs/{i}").json for i in [ids[1], ids[0], ids[2]]]
    assert other.get(path, query_string=params).status_code == 404
    assert client.get(path, query_string=[("id","bad")]).status_code == 400
    assert client.get(path, query_string=params * 3).status_code == 400
