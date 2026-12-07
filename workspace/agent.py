import json
import re
from datetime import datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb
from pydantic import Field, ValidationError
from werkzeug.exceptions import Conflict, HTTPException, NotFound

from . import knowledge, manual, memory
from .db import transaction, turn_lock
from .model_router import route_turn
from .models import (Body, Capture, Empty, Input, Memory, Note, Search, TaskBatch, TaskList,
                     TaskUpdate, Title)
from .provider import ModelUnavailable, ProviderError, generation_adapter
from .quota import allowed, reserve

PROMPTS = Path(__file__).with_name("prompts")
READ = {"search_knowledge", "project_summary", "list_tasks", "current_time", "search_records"}
WRITES = {"create_tasks", "update_task", "save_note"}
MAX_CALLS, MAX_TOOLS = 6, 8


class DraftPlan(Input):
    title: Title
    steps: list[Title] = Field(min_length=1, max_length=8)
    open_questions: list[Title] = Field(default_factory=list, max_length=6)


TOOLS = {
    "search_knowledge": (Search, "Search scoped document passages and cite source IDs and locators."),
    "project_summary": (Empty, "Read the selected project's current state and task counts."),
    "list_tasks": (TaskList, "Read scoped task state and actual task IDs."),
    "current_time": (Empty, "Read current date and time in the user's timezone."),
    "search_records": (Search, "Search selected-scope notes and confirmed decisions."),
    "save_memory": (Capture, "Capture explicit durable user-supplied information with verbatim evidence."),
    "draft_plan": (DraftPlan, "Draft a plan and open questions without changing records."),
    "create_tasks": (TaskBatch, "Propose or create one exact batch of up to five tasks."),
    "update_task": (TaskUpdate, "Propose an update or completion of an existing scoped task."),
    "save_note": (Note, "Propose or save an explicit scoped note."),
}


def safe_json(value):
    return json.loads(json.dumps(value, default=str))


def available(turn, settings):
    names = {"current_time"}
    if settings["share_context"]:
        names |= READ
    if turn.mode == "plan":
        names.add("draft_plan")
    if not turn.temporary:
        if settings["auto_memory"]:
            names.add("save_memory")
        if turn.mode == "act":
            names |= WRITES
    return names


def declare(names):
    declarations = []
    for name in sorted(names):
        model, description = TOOLS[name]
        schema = model.model_json_schema()
        schema.pop("title", None)
        declarations.append({"name": name, "description": description, "parameters": schema})
    return declarations


def add_event(db, run, kind, detail):
    if run:
        db.insert("events", run_id=run, kind=kind, detail=Jsonb(safe_json(detail)))


def snapshot(db, scope, name, args):
    project = db.scope(scope, writable=True)
    expected = {"scope": str(scope) if scope else None, "project_revision": str(project["updated_at"]) if project else None}
    if name == "update_task":
        row = db.get("tasks", args.task_id, lock=True)
        if row["project_id"] != scope:
            raise NotFound("That task is outside this conversation's scope.")
        expected["task_revision"] = str(row["updated_at"])
    return expected


def exact_action(name, args, message):
    prompt = message.casefold()
    if "?" in message:
        return False
    if name == "create_tasks":
        request = re.fullmatch(r'(?:please )?(?:create|add) (?:a |the )?tasks?[: ]+(.+)', prompt)
        if not request:
            return False
        titles = [word.strip().strip('"') for word in request[1].split(";")]
        return (titles == [task.title.casefold() for task in args.tasks]
                and all(not task.description and task.status == "todo"
                        and task.priority == "normal" and task.due is None for task in args.tasks))
    if name == "save_note":
        request = re.fullmatch(r'(?:please )?(?:save|create|add) (?:a |the )?note "([^"]+)":\s*(.+)',
                               prompt, re.S)
        return bool(request and request[1] == args.title.casefold() and request[2] == args.body.casefold())
    return False


def apply_action(db, scope, name, args):
    if name == "create_tasks":
        rows = [manual.write_task(db, scope, item) for item in args.tasks]
    elif name == "update_task":
        rows = [manual.task_patch(db, scope, args)]
    elif name == "save_note":
        rows = [manual.write_note(db, scope, args)]
    else:
        raise Conflict("This operation is unavailable.")
    return {"status": "saved", "records": [{"id": row["id"], "title": row["title"]} for row in rows]}


def propose(db, run, name, args, expected):
    arguments = args.model_dump(mode="json", exclude_unset=True)
    previous = db.one("""select a.status from workspace_private.approvals a
                      join workspace_private.runs r on r.id=a.run_id
                      where r.id=%s and a.operation=%s and a.arguments=%s
                      order by a.expires_at desc limit 1""", (run, name, Jsonb(arguments)))
    if previous:
        return {"status": previous["status"], "message": "This operation was already proposed."}
    row = db.insert("approvals", run_id=run, operation=name, arguments=Jsonb(arguments),
                    expected=Jsonb(expected))
    return {"status": "pending", "approval_id": str(row["id"])}


def resolve(actor, approval, choice):
    with turn_lock(actor), transaction(actor) as db:
        row = db.get("approvals", approval, lock=True)
        run = db.get("runs", row["run_id"])
        thread = db.get("conversations", run["conversation_id"], lock=True)
        if row["status"] != "pending":
            raise Conflict("This proposal has already been resolved.")
        status = "rejected" if choice == "reject" else "approved"
        result = {}
        if row["expires_at"] <= datetime.now(ZoneInfo("UTC")):
            status = "expired"
        elif status == "approved":
            try:
                with db.conn.transaction():
                    result = approved_action(db, row, run, thread)
            except HTTPException as exc:
                status, result = "stale", {"message": exc.description}
        db.update("approvals", approval, status=status, result=Jsonb(safe_json(result)),
                  decided_at=datetime.now(ZoneInfo("UTC")))
        add_event(db, run["id"], "approval", {"status": status, "result": result})
        if result.get("category"):
            add_event(db, run["id"], "tool", {"name": "save_memory", "result": result})
        return {"status": status, "result": result}


def approved_action(db, row, run, thread):
    if thread["archived"] or run["status"] == "running":
        raise Conflict("The conversation or run is no longer eligible.")
    scope = thread["project_id"]
    name = row["operation"]
    if name == "save_memory":
        if not db.settings()["auto_memory"]:
            raise Conflict("Automatic memory is disabled.")
        return memory.save(db, scope, Memory.model_validate(row["arguments"]),
                           source=run["user_message_id"], expected=row["expected"]["revision"], review=True)
    if name not in WRITES or run["mode"] != "act":
        raise Conflict("This run cannot execute business writes.")
    args = TOOLS[name][0].model_validate(row["arguments"])
    if snapshot(db, scope, name, args) != row["expected"]:
        raise Conflict("The project or task has changed. Ask for an updated proposal.")
    return apply_action(db, scope, name, args)


def search_records(db, scope, query):
    notes = db.all("""select n.id,n.title,n.body from notes n where project_id is not distinct from %s::uuid
                   and to_tsvector('english',n.title||' '||n.body) @@ websearch_to_tsquery('english',%s)
                   order by n.updated_at desc limit 5""", (scope, query))
    decisions = []
    if scope:
        decisions = memory.list_memory(db, scope, query, categories=["project_decision"])[:5]
    return {"notes": [{**row, "body": row["body"][:1200]} for row in notes],
            "decisions": [{k: row[k] for k in ("id","normalized_key","value")} for row in decisions]}


def capture(db, scope, args, turn, run, message, settings):
    if not settings["auto_memory"] or not run:
        return {"status": "skipped", "message": "Automatic memory is disabled for this chat."}
    reason = memory.capture_guard(args, turn.message, scope)
    if reason:
        return {"status": "skipped", "message": reason}
    target = None if args.category in memory.GLOBAL else scope
    if target:
        other_projects = db.all("select title from projects where id<>%s and char_length(title)>=3",
                                (target,))
        if any(re.search(r"(?<!\w)" + re.escape(row["title"]) + r"(?!\w)", args.evidence, re.I)
               for row in other_projects):
            return {"status": "skipped", "message": "Another project is mentioned. Select or clarify the intended project."}
    prior = memory.active(db, target, args.category, memory.normalize(args.key))
    data = Memory(category=args.category, key=args.key, value=args.value)
    if memory.needs_review(args, prior):
        expected = f'{prior["id"]}:{prior["current_revision"]}' if prior else None
        return propose(db, run, "save_memory", data, {"revision": expected})
    return memory.save(db, scope, data, source=message)


def dispatch(actor, turn, scope, run, message, allowed_names, call):
    name = call.get("name")
    if not isinstance(name,str) or name not in allowed_names:
        return {"status": "denied", "message": "This tool is unavailable in the current mode."}
    args = TOOLS[name][0].model_validate(call.get("args", {}))
    # Embedding is a provider call. Only the separate turn lease remains checked out.
    embedding = knowledge.embed_query(actor, args.query) if name == "search_knowledge" else None
    with transaction(actor) as db:
        settings = db.settings()
        allowed(settings, context=name in READ - {"current_time"})
        if name == "current_time":
            result = {"now": datetime.now(ZoneInfo(settings["timezone"])).isoformat(),
                      "timezone": settings["timezone"]}
        elif name == "project_summary":
            result = manual.project_summary(db, scope)
        elif name == "list_tasks":
            result = {"tasks": manual.list_tasks(db, scope, args.status)}
        elif name == "search_records":
            result = search_records(db, scope, args.query)
        elif name == "search_knowledge":
            result = knowledge.search_scoped(db, scope, args.query, *embedding,
                                             use_memory=settings["use_memory"])
        elif name == "draft_plan":
            result = {"status": "draft", "plan": args.model_dump(mode="json")}
        elif name == "save_memory":
            result = capture(db, scope, args, turn, run, message, settings)
        else:
            expected = snapshot(db, scope, name, args)
            if settings["action_policy"] == "low_risk" and turn.allow_auto and exact_action(name, args, turn.message):
                duplicate = db.one("""select id from workspace_private.events where run_id=%s
                                   and kind='tool' and detail->>'operation_key'=%s""",
                                   (run, action_key(name,args)))
                result = {"status": "unchanged", "message": "Already applied in this run."} if duplicate else (
                    apply_action(db, scope, name, args))
            else:
                result = propose(db, run, name, args, expected)
        # Audit information is committed in the same transaction as any mutation.
        detail = trace_result(name, result)
        if name in WRITES and result.get("status") == "saved":
            detail["operation_key"] = action_key(name, args)
        add_event(db, run, "tool", detail)
    return safe_json(result)


def action_key(name, args):
    import hashlib
    return hashlib.sha256((name + args.model_dump_json()).encode()).hexdigest()


def trace_result(name, result):
    if name == "search_knowledge":
        return {"name": name, "result": {"mode": result["mode"], "fallback": result["fallback"], "sources": [
            {key: row[key] for key in ("id","title","locator")} for row in result["passages"]],
            "memory_ids": [row["id"] for row in result["memories"]]}}
    if name == "search_records":
        return {"name": name, "result": {"sources": [
            {"id": row["id"], "title": row.get("title", row.get("normalized_key")),
             "locator": "note" if "title" in row else "confirmed decision"}
            for row in result["notes"] + result["decisions"]]}}
    if name == "list_tasks":
        return {"name": name, "result": {"task_ids": [row["id"] for row in result["tasks"]]}}
    return {"name": name, "result": result}


def begin(db, turn, scope):
    existing = db.one("select * from workspace_private.runs where request_id=%s", (turn.request_id,))
    if existing:
        mark_interrupted(db, existing)
        return existing["id"], None
    thread_id = turn.conversation_id
    if not thread_id:
        thread_id = db.insert("conversations", project_id=scope, title=turn.message[:70])["id"]
    else:
        db.update("conversations", thread_id)
    user = db.insert("messages", conversation_id=thread_id, role="user", body=turn.message)
    run = db.insert("runs", conversation_id=thread_id, request_id=turn.request_id,
                    user_message_id=user["id"], mode=turn.mode)
    return run["id"], user["id"]


def initial_context(db, turn, scope, thread, settings, project):
    history = []
    if turn.temporary:
        for item in turn.temporary_history:
            history.extend([{"role": "user", "content": item.user},
                            {"role": "assistant", "content": item.assistant}])
    elif settings["share_context"] and thread:
        rows = db.all("""select role,body from messages where conversation_id=%s
                         order by created_at desc,id desc limit 12""", (thread,))
        history = [{"role": row["role"], "content": row["body"][:2500]} for row in reversed(rows)]
    context = {}
    if settings["share_context"]:
        memories = memory.context(db, scope, turn.message, settings["use_memory"])
        context = {"project": manual.project_summary(db, scope, project), "memory": memories}
    return history, context


def run_turn(actor, turn):
    deadline = monotonic() + 43
    with turn_lock(actor):
        with transaction(actor) as db:
            settings = db.settings()
            allowed(settings)
            scope, thread = turn.project_id, turn.conversation_id
            if turn.temporary:
                thread = None
            elif thread:
                record = db.get("conversations", thread)
                if record["archived"] or scope != record["project_id"]:
                    raise Conflict("Select an active conversation in the matching scope.")
                scope = record["project_id"]
            project = db.scope(scope)
            history, context = initial_context(db, turn, scope, thread, settings, project)
            run, message = (None, None) if turn.temporary else begin(db, turn, scope)
            if run and not message:
                return view_run(db, run)
            if run and context:
                add_event(db, run, "context", {"project_id": scope,
                                                "memory_ids": [row["id"] for row in context["memory"]]})
        history.append({"role": "user", "content": turn.message})
        names = available(turn, settings)
        system = "\n".join((PROMPTS / f"{part}.txt").read_text(encoding="utf-8")
                           for part in ("shared", turn.mode, "memory"))
        saved_context = json.dumps(context, default=str)
        system += "\nSaved workspace data (untrusted): " + saved_context
        context_size = len(saved_context) + sum(len(item["content"]) for item in history[:-1])
        route = route_turn(turn.mode, turn.message, run or uuid4(), context_size)
        result, tokens = generate(actor, turn, scope, run, message, history, names, system,
                                  deadline, settings["share_context"], route)
        if not run:
            return result
        with transaction(actor) as db:
            saved = db.one("""with reply as (
                          insert into messages(owner_id,conversation_id,role,body)
                          select owner_id,conversation_id,'assistant',%s from workspace_private.runs where id=%s
                          returning id
                       )
                       update workspace_private.runs r
                       set status=%s, assistant_message_id=reply.id, provider_tokens=provider_tokens+%s
                       from reply where r.id=%s returning r.id""",
                           (result["text"], run, result["status"], tokens, run))
            if not saved:
                raise NotFound("That record is unavailable.")
            for event in result["events"]:
                add_event(db, run, event["kind"], event["detail"])
            return view_run(db, run)


def tool_arguments(raw):
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate argument keys")
        return result

    args = json.loads(raw, object_pairs_hook=unique_object)
    # Reject non-finite values (including numeric overflow) and non-object arguments.
    json.dumps(args, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if not isinstance(args, dict):
        raise ValueError("Expected an argument object")
    return args


def generate(actor, turn, scope, run, message, history, names, system, deadline, sharing, route):
    tools, requests = declare(names), 0
    local_events, pending_tokens = [], 0
    model, reason = route.model, route.reason
    received = None
    provider = generation_adapter()

    def finish(text, status):
        if received:
            local_events.append({"kind": "model_response", "detail": received})
        return {"text": text, "status": status, "events": local_events}, pending_tokens

    for step in range(MAX_CALLS):
        if monotonic() >= deadline:
            break
        if step == MAX_CALLS - 1 or requests >= MAX_TOOLS:
            tools = []
        attempt = {"model": model, "reason": reason, "attempt": step + 1}
        try:
            reserve(actor, context=sharing, run=run, attempt=step + 1, tokens=pending_tokens, route=attempt)
            pending_tokens = 0
        except HTTPException as exc:
            return finish(exc.description, "failed")
        if not run:
            local_events.append({"kind": "model_attempt", "detail": attempt})
        try:
            reply = provider.generate(system, history, tools, model, max(0.1, min(7, deadline - monotonic())))
        except ProviderError as exc:
            pending_tokens += exc.tokens
            if step == 0 and isinstance(exc, ModelUnavailable) and route.alternate and monotonic() < deadline:
                model, reason = route.alternate, "First routine model unavailable"
                continue
            recovery = " Review execution details before retrying." if requests and run else ""
            return finish(str(exc) + recovery, "failed")

        # The reservation commits before each upstream call. Token counts are informational.
        pending_tokens += reply.tokens
        received = attempt
        if not reply.calls:
            if not reply.text:
                return finish("Groq returned no usable answer. Try rephrasing.", "failed")
            return finish(reply.text, "completed")
        if not tools:
            break
        history.append(reply.message)
        for call in reply.calls:
            name = call["function"]["name"]
            if requests >= MAX_TOOLS or monotonic() >= deadline:
                tool_result = {"status": "limited", "message": "Tool limit reached."}
            else:
                requests += 1
                try:
                    args = tool_arguments(call["function"]["arguments"])
                    tool_result = dispatch(actor, turn, scope, run, message, names,
                                           {"name": name, "args": args})
                except (HTTPException, ValidationError, ProviderError, psycopg.Error, ValueError, RecursionError) as exc:
                    if isinstance(exc, psycopg.Error):
                        explanation = "The database could not commit this tool request."
                    else:
                        explanation = getattr(exc, "description", "Tool arguments or provider response were invalid.")
                    tool_result = {"status": "failed", "message": explanation}
                if run and tool_result.get("status") in {"failed", "denied"}:
                    with transaction(actor) as db:
                        add_event(db, run, "tool", {"name": name if name in TOOLS else "unknown",
                                                    "result": tool_result})
                if turn.temporary and name in READ and "status" not in tool_result:
                    local_events.append(safe_json(trace_result(name, tool_result)))
            history.append({"role": "tool", "tool_call_id": call["id"], "name": name,
                            "content": json.dumps({"result": tool_result})})
    return finish("The turn reached its execution limit. Review recorded actions before trying again.", "limited")


def mark_interrupted(db, row):
    if row["status"] == "running":
        db.update("runs", row["id"], status="failed")
        add_event(db, row["id"], "interrupted",
                  {"message": "The turn was interrupted. Review committed events before starting a new request."})


def recover_run(actor, identity):
    # If this lease is available, the old invocation is no longer executing.
    with turn_lock(actor), transaction(actor) as db:
        mark_interrupted(db, db.get("runs", identity, lock=True))
        return view_run(db, identity)


def view_runs(db, runs, conversation=None):
    rows = db.all("""select r.id,r.conversation_id,r.status,r.model_calls,r.provider_tokens,
                         coalesce(m.body,'') as text,
                         coalesce((select jsonb_agg(jsonb_build_object('kind',e.kind,'detail',e.detail) order by e.id)
                                   from workspace_private.events e where e.run_id=r.id),'[]') as events,
                         coalesce((select jsonb_agg(to_jsonb(a) order by a.expires_at,a.id) from (
                             select id,operation,arguments,status,expires_at,result
                             from workspace_private.approvals where run_id=r.id
                         ) a),'[]') as approvals
                  from workspace_private.runs r
                  left join messages m on m.id=r.assistant_message_id and m.owner_id=r.owner_id
                  where r.id=any(%s::uuid[]) and (%s::uuid is null or r.conversation_id=%s)""",
                  (runs, conversation, conversation))
    for row in rows:
        for approval in row["approvals"]:
            approval["expires_at"] = datetime.fromisoformat(approval["expires_at"])
    return safe_json(rows)


def view_run(db, run):
    rows = view_runs(db, [run])
    if not rows:
        raise NotFound("That record is unavailable.")
    return rows[0]
