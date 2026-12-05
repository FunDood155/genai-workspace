"""SQLite records, resumable approval state and atomic mutations."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
from time import monotonic
from uuid import uuid4

from filelock import FileLock, Timeout

SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, due_date TEXT, description TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending','completed')),
    created_at TEXT NOT NULL, completed_at TEXT
);
CREATE INDEX tasks_status_date ON tasks(status, created_at DESC);
CREATE TABLE notes (id TEXT PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE preferences (key TEXT PRIMARY KEY COLLATE NOCASE, value TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE runs (
    id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, prompt TEXT NOT NULL,
    status TEXT NOT NULL, summary TEXT, created_at TEXT NOT NULL,
    model_calls INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0,
    active_ms INTEGER NOT NULL DEFAULT 0, usage TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX one_active_run ON runs ((1)) WHERE status IN ('running','awaiting_approval');
CREATE INDEX runs_created ON runs (created_at DESC);
CREATE TABLE events (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
    kind TEXT NOT NULL, tool TEXT, data TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE INDEX events_run ON events (run_id, id);
CREATE TABLE approvals (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
    tool TEXT NOT NULL, arguments TEXT NOT NULL, effect TEXT NOT NULL, created_at TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT 'pending', result TEXT
);
CREATE UNIQUE INDEX one_pending_approval ON approvals (run_id) WHERE decision='pending';
PRAGMA user_version=1;
"""
ACTIVE = ("running", "awaiting_approval")
RECORD_LIMIT = 500
STOP_WORDS = {"a", "am", "an", "and", "do", "for", "i", "in", "is", "it", "me", "my",
              "of", "the", "to", "what", "where", "which", "with", "you", "your"}


class StateError(RuntimeError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def success(**result):
    return {"ok": True, "result": result}


def problem(code, message, **details):
    return {"ok": False, "error": {"code": code, "message": message, **details}}


def words(value):
    return set(re.findall(r"[^\W_]+", value.casefold())) - STOP_WORDS


class Store:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = FileLock(self.path.with_suffix(".lock"), timeout=0, thread_local=False)
        try:
            self.lock.acquire()
        except Timeout as error:
            raise StateError("The agent database is already open in another process.", 503) from error
        try:
            with self.connection() as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
                elif version != 1:
                    raise StateError("This database uses an unsupported schema version.", 503)
            with self.connection(write=True) as db:
                active = db.execute("SELECT id FROM runs WHERE status IN ('running','awaiting_approval')").fetchall()
                for row in active:
                    message = "The process restarted and provider continuation was discarded. Review completed actions and start a fresh run."
                    db.execute("UPDATE approvals SET decision='interrupted' WHERE run_id=? AND decision='pending'", (row["id"],))
                    db.execute("UPDATE runs SET status='interrupted',summary=? WHERE id=?", (message, row["id"]))
                    self.event(db, row["id"], "interrupted", data={"message": message})
        except Exception:
            self.close()
            raise

    def close(self):
        self.lock.release()

    @contextmanager
    def connection(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def event(db, run_id, kind, tool=None, data=None):
        db.execute("INSERT INTO events(run_id,kind,tool,data,recorded_at) VALUES (?,?,?,?,?)",
                   (run_id, kind, tool, encode(data or {}), now()))

    @staticmethod
    def _run(db, run_id):
        row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise StateError("Run not found.", 404)
        return row

    def start(self, prompt, request_id):
        with self.connection(write=True) as db:
            prior = db.execute("SELECT id,prompt FROM runs WHERE request_id=?", (request_id,)).fetchone()
            if prior:
                if prior["prompt"] != prompt:
                    raise StateError("This request ID already belongs to a different prompt.")
                return prior["id"], False
            if db.execute("SELECT 1 FROM runs WHERE status IN ('running','awaiting_approval')").fetchone():
                raise StateError("An agent run is active. Finish its approval or cancel it first.")
            run_id = uuid4().hex
            db.execute("INSERT INTO runs(id,request_id,prompt,status,created_at) VALUES (?,?,?,'running',?)",
                       (run_id, request_id, prompt, now()))
            self.event(db, run_id, "started", data={"status": "running"})
            return run_id, True

    def status(self, run_id):
        with self.connection() as db:
            return self._run(db, run_id)["status"]

    def view(self, run_id):
        with self.connection() as db:
            db.execute("BEGIN")
            run = dict(self._run(db, run_id))
            run.pop("request_id")
            run["usage"] = json.loads(run["usage"])
            rows = db.execute("SELECT id,kind,tool,data,recorded_at FROM events WHERE run_id=? ORDER BY id", (run_id,))
            run["events"] = [{**row, "data": json.loads(row["data"])} for row in rows]
            pending = db.execute(
                "SELECT id,tool,arguments,effect FROM approvals WHERE run_id=? AND decision='pending'", (run_id,)
            ).fetchone()
            run["approval"] = {**pending, "arguments": json.loads(pending["arguments"])} if pending else None
            return run

    def recent(self):
        with self.connection() as db:
            rows = db.execute("""
                SELECT id,status,substr(prompt,1,100) AS prompt,created_at FROM runs
                ORDER BY status IN ('running','awaiting_approval') DESC,created_at DESC LIMIT 30
            """)
            return [dict(row) for row in rows]

    def record(self, run_id, kind, tool=None, data=None):
        with self.connection(write=True) as db:
            if self._run(db, run_id)["status"] == "running":
                self.event(db, run_id, kind, tool, data)

    def count(self, run_id, field, limit):
        if field not in ("model_calls", "tool_calls"):
            raise ValueError("Invalid counter")
        with self.connection(write=True) as db:
            row = self._run(db, run_id)
            if row["status"] != "running" or row[field] >= limit:
                return False
            if field == "model_calls":
                db.execute("UPDATE runs SET model_calls=model_calls+1 WHERE id=?", (run_id,))
            else:
                db.execute("UPDATE runs SET tool_calls=tool_calls+1 WHERE id=?", (run_id,))
            return True

    def save_stats(self, run_id, elapsed, usage):
        with self.connection(write=True) as db:
            db.execute("UPDATE runs SET active_ms=?,usage=? WHERE id=?", (elapsed, encode(usage), run_id))

    def pause(self, run_id, tool, args, effect):
        with self.connection(write=True) as db:
            if self._run(db, run_id)["status"] != "running":
                return False
            approval_id = uuid4().hex
            db.execute("""
                INSERT INTO approvals(id,run_id,tool,arguments,effect,created_at) VALUES (?,?,?,?,?,?)
            """, (approval_id, run_id, tool, encode(args), effect, now()))
            db.execute("UPDATE runs SET status='awaiting_approval' WHERE id=?", (run_id,))
            self.event(db, run_id, "awaiting_approval", tool, {"approval_id": approval_id, "effect": effect})
            return True

    def decide(self, run_id, approval_id, decision, apply):
        with self.connection(write=True) as db:
            run = self._run(db, run_id)
            approval = db.execute("SELECT * FROM approvals WHERE id=? AND run_id=?", (approval_id, run_id)).fetchone()
            if not approval:
                raise StateError("This approval does not belong to the selected run.", 404)
            if approval["decision"] != "pending" or run["status"] != "awaiting_approval":
                raise StateError("This approval is no longer pending.")
            tool = approval["tool"]
            started = monotonic()
            if decision == "approve":
                result = apply(db, tool, json.loads(approval["arguments"]))
            else:
                result = problem("approval_rejected", "The user rejected the proposed write.")
            db.execute("UPDATE approvals SET decision=?,result=? WHERE id=?", (decision, encode(result), approval_id))
            db.execute("UPDATE runs SET status='running' WHERE id=?", (run_id,))
            self.event(db, run_id, "approved" if decision == "approve" else "rejected", tool, {"operation_id": approval_id})
            self.event(db, run_id, "tool_result", tool, {
                **result, "classification": "write", "operation_id": approval_id,
                "duration_ms": round((monotonic() - started) * 1000),
            })
            return result

    def end(self, run_id, status, message):
        with self.connection(write=True) as db:
            run = self._run(db, run_id)
            if run["status"] not in ACTIVE:
                return
            db.execute("UPDATE runs SET status=?,summary=? WHERE id=?", (status, message, run_id))
            db.execute("UPDATE approvals SET decision=? WHERE run_id=? AND decision='pending'", (status, run_id))
            self.event(db, run_id, status, data={"message": message} if status != "completed" else {"status": status})

    def tasks(self, status="all", limit=30):
        with self.connection() as db:
            if status == "all":
                rows = db.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,))
            else:
                rows = db.execute("SELECT * FROM tasks WHERE status=? ORDER BY created_at DESC LIMIT ?", (status, limit))
            return [dict(row) for row in rows]

    def notes(self, limit=30, keyword=""):
        with self.connection() as db:
            rows = db.execute("""
                SELECT * FROM notes WHERE instr(lower(title),lower(?)) OR instr(lower(content),lower(?))
                ORDER BY created_at DESC LIMIT ?
            """, (keyword, keyword, limit))
            return [dict(row) for row in rows]

    def preferences(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM preferences ORDER BY updated_at DESC LIMIT 30")]

    def relevant_memory(self, query, limit=3):
        requested = words(query)
        matches = []
        with self.connection() as db:
            for row in db.execute("SELECT key,value FROM preferences ORDER BY updated_at DESC"):
                relevance = len(requested & words(row["key"]))
                if relevance:
                    matches.append((relevance, dict(row)))
        return [item for _, item in sorted(matches, key=lambda pair: -pair[0])[:limit]]

    def records(self):
        with self.connection() as db:
            db.execute("BEGIN")
            result, counts = {}, {}
            for table, order in (("tasks", "created_at"), ("notes", "created_at"), ("preferences", "updated_at")):
                # Identifiers come only from this fixed tuple, never from a caller.
                counts[table] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                result[table] = [dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY {order} DESC LIMIT 30")]
            return {**result, "counts": counts}

    @staticmethod
    def write(db, tool, args):
        timestamp = now()
        if tool == "create_task":
            if db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] >= RECORD_LIMIT:
                return problem("storage_limit", "The task limit has been reached.")
            record_id = uuid4().hex
            db.execute("INSERT INTO tasks VALUES (?,?,?,?,'pending',?,NULL)",
                       (record_id, args["title"], args["due_date"], args["description"], timestamp))
            return success(id=record_id, title=args["title"], status="pending", due_date=args["due_date"])
        if tool == "complete_task":
            found = db.execute("SELECT * FROM tasks WHERE id=?", (args["task_id"],)).fetchone()
            if not found:
                return problem("task_not_found", "No task has that ID.")
            already = found["status"] == "completed"
            if not already:
                db.execute("UPDATE tasks SET status='completed',completed_at=? WHERE id=?", (timestamp, found["id"]))
            return success(id=found["id"], title=found["title"], status="completed",
                           completed_at=found["completed_at"] if already else timestamp, already_completed=already)
        if tool == "create_note":
            if db.execute("SELECT COUNT(*) FROM notes").fetchone()[0] >= RECORD_LIMIT:
                return problem("storage_limit", "The note limit has been reached.")
            record_id = uuid4().hex
            db.execute("INSERT INTO notes VALUES (?,?,?,?)", (record_id, args["title"], args["content"], timestamp))
            return success(id=record_id, title=args["title"], status="saved")
        if tool == "remember_preference":
            existing = db.execute("SELECT 1 FROM preferences WHERE key=?", (args["key"],)).fetchone()
            if not existing and db.execute("SELECT COUNT(*) FROM preferences").fetchone()[0] >= 100:
                return problem("storage_limit", "The preference limit has been reached.")
            db.execute("""
                INSERT INTO preferences VALUES (?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at
            """, (args["key"], args["value"], timestamp))
            return success(key=args["key"], value=args["value"], status="updated" if existing else "saved")
        raise StateError("Unknown write operation.")
