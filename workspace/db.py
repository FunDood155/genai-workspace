from contextlib import contextmanager

from flask import current_app
from psycopg import sql
from werkzeug.exceptions import Conflict, NotFound

from .ollama import LOCAL_SLOT, local_mode

PRIVATE = {"settings", "runs", "events", "approvals", "user_budget", "app_budget"}
PUBLIC = {"projects", "tasks", "notes", "conversations", "messages", "documents", "chunks",
          "memories", "memory_revisions"}
WRITABLE = {"projects", "tasks", "notes", "conversations"}


def table(name):
    if name not in PUBLIC | PRIVATE:
        raise ValueError("Unknown workspace table")
    return sql.Identifier("workspace_private" if name in PRIVATE else "public", name)


@contextmanager
def checkout(kind="work"):
    resources = current_app.extensions["workspace_connections"]
    with resources.database(kind).connection() as conn:
        yield conn


@contextmanager
def transaction(actor):
    with checkout() as conn:
        conn.execute(
            """select set_config('request.jwt.claim.sub', %s, true),
                      set_config('request.jwt.claims', json_build_object('sub',%s::text)::text,true),
                      set_config('TimeZone','UTC',true),
                      set_config('statement_timeout','4s',true),
                      set_config('lock_timeout','2s',true),
                      set_config('search_path','pg_catalog, public, extensions',true)""",
            (str(actor), str(actor)),
        )
        yield Store(conn, actor)


@contextmanager
def turn_lock(actor):
    if local_mode(current_app.config):
        if not LOCAL_SLOT.acquire(blocking=False):
            raise Conflict("Local AI is busy. Wait for the current request to finish and retry.")
        try:
            yield
        finally:
            LOCAL_SLOT.release()
        return
    # Leases have a separate bounded pool, so all admitted turns can still take work checkouts.
    # The transaction-scoped lock disappears on commit or rollback before the lease returns.
    with checkout("lease") as conn:
        acquired = conn.execute("select pg_try_advisory_xact_lock(hashtextextended(%s, 6)) as acquired",
                                (str(actor),)).fetchone()["acquired"]
        if not acquired:
            raise Conflict("An AI turn is already running for this account.")
        yield


class Store:
    def __init__(self, conn, actor):
        self.conn = conn
        self.actor = actor

    def execute(self, statement, params=()):
        return self.conn.execute(statement, params)

    def one(self, statement, params=()):
        return self.execute(statement, params).fetchone()

    def all(self, statement, params=()):
        return self.execute(statement, params).fetchall()

    def get(self, name, record_id, lock=False):
        suffix = sql.SQL(" for update") if lock else sql.SQL("")
        row = self.one(sql.SQL("select * from {} where id=%s").format(table(name)) + suffix,
                       (record_id,))
        if row is None:
            raise NotFound("That record is unavailable.")
        return row

    def insert(self, name, **values):
        fields = {"owner_id": self.actor, **values}
        return self.one(sql.SQL("insert into {} ({}) values ({}) returning *").format(
            table(name), sql.SQL(",").join(map(sql.Identifier, fields)),
            sql.SQL(",").join(sql.Placeholder() for _ in fields)), tuple(fields.values()))

    def update(self, name, record_id, **values):
        if name in WRITABLE:
            values["updated_at"] = sql.SQL("clock_timestamp()")
        assignments, params = [], []
        for key, value in values.items():
            if isinstance(value, sql.SQL):
                assignments.append(sql.SQL("{}={}").format(sql.Identifier(key), value))
            else:
                assignments.append(sql.SQL("{}=%s").format(sql.Identifier(key)))
                params.append(value)
        row = self.one(sql.SQL("update {} set {} where id=%s returning *").format(
            table(name), sql.SQL(",").join(assignments)), (*params, record_id))
        if row is None:
            raise NotFound("That record is unavailable.")
        return row

    def delete(self, name, record_id):
        if not self.execute(sql.SQL("delete from {} where id=%s").format(table(name)),
                            (record_id,)).rowcount:
            raise NotFound("That record is unavailable.")

    def scope(self, project, writable=False):
        if project is None:
            return None
        result = self.get("projects", project, lock=writable)
        if writable and result["status"] == "archived":
            raise Conflict("Restore the archived project before making changes.")
        return result

    def settings(self, *, lock=False):
        suffix = " for update" if lock else ""
        result = self.one("select * from workspace_private.settings where owner_id=%s" + suffix, (self.actor,))
        return result or dict(display_name="", timezone="UTC", ai_allowed=False, auto_memory=False,
                              share_context=False, use_memory=True, action_policy="approval",
                              persistent_agent_consent=False, auto_index=True)
