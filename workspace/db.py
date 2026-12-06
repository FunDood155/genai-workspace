from contextlib import contextmanager

import psycopg
from flask import current_app
from psycopg import sql
from psycopg.rows import dict_row
from werkzeug.exceptions import Conflict, NotFound

PRIVATE = {"settings", "runs", "events", "approvals", "user_budget", "app_budget"}
PUBLIC = {"projects", "tasks", "notes", "conversations", "messages", "documents", "chunks",
          "memories", "memory_revisions"}
WRITABLE = {"projects", "tasks", "notes", "conversations"}


def table(name):
    if name not in PUBLIC | PRIVATE:
        raise ValueError("Unknown workspace table")
    return sql.Identifier("workspace_private" if name in PRIVATE else "public", name)


def connect():
    return psycopg.connect(current_app.config["DATABASE_URL"], row_factory=dict_row,
                           connect_timeout=4, prepare_threshold=None)


@contextmanager
def transaction(actor):
    with connect() as conn:
        conn.execute("select set_config('request.jwt.claim.sub', %s, true)", (str(actor),))
        conn.execute("select set_config('request.jwt.claims', json_build_object('sub',%s::text)::text,true)",
                     (str(actor),))
        conn.execute("set local timezone = 'UTC'")
        conn.execute("set local statement_timeout = '4s'")
        conn.execute("set local lock_timeout = '2s'")
        conn.execute("set local search_path = pg_catalog, public, extensions")
        yield Store(conn, actor)


@contextmanager
def turn_lock(actor):
    # The request holds a connection while generation runs. A closed connection releases the lease.
    with connect() as conn:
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

    def settings(self):
        result = self.one("select * from workspace_private.settings where owner_id=%s", (self.actor,))
        return result or dict(display_name="", timezone="UTC", ai_allowed=False, auto_memory=False,
                              share_context=False, use_memory=True, action_policy="approval")
