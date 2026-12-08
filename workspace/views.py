import json
from hashlib import sha256
from queue import Empty, Full, Queue
from threading import BoundedSemaphore, Event, Thread
from contextlib import nullcontext
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import sql
from werkzeug.exceptions import HTTPException
from flask import (Blueprint, Response, abort, current_app, flash, g, jsonify, make_response, redirect,
                   render_template, request, url_for)

from . import agent, auth, knowledge, manual, memory, ollama, titles
from .provider import ProviderError
from .db import transaction, turn_lock
from .models import Conversation, DocumentText, Memory, NewChat, Note, Project, Settings, Task, Turn
from .quota import allowed, generation_enabled, usage_status

pages = Blueprint("pages", __name__)
STREAM_SLOT = BoundedSemaphore(1)
NAV = [("assistant","Assistant","spark"),("projects","Projects","folder"),
       ("tasks","Tasks","check"),("knowledge_page","Knowledge","book"),("memory_page","Memory","memory"),
       ("today","Today","sun"),("settings","Settings","gear")]


def uid(value):
    if not value:
        return None
    try:
        return UUID(str(value))
    except (ValueError, TypeError):
        abort(400, "Invalid record identifier.")


def form_data(fields):
    return {key: (request.form[key] or None) if key == "due" else request.form[key]
            for key in fields if key in request.form}


def actor_db():
    if not current_app.config["DATABASE_URL"] and not current_app.config.get("TESTING"):
        abort(503, "Configure the workspace database connection.")
    return transaction(g.user["id"])


def workspace_view(db, endpoint, title, **context):
    projects = db.all("select id,title,status from projects order by status='archived',lower(title) limit 150")
    return render_template("workspace.html", nav=NAV, page=endpoint, title=title,
                           projects=projects, **context,
                           local_generation=current_app.config["AI_PROVIDER"] == "ollama",
                           embedding_provider=current_app.config["EMBEDDING_PROVIDER"])


@pages.get("/health")
def health():
    return {"status": "ok"}


@pages.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("login.html")
    email = request.form.get("email", "").strip()
    password = request.form.get("password", "")
    if not 3 <= len(email) <= 254 or not 1 <= len(password) <= 512:
        return render_template("login.html", error="Enter a valid email and password."), 400
    response = auth.auth_request("POST", "token?grant_type=password", payload={"email": email, "password": password})
    if response.status_code == 429:
        return render_template("login.html", error="Too many login attempts. Try again later."), 429
    if response.status_code >= 500:
        abort(503,"Supabase Auth is temporarily unavailable.")
    if not response.is_success or not response.json().get("access_token"):
        return render_template("login.html", error="The email or password could not be verified."), 401
    data = response.json()
    reply = make_response(redirect(url_for("pages.assistant")))
    auth.set_cookie(reply, auth.ACCESS, data["access_token"], min(int(data.get("expires_in", 3600)), 3600))
    return reply


@pages.post("/logout")
def logout():
    token = request.cookies.get(auth.ACCESS)
    if token:
        try:
            auth.auth_request("POST", "logout?scope=local", token)
        except Exception:
            # Local access is removed even if the upstream session endpoint is unavailable.
            pass
    response = make_response(redirect(url_for("pages.login")))
    response.delete_cookie(auth.ACCESS, path="/", samesite="Lax", httponly=True,
                           secure=current_app.config["COOKIE_SECURE"])
    return response


@pages.get("/")
def today():
    with actor_db() as db:
        current = datetime.now(ZoneInfo(db.settings()["timezone"])).date()
        tasks = db.all("""select t.*,p.title as project_title from tasks t left join projects p on p.id=t.project_id
                       where t.status<>'done' and (p.status is null or p.status<>'archived')
                       order by t.due nulls last,t.priority='high' desc,t.created_at limit 100""")
        active = db.all("""select p.*,count(t.id) as total,count(t.id) filter(where t.status='done') as done
                        from projects p left join tasks t on t.project_id=p.id
                        where p.status='active' group by p.id order by p.due nulls last,p.title limit 100""")
        totals = db.one("""select count(*) as pending,count(*) filter(where t.due=%s) as due,
                         count(*) filter(where t.due<%s) as overdue from tasks t
                         left join projects p on p.id=t.project_id where t.status<>'done'
                         and (p.status is null or p.status<>'archived')""", (current,current))
        return workspace_view(db, "today", "Today", tasks=tasks, active=active, date=current, totals=totals)


@pages.route("/projects", methods=["GET", "POST"])
def projects():
    with actor_db() as db:
        if request.method == "POST":
            record = db.insert("projects", **Project.model_validate(form_data(Project.model_fields)).model_dump(),
                               private_memory=request.form.get("private_memory") == "yes")
            flash("Project created.")
            return redirect(url_for("pages.project", project_id=record["id"]))
        records = db.all("""select p.*, count(t.id) total,count(t.id) filter(where t.status='done') done
                         from projects p left join tasks t on t.project_id=p.id
                         group by p.id order by p.status='archived',p.created_at desc limit 150""")
        return workspace_view(db, "projects", "Projects", records=records)


@pages.route("/projects/<uuid:project_id>", methods=["GET","POST"])
def project(project_id):
    tab = request.args.get("tab","overview")
    if tab not in {"overview","tasks","knowledge","decisions","rules"}:
        abort(404)
    guard = turn_lock(g.user["id"]) if request.method == "POST" and request.form.get("privacy_present") == "yes" else nullcontext()
    with guard, actor_db() as db:
        record = db.scope(project_id)
        if request.method == "POST":
            data = Project.model_validate(form_data(Project.model_fields))
            changes = data.model_dump()
            if request.form.get("privacy_present") == "yes":
                changes["private_memory"] = request.form.get("private_memory") == "yes"
            db.update("projects", project_id, **changes)
            flash("Project updated.")
            return redirect(url_for("pages.project", project_id=project_id, tab=tab))
        rows = None
        if tab in {"decisions", "rules"}:
            categories = ["project_decision"] if tab == "decisions" else [
                "project_instruction", "project_workflow", "project_memory"]
            rows = memory.list_memory(db, project_id, categories=categories)
        summary = manual.project_summary(db, project_id, record) if tab == "overview" else None
        project_tasks = db.all("select * from tasks where project_id=%s order by status='done',due nulls last limit 150",
                               (project_id,)) if tab == "tasks" else []
        notes, documents = resources(db, project_id) if tab == "knowledge" else ([], [])
        return workspace_view(db, "projects", record["title"], project=record, tab=tab, scope=project_id,
                              summary=summary, project_tasks=project_tasks,
                              notes=notes, documents=documents, memories=rows)


@pages.route("/tasks", methods=["GET","POST"])
def tasks():
    with actor_db() as db:
        if request.method == "POST":
            scope = uid(request.form.get("project_id"))
            record_id = uid(request.form.get("record_id"))
            if request.form.get("action") == "delete":
                if not record_id or request.form.get("confirm") != "yes":
                    abort(400,"Confirm deletion.")
                db.delete("tasks", record_id)
                flash("Task deleted.")
            else:
                manual.write_task(db, scope, Task.model_validate(form_data(Task.model_fields)), record_id)
                flash("Task saved.")
            if request.form.get("return") == "project" and scope:
                return redirect(url_for("pages.project", project_id=scope, tab="tasks"))
            return redirect(url_for("pages.tasks"))
        state = request.args.get("status", "any")
        priority = request.args.get("priority", "any")
        project_filter = request.args.get("project","any")
        scope = uid(project_filter) if project_filter not in {"any","global"} else None
        db.scope(scope)
        rows = db.all("""select t.*,p.title as project_title from tasks t left join projects p on p.id=t.project_id
                         where (%s='any' or t.status=%s) and (%s='any' or t.priority=%s)
                         and (%s='any' or t.project_id is not distinct from %s::uuid)
                         order by t.status='done',t.due nulls last,t.created_at desc limit 150""",
                      (state,state,priority,priority,project_filter,scope))
        return workspace_view(db, "tasks", "All tasks", tasks=rows, status_filter=state,
                              priority_filter=priority, project_filter=project_filter)


def resources(db, scope):
    column, _, _ = knowledge.embedding_space()
    documents = db.all(sql.SQL("""select d.*,count(c.id) as passages,count(c.{field}) as indexed
                 from documents d left join chunks c on c.document_id=d.id and c.owner_id=d.owner_id
                 where d.project_id is not distinct from %s::uuid
                 group by d.id order by d.created_at desc limit 100""").format(field=sql.Identifier(column)), (scope,))
    if column == "nomic_embedding":
        for doc in documents:
            doc["status"] = "ready" if doc["indexed"] == doc["passages"] else "partial" if doc["indexed"] else "pending"
    return (db.all("select * from notes where project_id is not distinct from %s::uuid order by updated_at desc limit 100",
                   (scope,)), documents)


def knowledge_redirect(scope, back):
    return redirect(url_for("pages.project", project_id=scope, tab="knowledge") if back == "project" and scope
                    else url_for("pages.knowledge_page", project=scope))


def knowledge_view(db, scope, query, embedding=(None, None)):
    selected = db.scope(scope)
    notes, documents = resources(db, scope)
    records = agent.search_records(db, scope, query) if query else None
    results = knowledge.search_scoped(db, scope, query, *embedding) if query else None
    return workspace_view(db, "knowledge_page", "Knowledge", selected=selected, scope=scope,
                          notes=notes, documents=documents, query=query, results=results, records=records)


@pages.get("/knowledge")
def knowledge_page():
    scope, query = uid(request.args.get("project")), request.args.get("q", "").strip()[:500]
    with actor_db() as db:
        return knowledge_view(db, scope, query)


@pages.post("/knowledge/search")
def knowledge_search():
    query = request.form.get("q", "").strip()[:500]
    scope = uid(request.form.get("project"))
    if not query:
        with actor_db() as db:
            return knowledge_view(db, scope, query)
    if scope:
        with actor_db() as db:
            db.scope(scope)
    with knowledge.turn_lock(g.user["id"]):
        embedding = knowledge.embed_query(g.user["id"], query)
    with actor_db() as db:
        return knowledge_view(db, scope, query, embedding)


@pages.post("/notes")
def save_note():
    scope = uid(request.form.get("project_id"))
    identity = uid(request.form.get("record_id"))
    with actor_db() as db:
        if request.form.get("action") == "delete":
            if not identity or request.form.get("confirm") != "yes":
                abort(400,"Confirm deletion.")
            db.delete("notes", identity)
            flash("Note deleted.")
        else:
            manual.write_note(db, scope, Note.model_validate(form_data(Note.model_fields)), identity)
            flash("Note saved.")
    return knowledge_redirect(scope, request.form.get("return"))


@pages.post("/documents")
def upload():
    scope = uid(request.form.get("project_id"))
    file = request.files.get("file")
    if not file or not file.filename:
        abort(400,"Choose a document.")
    with actor_db() as db:
        doc = knowledge.upload(db, scope, file.filename, file.stream.read(knowledge.MAX_BYTES+1))
    statuses = knowledge.auto_index(g.user["id"], "document", [doc["id"]])
    flash("Document saved. " + statuses.get(str(doc["id"]), "Keyword search is ready. See the document for indexing."))

    return knowledge_redirect(scope, request.form.get("return"))


@pages.post("/documents/<uuid:identity>")
def document_action(identity):
    action = request.form.get("action")
    with actor_db() as db:
        doc = db.get("documents", identity)
        if action == "delete":
            if request.form.get("confirm") != "yes":
                abort(400,"Confirm deletion.")
            db.delete("documents", identity)
        elif action == "replace":
            data = DocumentText.model_validate({"title":doc["title"], "text":request.form.get("text")})
            knowledge.update_text(db, identity, None, data.text)
    if action == "replace":
        statuses = knowledge.auto_index(g.user["id"], "document", [identity])
        flash("Document updated. " + statuses.get(str(identity), "Keyword search is ready. See the document for indexing."))
    elif action in {"index","reset"}:
        flash(knowledge.index_document(g.user["id"], identity, reset=action == "reset"))
    elif action == "delete":
        flash("Document and its passages deleted.")
    else:
        abort(400,"Invalid document action.")
    return knowledge_redirect(doc["project_id"], request.form.get("return"))


@pages.route("/memory", methods=["GET","POST"])
def memory_page():
    raw_scope = request.values.get("project")
    scope = uid(raw_scope) if raw_scope != "all" else None
    with actor_db() as db:
        db.scope(scope)
        if request.method == "GET":
            query = request.args.get("q","").strip()[:140]
            all_scopes = raw_scope in {None, "all"}
            rows = memory.list_memory(db, scope, query, all_scopes=all_scopes)
            return workspace_view(db, "memory_page", "Memory", rows=rows, scope=scope, query=query,
                                  all_scopes=all_scopes)
        if request.form.get("confirm") != "yes":
            abort(400,"Confirm that this is a current record.")
        data = Memory.model_validate(form_data(Memory.model_fields))
        receipt = memory.save(db, scope, data)
    flash("Memory saved.")
    if receipt["status"] == "saved":
        statuses = knowledge.auto_index(g.user["id"], "memory", [UUID(receipt["memory_id"])])
        if statuses.get(receipt["memory_id"]) not in {None, "Ready"}:
            flash(statuses[receipt["memory_id"]])
    return redirect(url_for("pages.memory_page", project=scope))


@pages.route("/memory/<uuid:identity>", methods=["GET","POST"])
def memory_detail(identity):
    with actor_db() as db:
        item = db.get("memories", identity)
        if request.method == "GET":
            versions = db.all("""select revision,previous_revision,value,source_message_id,created_at
                               from memory_revisions where memory_id=%s order by revision desc""",(identity,))
            return workspace_view(db,"memory_page","Memory revision history",item=item,versions=versions)
        action = request.form.get("action")
        if action == "delete" and request.form.get("confirm") == "yes":
            db.delete("memories", identity)
            flash("Memory and its embeddings deleted. Original messages remain.")
        elif action == "edit":
            data = Memory.model_validate({"category":item["category"],"key":item["normalized_key"],
                                          "value":request.form.get("value")})
            memory.save(db, item["project_id"], data)
            flash("Revision saved.")
        elif action == "undo":
            try:
                revision = int(request.form.get("revision", ""))
            except ValueError:
                abort(400, "Select a valid revision.")
            memory.undo(db, identity, revision)
            flash("Memory revision undone.")
        elif action != "index":
            abort(400,"Confirm the requested memory action.")
    if action == "edit":
        knowledge.auto_index(g.user["id"], "memory", [identity])
    if action == "index":
        knowledge.index_memory(g.user["id"], identity)
        flash("Active memory indexed.")
    return redirect(url_for("pages.memory_page"))


@pages.route("/settings", methods=["GET","POST"])
def settings():
    with actor_db() as db:
        if request.method == "POST":
            flags = {key: request.form.get(key) == "yes"
                     for key in ("ai_allowed","share_context","auto_memory","use_memory")}
            data = Settings.model_validate(form_data({"display_name","timezone","action_policy"}) | flags)
            previous = db.settings(lock=True)
            confirmed = request.form.get("permission_confirmation") == data.action_policy
            retained = previous["action_policy"] == data.action_policy and previous.get("persistent_agent_consent", False)
            persistent = data.action_policy != "approval" and (confirmed or retained)
            if data.action_policy != "approval" and not persistent and previous["action_policy"] != data.action_policy:
                abort(400, "Confirm the selected persistent permission before saving.")
            auto_index = (request.form.get("auto_index") == "yes" if "index_preference" in request.form
                          else previous.get("auto_index", True))
            db.execute("""insert into workspace_private.settings
                       (owner_id,display_name,timezone,ai_allowed,share_context,auto_memory,use_memory,action_policy,persistent_agent_consent,auto_index)
                       values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict (owner_id) do update set
                       display_name=excluded.display_name,timezone=excluded.timezone,ai_allowed=excluded.ai_allowed,
                       share_context=excluded.share_context,auto_memory=excluded.auto_memory,
                       use_memory=excluded.use_memory,action_policy=excluded.action_policy,
                       persistent_agent_consent=excluded.persistent_agent_consent,auto_index=excluded.auto_index""",
                       (g.user["id"], *data.model_dump().values(), persistent, auto_index))
            flash("Settings saved.")
            return redirect(url_for("pages.settings"))
        preferences = db.settings()
        return workspace_view(db,"settings","Settings",settings=preferences,
                              ai_server=generation_enabled(),usage=usage_status(db, preferences["timezone"]))


@pages.get("/assistant")
def assistant():
    scope, identity = uid(request.args.get("project")), uid(request.args.get("chat"))
    archived = request.args.get("archived") == "1"
    with actor_db() as db:
        thread = db.get("conversations", identity) if identity else None
        if thread:
            scope, archived = thread["project_id"], thread["archived"]
        selected = db.scope(scope)
        threads = db.all("""select id,title from conversations where project_id is not distinct from %s::uuid
                         and archived=%s order by updated_at desc limit 75""",(scope,archived))
        messages = db.all(f"""with recent_runs as (
                                select r.id,coalesce(assistant_message_id,user_message_id) as message_id,
                                       exists(select 1 from workspace_private.approvals a where a.run_id=r.id) as has_approvals,
                                       exists(select 1 from workspace_private.events e where e.run_id=r.id
                                           and (e.kind='action_plan' or (e.detail->'result'->>'status' in ('saved','deleted')
                                               and (e.detail->'result' ? 'records' or e.detail->'result' ? 'memory_id')))) as has_results,
                                       (select e.detail->>'text' from workspace_private.events e where e.run_id=r.id
                                           and e.kind='answer' order by e.id desc limit 1) as answer,
                                       {agent.PRIVATE_HISTORY} as private_history
                                from workspace_private.runs r where conversation_id=%s
                                order by created_at desc limit 100
                           ), recent_messages as (
                                select * from messages where conversation_id=%s
                                order by created_at desc,id desc limit 100
                           )
                           select m.*,r.id as run_id,r.has_approvals,r.has_results,r.answer,r.private_history from recent_messages m
                           left join recent_runs r on r.message_id=m.id order by m.created_at,m.id""",
                          (identity, identity)) if thread else []
        if identity:
            shown = [row["run_id"] for row in messages if row["run_id"]]
            older_approvals = db.all("""select distinct r.id from workspace_private.runs r
                 join workspace_private.approvals a on a.run_id=r.id where r.conversation_id=%s
                 and a.status='pending' and a.expires_at>now() and not (r.id=any(%s::uuid[]))
                 order by r.id limit 15""", (identity, shown))
        else:
            older_approvals = []
        for item in messages:
            if item["role"] == "assistant":
                item["body"] = (agent.PRIVATE_REPLY if scope is None and item.get("private_history")
                                else item["answer"] if item["answer"] is not None
                                else agent.clean_historical_answer(agent.hide_ids(item["body"])))
        settings = db.settings()
        try:
            allowed(settings)
            ai_notice = None
        except HTTPException as exc:
            ai_notice = exc.description
        return workspace_view(db,"assistant","Assistant",scope=scope,selected=selected,threads=threads,
                              thread=thread,archived=archived,messages=messages,older_approvals=older_approvals,
                              ai_notice=ai_notice,
                              draft_owner=sha256(g.user["id"].bytes).hexdigest(),
                              local_stream=ollama.local_mode(current_app.config),
                              auto_policy=settings["action_policy"], persistent_policy=settings.get("persistent_agent_consent", False),
                              prefill="Help me plan today. Ask about priorities when needed." if request.args.get("plan") else "")


@pages.post("/conversations")
def create_chat():
    data = NewChat.model_validate(form_data({"title"}) | {"project_id": uid(request.form.get("project_id"))})
    with actor_db() as db:
        db.scope(data.project_id, writable=True)
        chat = db.insert("conversations", **data.model_dump(), auto_title="title" not in request.form)
    return redirect(url_for("pages.assistant",chat=chat["id"]))


@pages.post("/conversations/<uuid:identity>")
def edit_chat(identity):
    data = Conversation.model_validate({"title":request.form.get("title"),
                                        "archived": request.form.get("archived") == "yes"})
    with actor_db() as db:
        db.update("conversations",identity,**data.model_dump(),auto_title=False)
    return redirect(url_for("pages.assistant",chat=identity))


def rendered_turn(result):
    from . import safe_markdown
    return result | {"html": str(safe_markdown(result["text"])),
                     "answer_html": str(safe_markdown(result.get("answer", result["text"])))}


@pages.post("/api/turns")
def turn():
    data = Turn.model_validate(request.get_json())
    result = agent.run_turn(g.user["id"],data)
    return jsonify(rendered_turn(result))


@pages.post("/api/turns/stream")
def stream_turn():
    if not ollama.local_mode(current_app.config):
        abort(404)
    turn = Turn.model_validate(request.get_json())
    app, actor = current_app._get_current_object(), g.user["id"]
    if not STREAM_SLOT.acquire(blocking=False):
        abort(409, "Local AI is busy. Wait for the current request to finish and retry.")
    progress = Queue(maxsize=12)
    finished, disconnected = Event(), Event()
    terminal = {}

    def publish(stage):
        try:
            progress.put_nowait(stage)
        except Full:
            pass

    def work():
        with app.app_context():
            callback = ollama.PROGRESS.set(publish)
            cancel = ollama.CANCELLED.set(disconnected.is_set)
            try:
                result = agent.run_turn(actor, turn)
                terminal["result"] = rendered_turn(result)
            except HTTPException as exc:
                terminal.update(error=exc.description, status=exc.code)
            except ProviderError as exc:
                terminal.update(error=str(exc), status=503)
            except Exception as exc:
                app.logger.error("Local stream failed (%s)", type(exc).__name__)
                terminal.update(error="The local turn could not finish. Check the same request before starting again.",
                                status=503)
            finally:
                ollama.PROGRESS.reset(callback)
                ollama.CANCELLED.reset(cancel)
                finished.set()
                STREAM_SLOT.release()

    def events():
        try:
            yield '{"progress":"Connecting to the workspace…"}\n'
            while not finished.is_set() or not progress.empty():
                try:
                    stage = progress.get(timeout=1)
                except Empty:
                    yield '{"heartbeat":true}\n'
                else:
                    yield json.dumps({"progress": stage}) + "\n"
            yield json.dumps(terminal, default=str) + "\n"
        finally:
            disconnected.set()

    try:
        Thread(target=work, daemon=True, name="workspace-local-turn").start()
    except RuntimeError:
        STREAM_SLOT.release()
        raise
    response = Response(events(), mimetype="application/x-ndjson", headers={"X-Accel-Buffering": "no"})
    response.call_on_close(disconnected.set)
    return response


@pages.post("/api/conversations/<uuid:identity>/title")
def improve_title(identity):
    return jsonify(title=titles.improve(g.user["id"],identity))


@pages.get("/api/runs/<uuid:identity>")
def run(identity):
    with actor_db() as db:
        return jsonify(agent.view_run(db,identity))


@pages.get("/api/conversations/<uuid:identity>/runs")
def history_runs(identity):
    requested = request.args.getlist("id")
    if not 1 <= len(requested) <= 12 or any(not value for value in requested):
        abort(400, "Request between 1 and 12 saved results.")
    ids = list(dict.fromkeys(uid(value) for value in requested))
    with actor_db() as db:
        db.get("conversations", identity)
        rows = {UUID(row["id"]): row for row in agent.view_runs(db, ids, conversation=identity)}
    # The currently clicked run is first. Avoid sending a large history payload.
    result, remaining = [], 192 * 1024
    for item in ids:
        if item not in rows:
            continue
        row = rows[item]
        size = len(json.dumps(row))
        if size <= remaining or not result:
            result.append(row)
            remaining -= size
    return jsonify(runs=result)


@pages.post("/api/approvals/<uuid:identity>")
def approval(identity):
    data = request.get_json()
    if not isinstance(data,dict) or data.get("choice") not in {"approve","reject"}:
        abort(400,"Choose approve or reject.")
    return jsonify(agent.resolve(g.user["id"],identity,data["choice"]))


@pages.post("/api/runs/<uuid:identity>/recover")
def recover_run(identity):
    return jsonify(agent.recover_run(g.user["id"],identity))
