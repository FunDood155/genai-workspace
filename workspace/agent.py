import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from flask import current_app
from psycopg.types.json import Jsonb
from pydantic import Field, ValidationError
from werkzeug.exceptions import Conflict, HTTPException, NotFound

from . import assistant_records, intent, knowledge, manual, memory, ollama, titles
from .db import transaction, turn_lock
from .model_router import COMPLEX, Route, route_turn
from .models import Capture, CaptureBatch, Empty, Input, Memory, Search, TaskList, Title
from .provider import InvalidToolRequest, ModelUnavailable, ProviderError, generation_adapter
from .quota import allowed, reserve

PROMPTS = Path(__file__).with_name("prompts")
READ = {"search_knowledge", "project_summary", "list_tasks", "current_time", "search_records"} | set(assistant_records.READ_TOOLS)
WRITES = set(assistant_records.WRITE_TOOLS)
MEMORY_WRITES = {"save_memory", "save_memories", "revise_memory"}
UUID_TEXT = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
MAX_CALLS, MAX_TOOLS = 6, 8
PRIVATE_HISTORY = """exists (
    select 1 from workspace_private.events privacy_event
    join projects privacy_project on (privacy_project.id::text = coalesce(
        case when privacy_event.kind='context' and privacy_event.detail->>'project_memory_access'='true'
             then privacy_event.detail->>'project_id' end,
        privacy_event.detail->'result'->>'memory_scope')
        or (privacy_event.detail->'memory_scopes') ? privacy_project.id::text)
    where privacy_event.run_id=r.id and privacy_project.private_memory
)"""
PRIVATE_REPLY = "This earlier reply used project memory that is now private. Open the project assistant to use that memory."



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
    "save_memories": (CaptureBatch, "Capture up to five distinct explicit, evidenced memories. Items are validated separately."),
    "revise_memory": (Capture, "Revise an existing saved memory using the exact topic and verbatim new evidence."),
    **assistant_records.READ_TOOLS,
    **assistant_records.WRITE_TOOLS,
}


def hide_ids(text):
    # Preserve generated source URLs whose IDs are needed for navigation.
    return re.sub(r"\]\((/knowledge(?:\?[^)\s]+)?#document-[0-9a-f-]+)\)|" + UUID_TEXT.pattern,
                  lambda match: match.group(0) if match.group(1) else "the referenced record", text, flags=re.I)


def safe_json(value):
    return json.loads(json.dumps(value, default=str))


def available(turn, settings, scope=None):
    names = {"current_time"}
    if settings["share_context"]:
        names |= READ - ({"list_memories"} if not settings["use_memory"] else set())
    if turn.mode in {"plan", "act"} and intent.PLANNING.search(turn.message):
        names.add("draft_plan")
    if not turn.temporary and not intent.READ_ONLY.search(intent.directive_text(turn.message)):
        if settings["auto_memory"] and intent.capture_intent(turn.message, scope):
            names |= MEMORY_WRITES
        if turn.mode == "act":
            verbs = intent.action_verbs(turn.message)
            if verbs & intent.CREATE:
                names |= {"create_project", "save_note", "import_document"}
                if not intent.NO_DUPLICATE_CREATES.search(intent.directive_text(turn.message)):
                    names.add("create_tasks")
            if settings["share_context"]:
                if verbs & intent.PATCH:
                    names |= {"update_project", "update_task", "update_note", "update_document"}
                if verbs & intent.DELETE:
                    names |= {name for name in WRITES if name.startswith("delete_")}
                if "forget" in verbs:
                    names.add("delete_memory")
    return names


def local_tools(names, message):
    domains = (
        (r"task|deadline|priority|complete|progress|calculator|tracker",
         {"list_tasks", "read_task", "create_tasks", "update_task", "delete_task"}),
        (r"note", {"search_records", "read_note", "save_note", "update_note", "delete_note"}),
        (r"document|passage|source|knowledge|search|import|citation",
         {"search_knowledge", "list_documents", "import_document", "update_document", "delete_document"}),
        (r"memory|memories|forget|remember|recall|prefer|like|favorite|favourite",
         {"list_memories", "delete_memory"}),
        (r"project|milestone", {"project_summary", "list_projects", "create_project", "update_project", "delete_project"}),
    )
    matched = set().union(*(tools for pattern, tools in domains if re.search(r"\b(?:" + pattern + r")\w*\b", message, re.I)))
    if not matched:
        matched = names & WRITES or {"search_records", "list_memories", "list_tasks", "search_knowledge"}
    elif not matched & WRITES and names & WRITES:
        matched |= names & WRITES
    return names & (matched | MEMORY_WRITES | {"current_time", "draft_plan"})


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
    expected = safe_json(expected)
    if name == "save_memory":
        existing = db.all("""select a.arguments->>'value' as value from workspace_private.approvals a
            where a.operation='save_memory' and a.expected->>'scope' is not distinct from %s
              and a.expected->>'revision' is not distinct from %s
              and a.arguments->>'category'=%s and a.arguments->>'key'=%s
              and (a.run_id=%s or (a.status='pending' and a.expires_at>now()))""",
            (expected["scope"], expected["revision"], arguments["category"], arguments["key"], run))
        if any(memory.normalized_text(row["value"]) == memory.normalized_text(arguments["value"]) for row in existing):
            return {"status": "unchanged", "target": expected["display"]["target"],
                    "message": "This memory change already has a review card."}
    previous = db.one("""select a.status from workspace_private.approvals a
                      join workspace_private.runs r on r.id=a.run_id
                      where a.operation=%s and a.arguments=%s and a.expected=%s
                        and (r.id=%s or (a.status='pending' and a.expires_at>now()
                             and r.conversation_id=(select conversation_id from workspace_private.runs where id=%s)))
                      order by a.expires_at desc limit 1""", (name, Jsonb(arguments), Jsonb(expected), run, run))
    if previous:
        return {"status": previous["status"], "target": expected.get("display", {}).get("target"),
                "message": "This exact operation already has a review card."}
    row = db.insert("approvals", run_id=run, operation=name, arguments=Jsonb(arguments),
                    expected=Jsonb(expected))
    return {"status": "pending", "approval_id": str(row["id"]),
            "target": expected.get("display", {}).get("target")}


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
        proposal = row["expected"]
        target = UUID(proposal["scope"]) if proposal.get("scope") else (None if "scope" in proposal else scope)
        if target and not assistant_records.memory_access(db.scope(target), scope):
            raise Conflict("Open the project assistant to use private project memory.")
        result = memory.save(db, target, Memory.model_validate(row["arguments"]),
                             source=run["user_message_id"], expected=proposal["revision"], review=True)
        return result | {"target": proposal.get("display", {}).get("target"), "value": row["arguments"]["value"],
                         "memory_scope": str(target) if target else None}
    if name not in WRITES or run["mode"] != "act":
        raise Conflict("This run cannot execute business writes.")
    args = TOOLS[name][0].model_validate(row["arguments"])
    if row["expected"].get("version") == 2:
        if not db.settings()["share_context"] and name not in {"create_project", "create_tasks", "save_note", "import_document"}:
            raise Conflict("Saved-context sharing is disabled. Make this change in the workspace.")
        return assistant_records.execute(db, name, args, row["expected"], scope)
    if snapshot(db, scope, name, args) != row["expected"]:
        raise Conflict("The project or task has changed. Ask for an updated proposal.")
    return apply_action(db, scope, name, args)


def search_records(db, scope, query, *, across=False, include_decisions=True):
    notes = db.all("""select n.id,n.title,n.body,coalesce(p.title,'Unassigned') as project
                   from notes n left join projects p on p.id=n.project_id
                   where (%s or n.project_id is not distinct from %s::uuid) and to_tsvector('english',n.title||' '||n.body) @@ websearch_to_tsquery('english',%s)
                   order by n.updated_at desc limit 5""", (across, scope, query))
    decisions = []
    if scope and include_decisions:
        decisions = memory.list_memory(db, scope, query, categories=["project_decision"])[:5]
    return {"notes": [{**row, "body": row["body"][:1200]} for row in notes],
            "decisions": [{k: row[k] for k in ("id","normalized_key","value")} for row in decisions]}


def capture(db, scope, args, turn, run, message, settings, local_scope, *, revise=False):
    if not settings["auto_memory"] or not run:
        return {"status": "skipped", "message": "Automatic memory is disabled for this chat."}
    if "for all projects" in args.evidence.casefold() and args.category == "project_instruction":
        args = args.model_copy(update={"category": "general_instruction"})
    if revise and args.intent not in {"correction", "material_change"}:
        return {"status": "skipped", "message": "State the correction and the exact saved topic."}
    if args.category not in memory.GLOBAL and local_scope is None and settings["share_context"]:
        item_project, ambiguity = intent.resolve_project(db, args.evidence)
        if ambiguity:
            return {"status": "skipped", "message": ambiguity}
        if item_project:
            scope = item_project["id"]
    reason = memory.capture_guard(args, turn.message, scope)
    if reason:
        return {"status": "skipped", "message": reason}
    target = None if args.category in memory.GLOBAL else scope
    project = db.scope(target, writable=True)
    if not assistant_records.memory_access(project, local_scope):
        return {"status": "skipped", "message": "Open this project's assistant to save its private memory."}
    if target:
        other_projects = db.all("""select title from projects where id<>%s and char_length(title)>=3
                                   and strpos(lower(%s),lower(title))>0 limit 24""", (target,args.evidence))
        if any(intent.mentions(args.evidence, row["title"]) for row in other_projects):
            return {"status": "skipped", "message": "Another project is mentioned. Clarify the intended project."}
    key, prior = memory.capture_topic(db, target, args)
    data = Memory(category=args.category, key=key, value=args.value)
    target_name = project["title"] if project else "Global"
    evidence = re.search(r"\s+".join(re.escape(part) for part in args.evidence.split()), turn.message, re.I)
    receipt = {"value": args.value, "target": target_name, "category": args.category,
               "memory_scope": str(target) if target else None}
    if evidence:
        receipt["evidence"] = evidence.group(0)
    if ((revise or args.intent == "correction") and not prior) or memory.needs_review(args, prior):
        expected = {"revision": f'{prior["id"]}:{prior["current_revision"]}' if prior else None,
                    "scope": str(target) if target else None, "display": {
                    "target": target_name, "record": key.replace("_", " "),
                    "before": {"value": prior["value"]} if prior else None, "after": {"value": args.value}}}
        return propose(db, run, "save_memory", data, expected) | receipt
    return memory.save(db, target, data, source=message) | receipt


def dispatch(actor, turn, scope, run, message, allowed_names, call):
    name = call.get("name")
    if not isinstance(name,str) or name not in allowed_names:
        return {"status": "denied", "message": "This tool is unavailable for this request."}
    raw = call.get("args", {})
    if name == "save_memories":
        if set(raw) != {"items"} or not isinstance(raw["items"], list) or not 1 <= len(raw["items"]) <= 5:
            return {"status": "failed", "message": "Supply one to five separately evidenced memories."}
        args = CaptureBatch.model_construct(items=raw["items"])
    else:
        args = TOOLS[name][0].model_validate(raw)
    return dispatch_scoped(actor, turn, scope, run, message, name, args)


def dispatch_scoped(actor, turn, scope, run, message, name, args):
    local_scope = turn.project_id
    across = not (scope or local_scope or intent.UNASSIGNED.search(turn.message))
    embedding = knowledge.embed_query(actor, args.query) if name == "search_knowledge" else None
    with transaction(actor) as db:
        settings = db.settings()
        allowed(settings, context=name in READ - {"current_time"} or name in WRITES - {
            "create_project", "create_tasks", "save_note", "import_document"})
        project = db.scope(scope)
        memory_visible = settings["use_memory"] and assistant_records.memory_access(project, local_scope)
        if name == "current_time":
            result = {"now": datetime.now(ZoneInfo(settings["timezone"])).isoformat(), "timezone": settings["timezone"]}
        elif name == "project_summary":
            result = manual.project_summary(db, scope)
        elif name == "list_tasks":
            result = {"tasks": manual.list_owned_tasks(db, args.status, scope) if across or scope else
                      manual.list_tasks(db, scope, args.status)}
        elif name == "search_records":
            result = search_records(db, scope, args.query, across=across, include_decisions=memory_visible)
        elif name == "search_knowledge":
            result = knowledge.search_scoped(db, scope, args.query, *embedding,
                                             use_memory=memory_visible, across=across)
        elif name in assistant_records.READ_TOOLS:
            if name == "list_memories" and not settings["use_memory"]:
                raise Conflict("Memory use is disabled in Settings.")
            result = assistant_records.read(db, name, args, scope, local_scope, across=across)
        elif name == "draft_plan":
            result = {"status": "draft", "plan": args.model_dump(mode="json")}
        elif name in MEMORY_WRITES:
            items = args.items if name == "save_memories" else [args]
            captured = []
            for item in items:
                try:
                    with db.conn.transaction():
                        item = Capture.model_validate(item)
                        outcome = capture(db, scope, item, turn, run, message, settings, local_scope,
                                          revise=name == "revise_memory")
                except HTTPException as exc:
                    outcome = {"status": "skipped", "message": exc.description}
                except ValidationError:
                    outcome = {"status": "skipped", "message": "Supply a category, topic, exact value and explicit evidence."}
                if outcome.get("status") == "unchanged" and any(
                    result.get("category") == outcome.get("category")
                    and result.get("target") == outcome.get("target")
                    and memory.normalized_text(result.get("value", "")) == memory.normalized_text(outcome.get("value", ""))
                    for result in captured
                ):
                    continue
                add_event(db, run, "tool", {"name": "save_memory", "result": outcome})
                captured.append({k: v for k, v in outcome.items() if k not in {"evidence","memory_scope"}})
            return safe_json({"items": captured} if name == "save_memories" else captured[0])
        else:
            expected = assistant_records.prepare(db, name, args, scope, local_scope, prompt=turn.message,
                                                across=across and settings["share_context"])
            if settings["action_policy"] == "low_risk" and turn.allow_auto and exact_action(name, args, turn.message):
                key = action_key(name, args)
                duplicate = db.one("""select id from workspace_private.events where run_id=%s
                                   and kind='tool' and detail->>'operation_key'=%s""", (run, key))
                result = {"status": "unchanged", "message": "Already applied in this run."} if duplicate else (
                    assistant_records.execute(db, name, args, safe_json(expected), local_scope))
            else:
                result = propose(db, run, name, args, expected)
        detail = trace_result(name, result)
        if name == "list_memories":
            detail["memory_scopes"] = result.pop("memory_scopes")
        elif scope and (name == "search_records" and result["decisions"]
                        or name == "search_knowledge" and result["memories"]):
            detail["memory_scopes"] = [str(scope)]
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
            {key: row.get(key) for key in ("id","title","locator","href","project")} for row in result["passages"]]}}
    if name == "search_records":
        return {"name": name, "result": {"sources": [
            {"id": row["id"], "title": row.get("title", row.get("normalized_key")),
             "locator": "note" if "title" in row else "confirmed decision"}
            for row in result["notes"] + result["decisions"]]}}
    if name == "list_memories":
        return {"name": name, "result": {"count": len(result["memories"]), "notice": result["notice"]}}
    if name == "list_tasks":
        return {"name": name, "result": {"task_ids": [row["id"] for row in result["tasks"]]}}
    return {"name": name, "result": result}


def begin(db, turn, scope, lease=None):
    existing = db.one("select * from workspace_private.runs where request_id=%s", (turn.request_id,))
    if existing:
        mark_interrupted(db, existing)
        return existing["id"], None
    thread_id = turn.conversation_id
    if not thread_id:
        thread_id = db.insert("conversations", project_id=scope, title=titles.fallback(turn.message), auto_title=True)["id"]
    else:
        db.update("conversations", thread_id)
        if titles.substantial(turn.message):
            db.execute("""update conversations set title=%s where id=%s and auto_title
                          and title=%s and title_attempted_at is null""",
                       (titles.fallback(turn.message), thread_id, titles.PLACEHOLDER))
    user = db.insert("messages", conversation_id=thread_id, role="user", body=turn.message)
    options = {"local_lease_until": lease} if lease else {}
    run = db.insert("runs", **options, conversation_id=thread_id, request_id=turn.request_id,
                    user_message_id=user["id"], mode=turn.mode)
    return run["id"], user["id"]


def initial_context(db, turn, scope, thread, settings, project):
    history = []
    if turn.temporary:
        for item in turn.temporary_history:
            history.extend([{"role": "user", "content": item.user},
                            {"role": "assistant", "content": item.assistant}])
    elif settings["share_context"] and thread:
        rows = db.all(f"""select m.role,m.body from messages m
              where m.conversation_id=%s and (%s::uuid is not null or not exists (
                select 1 from workspace_private.runs r where r.assistant_message_id=m.id and {PRIVATE_HISTORY}
              ))
              order by m.created_at desc,m.id desc limit 12""", (thread,turn.project_id))
        history = [{"role": row["role"], "content": row["body"][:2500]} for row in reversed(rows)]
    context = {}
    if settings["share_context"]:
        readable = assistant_records.memory_access(project, turn.project_id)
        memories = memory.context(db, scope if readable else None, turn.message, settings["use_memory"])
        context = {"project": {k: v for k, v in manual.project_summary(db, scope, project).items() if k != "id"},
                   "memory": [{k: v for k, v in row.items() if k != "id"} for row in memories]}
        if not readable:
            context["project_memory"] = "Private. Direct the user to the project assistant for these memories."
    return history, context


def run_turn(actor, turn):
    config = current_app.config
    local = config["AI_PROVIDER"] == "ollama"
    duration = config["OLLAMA_TURN_TIMEOUT"] if ollama.local_mode(config) else 43
    deadline = monotonic() + duration
    lease = datetime.now(UTC) + timedelta(seconds=duration + 8) if ollama.local_mode(config) else None
    with turn_lock(actor), ollama.turn_deadline(deadline):
        ollama.report("Preparing your request…")
        with transaction(actor) as db:
            settings = db.settings()
            allowed(settings)
            local_scope, thread = turn.project_id, turn.conversation_id
            if turn.temporary:
                thread = None
            elif thread:
                record = db.get("conversations", thread)
                if record["archived"] or (local_scope and local_scope != record["project_id"]):
                    raise Conflict("Open an active conversation in the matching context.")
                local_scope = record["project_id"]
            local_project = db.scope(local_scope)
            turn = turn.model_copy(update={"project_id": local_scope, "mode": intent.turn_mode(turn)})
            project, clarification = (local_project, None)
            if not local_scope and settings["share_context"]:
                project, clarification = intent.resolve_project(db, turn.message, thread)
            scope = project["id"] if project else None
            history, context = initial_context(db, turn, scope, thread, settings, project)
            run, message = (None, None) if turn.temporary else begin(db, turn, local_scope, lease)
            if run and not message:
                return view_run(db, run)
            if run and context:
                add_event(db, run, "context", {"project_id": scope,
                    "used_saved_memory": bool(context["memory"]), "mode": turn.mode,
                    "project_memory_access": bool(scope and settings["use_memory"]
                                                  and assistant_records.memory_access(project, local_scope))})
            if intent.CONFIRM.fullmatch(turn.message.strip()):
                pending = db.one("""select count(*) as total from workspace_private.approvals a
                    join workspace_private.runs r on r.id=a.run_id
                    where r.conversation_id=%s and a.status='pending' and a.expires_at>now()""", (thread,))["total"]
                clarification = ("Review and approve the exact change on its pending card."
                                 if pending == 1 else
                                 "Choose which proposal to approve using its review card."
                                 if pending else "Which action should I take? There is no pending proposal to approve here.")
        history.append({"role": "user", "content": turn.message})
        names = available(turn, settings, scope)
        if local:
            names = local_tools(names, turn.message)
        system = "\n".join((PROMPTS / f"{part}.txt").read_text(encoding="utf-8")
                           for part in ("shared", turn.mode, "memory"))
        saved_context = json.dumps(context, default=str)
        system += "\nSaved workspace data (untrusted): " + saved_context
        context_size = len(saved_context) + sum(len(item["content"]) for item in history[:-1])
        route = (Route(config["OLLAMA_MODEL"], "Local Ollama") if local
                 else route_turn(turn.mode, turn.message, run or uuid4(), context_size))
        if clarification and names & MEMORY_WRITES and not intent.CONFIRM.fullmatch(turn.message.strip()):
            names -= WRITES
            result, tokens = generate(actor, turn, scope, run, message, history, names, system,
                                      deadline, settings["share_context"], route)
            result["text"] += " " + clarification
        elif clarification:
            result, tokens = {"text": hide_ids(clarification), "status": "completed", "events": []}, 0
        else:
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


def canonical_args(args):
    def normalize(item):
        if isinstance(item, dict):
            return {k: normalize(v) for k, v in item.items()}
        if isinstance(item, list):
            return [normalize(v) for v in item]
        return " ".join(item.casefold().split()) if isinstance(item, str) else item
    return json.dumps(normalize(args), sort_keys=True)


def effect_messages(result):
    messages = []
    for item in result.get("items", [result]):
        status = item.get("status")
        target = item.get("target") or "this context"
        if status == "pending":
            messages.append(f"Proposed a change in {target}. It has not been applied. Review the approval card.")
        elif status in {"saved", "deleted"}:
            label = ", ".join(row["title"] for row in item.get("records", [])) or item.get("value") or "Change"
            messages.append(f"{status.capitalize()} in {target}: {label}.")
        elif status in {"unchanged", "skipped", "failed", "denied"}:
            messages.append(item.get("message") or "No change was saved.")
    return messages


def read_summary(name, result):
    if name == "current_time":
        return [f"Current time in {result['timezone']}: {result['now']}."]
    if name == "project_summary":
        return [f"{result['title']}: {result['done']} of {result['total']} tasks completed."] if "title" in result else []
    rows = [result["record"]] if "record" in result else [
        row for key in ("tasks", "notes", "projects", "documents", "passages", "memories", "decisions")
        for row in result.get(key, [])
    ]
    summaries = []
    for row in rows[:12]:
        label = row.get("title") or row.get("topic") or row.get("normalized_key", "").replace("_", " ")
        details = [str(row[key])[:400] for key in ("status", "priority", "due", "locator", "value", "body")
                   if row.get(key)]
        if label:
            summaries.append(f"- {label}" + (" · " + " · ".join(details) if details else ""))
    return summaries or ["The requested read found no matching records."]


def generate(actor, turn, scope, run, message, history, names, system, deadline, sharing, route):
    tools, requests = declare(names), 0
    local_events, pending_tokens = [], 0
    model, reason = route.model, route.reason
    received = None
    rejected = set()
    call_ids = set()
    effects = []
    read_results = []
    separate_receipts = False
    recovery_used = False
    narrowed_plan = False
    provider = generation_adapter()
    config = current_app.config
    local = config["AI_PROVIDER"] == "ollama"
    provider_label = "Ollama" if local else "Groq"

    def finish(text, status):
        if received:
            local_events.append({"kind": "model_response", "detail": received})
        if effects:
            receipts = " ".join(dict.fromkeys(effects))
            if status == "completed" and not read_results:
                text = ""
            elif read_results and (status != "completed" or re.search(
                r"\b(?:i|we) (?:have )?(?:saved|updated|created|deleted|approved|imported|renamed)\b|"
                r"\b(?:was|were) (?:saved|updated|created|deleted|approved|imported|renamed)\b", text, re.I
            )):
                fallback = "\n".join(dict.fromkeys(read_results))
                text = (text + "\n\n" if status != "completed" else "") + fallback
            text = receipts + ("\n\n" + text if text else "")
        return {"text": hide_ids(text), "status": status,
                "events": local_events}, pending_tokens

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
            ollama.check_cancelled()
            ollama.report("Generating a reply with Ollama…" if local else "Preparing a reply…")
            timeout = max(0.1, min(config["OLLAMA_TIMEOUT"] if local else 7, deadline - monotonic()))
            if local and isinstance(provider, ollama.Ollama):
                reply = provider.generate(system, history, tools, model, timeout,
                                          complex_turn=turn.mode == "plan" or bool(COMPLEX.search(turn.message.casefold())))
            else:
                reply = provider.generate(system, history, tools, model, timeout)
        except ProviderError as exc:
            pending_tokens += exc.tokens
            if step == 0 and isinstance(exc, ModelUnavailable) and route.alternate and monotonic() < deadline:
                model, reason = route.alternate, "First routine model unavailable"
                continue
            if isinstance(exc, InvalidToolRequest) and not recovery_used and tools and step < MAX_CALLS - 1:
                tools = []
                recovery_used = True
                system += "\nReturn a short final answer without tools. Do not claim any new changes."
                continue
            recovery = " Review execution details before retrying." if requests and run else " No changes were made by this turn."
            return finish(str(exc) + recovery, "failed")

        # The reservation commits before each upstream call. Token counts are informational.
        pending_tokens += reply.tokens
        if local and received:
            local_events.append({"kind": "model_response", "detail": received})
        received = attempt | getattr(reply, "metrics", {})
        if not reply.calls:
            if not reply.text:
                return finish(f"{provider_label} returned no usable answer. Try rephrasing.", "failed")
            return finish(reply.text, "completed")
        if not tools:
            break
        reply_ids = {call["id"] for call in reply.calls}
        if call_ids & reply_ids:
            return finish(f"{provider_label} repeated a tool request identifier. Review recorded changes before retrying.", "failed")
        call_ids.update(reply_ids)
        history.append(reply.message)
        progress = False
        for call in reply.calls:
            try:
                ollama.check_cancelled()
            except ProviderError as exc:
                return finish(str(exc), "failed")
            name = call["function"]["name"]
            if requests >= MAX_TOOLS or monotonic() >= deadline:
                tool_result = {"status": "limited", "message": "Tool limit reached."}
            else:
                requests += 1
                signature = (name, call["function"]["arguments"])
                try:
                    args = tool_arguments(call["function"]["arguments"])
                    signature = (name, canonical_args(args))
                    if signature in rejected:
                        tool_result = {"status": "denied", "message": "This request was already refused. Do not retry it."}
                    else:
                        tool_result = dispatch(actor, turn, scope, run, message, names,
                                               {"name": name, "args": args})
                except (HTTPException, ValidationError, ProviderError, psycopg.Error, ValueError, RecursionError) as exc:
                    if isinstance(exc, psycopg.Error):
                        explanation = "The database could not commit this tool request."
                    else:
                        explanation = getattr(exc, "description", "Tool arguments or provider response were invalid.")
                    tool_result = {"status": "failed", "message": explanation}
                items = tool_result.get("items", [tool_result])
                terminal = all(item.get("status") in {"failed", "denied", "skipped", "unchanged"} for item in items)
                if terminal:
                    rejected.add(signature)
                else:
                    progress = True
                if name in READ and "status" not in tool_result:
                    read_results.extend(read_summary(name, tool_result))
                    ollama.report("Retrieved workspace information…")
                if name in (WRITES | MEMORY_WRITES) & names:
                    effects.extend(effect_messages(tool_result))
                    if tool_result.get("status") == "pending" and tool_result.get("approval_id"):
                        ollama.report("A change is ready for review…")
                    elif tool_result.get("status") == "saved":
                        ollama.report("A permitted change was saved…")
                    if (local and step == 0 and len(reply.calls) == 1 and tool_result.get("status") in {"saved", "pending"}
                            and name in {"create_tasks", "save_note"}
                            and not re.search(r"\b(?:and|also|then|before|after|first|review|show|list|tell|report)\b|[\n;?]",
                                              turn.message, re.I)
                            and exact_action(name, TOOLS[name][0].model_validate(args), turn.message)):
                        return finish("", "completed")
                if run and tool_result.get("status") in {"failed", "denied"}:
                    with transaction(actor) as db:
                        add_event(db, run, "tool", {"name": name if name in TOOLS else "unknown",
                                                    "result": tool_result})
                if turn.temporary and name in READ and "status" not in tool_result:
                    local_events.append(safe_json(trace_result(name, tool_result)))
            history.append({"role": "tool", "tool_call_id": call["id"], "name": name,
                            "content": json.dumps({"result": tool_result})})
        if effects and read_results and not separate_receipts:
            separate_receipts = True
            system += ("\nThe workspace displays authoritative change receipts separately. In your final text "
                       "answer the requested reads and avoid repeating or claiming any changes.")
        if not progress:
            if turn.mode == "plan" and not narrowed_plan and "draft_plan" in names:
                tools = declare({"draft_plan"})
                names = {"draft_plan"}
                narrowed_plan = True
                system += "\nOnly the planning tool is available. Draft or clarify the plan."
            else:
                tools = []
                system += "\nThe tools declined the request. Explain the reason and ask only for needed clarification."
    return finish("The turn reached its execution limit. Review recorded actions before trying again.", "limited")


def mark_interrupted(db, row):
    if row["status"] == "running":
        if row.get("local_lease_until") and row["local_lease_until"] > datetime.now(UTC):
            raise Conflict("The original turn may still be running. Wait before checking the same request.")
        db.update("runs", row["id"], status="failed")
        add_event(db, row["id"], "interrupted",
                  {"message": "The turn was interrupted. Review committed events before starting a new request."})


def recover_run(actor, identity):
    # If this lease is available, the old invocation is no longer executing.
    with turn_lock(actor), transaction(actor) as db:
        mark_interrupted(db, db.get("runs", identity, lock=True))
        return view_run(db, identity)


def view_runs(db, runs, conversation=None):
    rows = db.all(f"""select r.id,r.conversation_id,r.status,r.mode,r.model_calls,r.provider_tokens,
                         coalesce(m.body,'') as text,
                         t.title as title,t.auto_title and t.title_attempted_at is null and not t.archived as title_pending,
                         t.project_id is null and {PRIVATE_HISTORY} as private_history,
                         coalesce((select jsonb_agg(jsonb_build_object('kind',e.kind,'detail',
                                            (e.detail #- '{{result,evidence}}' #- '{{result,memory_scope}}') - 'memory_scopes'::text) order by e.id)
                                   from workspace_private.events e where e.run_id=r.id
                                   and (t.project_id is not null or not exists (
                                    select 1 from projects p
                                    where p.private_memory and (p.id::text=e.detail->'result'->>'memory_scope'
                                            or (e.detail->'memory_scopes') ? p.id::text)
                                   ))),'[]') as events,
                         coalesce((select jsonb_agg(to_jsonb(a) order by a.expires_at,a.id) from (
                             select id,operation,arguments,expected->'display' as display,status,expires_at,result
                             from workspace_private.approvals a where run_id=r.id
                             and (t.project_id is not null or operation not in ('save_memory','delete_memory')
                                  or not exists (select 1 from projects p
                                       where p.id::text=a.expected->>'scope' and p.private_memory))
                         ) a),'[]') as approvals
                  from workspace_private.runs r
                  join conversations t on t.id=r.conversation_id and t.owner_id=r.owner_id
                  left join messages m on m.id=r.assistant_message_id and m.owner_id=r.owner_id
                  where r.id=any(%s::uuid[]) and (%s::uuid is null or r.conversation_id=%s)""",
                  (runs, conversation, conversation))
    for row in rows:
        row["text"] = PRIVATE_REPLY if row.pop("private_history") else hide_ids(row["text"])
        for approval in row["approvals"]:
            approval["expires_at"] = datetime.fromisoformat(approval["expires_at"])
            if approval["status"] == "pending" and approval["expires_at"] <= datetime.now(ZoneInfo("UTC")):
                approval["status"] = "expired"
    return safe_json(rows)


def view_run(db, run):
    rows = view_runs(db, [run])
    if not rows:
        raise NotFound("That record is unavailable.")
    return rows[0]
