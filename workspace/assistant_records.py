"""Validated workspace reads and exact approval snapshots for assistant mutations."""
import hashlib
import json
from datetime import timedelta
from uuid import UUID

from werkzeug.exceptions import Conflict, NotFound

from . import knowledge, manual, memory
from .intent import action_verbs, mentions
from .models import (DocumentPatch, DocumentText, Empty, ListRecords, NamedTarget, Note, NotePatch,
                     Project, ProjectPatch, TaskBatch, TaskUpdate)

READ_TOOLS = {
    "list_projects": (ListRecords, "Find your projects by name, with status."),
    "read_task": (NamedTarget, "Read an existing task by exact title, including its current deadline."),
    "read_note": (NamedTarget, "Read an existing note by exact title."),
    "list_documents": (ListRecords, "List document titles, locations and indexing status."),
    "list_memories": (ListRecords, "Find saved memories by topic or value within authorized memory scope."),
}
WRITE_TOOLS = {
    "create_project": (Project, "Propose a project with its exact title and metadata."),
    "update_project": (ProjectPatch, "Propose edits to the explicitly resolved project. Set status to archived to hide it."),
    "delete_project": (Empty, "Propose deleting the explicitly named empty project."),
    "create_tasks": (TaskBatch, "Propose up to five intentional new tasks in the resolved project or Unassigned."),
    "update_task": (TaskUpdate, "Patch an existing task by exact task_name, including title, deadline or completion. Read it first. Use extend_by_days relative to the current deadline."),
    "delete_task": (NamedTarget, "Propose deleting the existing task with this exact title."),
    "save_note": (Note, "Propose creating a new note with explicitly supplied or requested text."),
    "update_note": (NotePatch, "Propose editing an existing note by exact title."),
    "delete_note": (NamedTarget, "Propose deleting the existing note with this exact title."),
    "import_document": (DocumentText, "Propose a document from verbatim text already supplied by the user. Never invent a file."),
    "update_document": (DocumentPatch, "Edit a document title or replace it with verbatim user-supplied text."),
    "delete_document": (NamedTarget, "Propose deleting one document and its extracted passages and vectors."),
    "delete_memory": (NamedTarget, "Propose deleting one exact memory topic and its revision history."),
}
TABLES = {
    "read_task": "tasks", "update_task": "tasks", "delete_task": "tasks",
    "read_note": "notes", "update_note": "notes", "delete_note": "notes",
    "update_document": "documents", "delete_document": "documents",
    "delete_memory": "memories",
}
FIELDS = {
    "projects": ("title", "description", "status", "due"),
    "tasks": ("title", "description", "status", "priority", "due"),
    "notes": ("title", "body"),
    "documents": ("title", "status"),
    "memories": ("normalized_key", "category", "current_revision", "value"),
}
DELETION = {
    "projects": "Deletes the empty project. Projects with linked records must be archived or emptied first.",
    "tasks": "Deletes this task.",
    "notes": "Deletes this note and its text.",
    "documents": "Deletes this document, its extracted passages and embeddings.",
    "memories": "Deletes this memory, its revisions and embeddings. Conversation history is retained.",
}


def fingerprint(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()


def memory_access(project, local_scope):
    return not project or project["id"] == local_scope or not project["private_memory"]


def memory_target(db, identity, scope, local_scope, record_name=None):
    if scope and not memory_access(db.scope(scope), local_scope):
        raise Conflict("Open this project's assistant to use its private memory.")
    if identity:
        row = db.get("memories", identity, lock=True)
        if row["project_id"] != scope:
            raise NotFound("This memory is unavailable in the selected context.")
        rows = [row]
    else:
        key = memory.normalize(record_name)
        rows = db.all("""select * from memories where project_id is not distinct from %s::uuid
                         and normalized_key=%s order by id limit 5 for update""", (scope, key))
    if len(rows) != 1:
        raise Conflict("Name one exact memory topic. Other categories with the same topic may need manual review.")
    row = rows[0]
    revision = db.one("select value from memory_revisions where memory_id=%s and revision=%s",
                      (row["id"], row["current_revision"]))
    return row | revision


def named_record(db, table, title, scope, *, across=False, identity=None, lock=False):
    if identity:
        row = db.get(table, identity, lock=lock)
        if not across and row["project_id"] != scope:
            raise NotFound("No matching record in the requested project.")
        return row
    suffix = " for update of r" if lock else ""
    rows = db.all(f"""select r.*,coalesce(p.title,'Unassigned') as project_label
        from public.{table} r left join projects p on p.id=r.project_id
        where (%s or r.project_id is not distinct from %s::uuid)
          and lower(r.title)=lower(%s) order by r.id limit 5""" + suffix, (across, scope, title))
    if not rows:
        raise NotFound("No record matches that exact title.")
    if len(rows) > 1:
        options = ", ".join(row["project_label"] for row in rows[:4])
        raise Conflict(f"More than one record has that title ({options}). Specify its project or distinguish the records in the workspace.")
    return {k: v for k, v in rows[0].items() if k != "project_label"}


def read(db, name, args, scope, local_scope, *, across=False):
    if name == "list_projects":
        return {"projects": db.all("""select title,description,status,due from projects
                        where %s='' or strpos(lower(title),lower(%s))>0
                        order by status='archived',updated_at desc,id limit 20""",
                        (args.query or "", args.query or ""))}
    if name == "list_documents":
        return {"documents": db.all("""select d.title,d.status,coalesce(p.title,'Unassigned') as project
            from documents d left join projects p on p.id=d.project_id
            where (%s or d.project_id is not distinct from %s::uuid)
              and (%s='' or strpos(lower(d.title),lower(%s))>0)
            order by d.created_at desc,d.id limit 20""", (across, scope,args.query or "",args.query or ""))}
    if name == "list_memories":
        readable = None if scope and not memory_access(db.scope(scope), local_scope) else scope
        rows = memory.context(db, readable, args.query or "", True, search=True, across=across and bool(args.query))
        return {"memories": [{"topic": r["normalized_key"].replace("_", " "),
                              "category": r["category"], "value": r["value"],
                              "project": r.get("project") or "Global"} for r in rows],
                "memory_scopes": sorted({str(row["project_id"]) for row in rows if row["project_id"]}),
                "notice": "Private project memory is available in its project assistant." if scope and not readable else
                          "Results are limited to the best matching saved memories."}
    table = TABLES[name]
    row = named_record(db, table, args.name, scope, across=across)
    project = db.scope(row["project_id"])
    return {"record": {key: row[key] for key in FIELDS[table]},
            "project": project["title"] if project else "Unassigned"}


def selection(db, name, args, scope, local_scope, *, across=False, identity=None):
    if name in {"update_project", "delete_project"}:
        if not scope:
            raise Conflict("Name the exact project in your request.")
        return "projects", db.get("projects", scope, lock=True)
    if name == "delete_memory":
        return "memories", memory_target(db, identity, scope, local_scope, args.name)
    if name in TABLES:
        table = TABLES[name]
        requested_id = identity or (args.task_id if name == "update_task" else None)
        title = args.task_name if name == "update_task" else args.name
        if not (requested_id or title):
            raise Conflict("Give the exact title of the existing task.")
        row = named_record(db, table, title, scope, across=across, identity=requested_id, lock=True)
        if title and row["title"].casefold() != title.casefold():
            raise Conflict("The record title changed. Ask for a fresh proposal.")
        return table, row
    return None, None


def project_impact(db, identity):
    return db.one("""select exists (select 1 from tasks where project_id=%s)
        or exists (select 1 from notes where project_id=%s)
        or exists (select 1 from documents where project_id=%s)
        or exists (select 1 from conversations where project_id=%s)
        or exists (select 1 from memories where project_id=%s) as has_records""", (identity,) * 5)["has_records"]


def prepare(db, name, args, scope, local_scope, *, prompt=None, across=False, identity=None):
    table, row = selection(db, name, args, scope, local_scope, across=across, identity=identity)
    target = row["project_id"] if row and table != "projects" else scope
    if (name == "update_project" and args.status == "active") or name == "delete_project":
        project = db.scope(target)
    else:
        project = db.scope(target, writable=True)
    if name == "update_project" and project and project["status"] == "archived" and prompt:
        if not (mentions(prompt, "restore") or mentions(prompt, "unarchive")):
            raise Conflict("Restore this archived project before making other changes.")
    if name == "delete_project" and project_impact(db, target):
        raise Conflict("This project has linked records or conversation history. Archive it to preserve them.")
    if project and prompt and not across and not mentions(prompt, project["title"]) and scope != target:
        raise Conflict("Name the target project before proposing the change.")
    if name.startswith("delete_") and prompt:
        title = row.get("title") or row["normalized_key"].replace("_", " ")
        verbs = {"delete", "remove", "forget"} if name == "delete_memory" else {"delete", "remove"}
        if not mentions(prompt, title) or not action_verbs(prompt) & verbs:
            raise Conflict("To propose deletion, name the exact record in an explicit delete request.")
    changes = args.model_dump(mode="json", exclude_unset=True,
                              exclude={"name", "task_id", "task_name", "extend_by_days"})
    if name == "create_project":
        changes = args.model_dump(mode="json") | {"private_memory": False}
    if name == "update_task" and args.extend_by_days is not None:
        if not row["due"] or "due" in changes:
            raise Conflict("This task needs an existing deadline to extend. Give the new date if it has none.")
        changes["due"] = (row["due"] + timedelta(days=args.extend_by_days)).isoformat()
    if name in {"import_document", "update_document"} and changes.get("text") and prompt is not None:
        if changes["text"] not in prompt:
            raise Conflict("Paste the exact document text in your current request.")
        knowledge.extract("assistant.txt", changes["text"].encode())
    if name.startswith("update_") and (not changes or any(
            value is None for key, value in changes.items() if key != "due")):
        raise Conflict("Specify at least one valid field to change.")
    display = {"target": project["title"] if project else ("New project" if name == "create_project" else "Unassigned")}
    if row:
        before = {key: row[key] for key in FIELDS[table]}
        display["before"] = before
        display["record"] = row.get("title") or row["normalized_key"].replace("_", " ")
        if name.startswith("delete_"):
            display["impact"] = DELETION[table]
        else:
            display["after"] = changes
            if name == "update_document" and changes.get("text"):
                display["impact"] = "Replaces extracted passages. Keyword search works immediately. Reindex to restore semantic search."
    else:
        display["after"] = changes
    return {"version": 2, "scope": str(target) if target else None,
            "target_id": str(row["id"]) if row else None,
            "record_revision": fingerprint(row) if row else None,
            "project_revision": str(project["updated_at"]) if project else None,
            "display": display}


def execute(db, name, args, expected, local_scope):
    scope = UUID(expected["scope"]) if expected["scope"] else None
    identity = UUID(expected["target_id"]) if expected["target_id"] else None
    # Compare normalized snapshots and re-check scope, archive, privacy and ownership first.
    current = prepare(db, name, args, scope, local_scope, identity=identity)
    current = json.loads(json.dumps(current, default=str))
    if current != expected:
        raise Conflict("The target changed after the proposal was made. Ask for a new proposal.")
    target = expected["display"]["target"]
    if name.startswith("delete_"):
        table = "projects" if name == "delete_project" else TABLES[name]
        db.delete(table, identity)
        return {"status": "deleted", "target": target,
                "records": [{"title": expected["display"]["record"]}]}
    if name == "create_project":
        row = db.insert("projects", **args.model_dump())
        return {"status": "saved", "target": row["title"], "target_project_id": row["id"],
                "records": [{"id": row["id"], "title": row["title"]}]}
    if name == "update_project":
        rows = [db.update("projects", identity, **args.model_dump(exclude_unset=True))]
    elif name == "create_tasks":
        rows = [manual.write_task(db, scope, item) for item in args.tasks]
    elif name == "update_task":
        rows = [manual.task_patch(db, scope,
                                  args.model_copy(update={"task_id": identity}))]
    elif name == "save_note":
        rows = [manual.write_note(db, scope, args)]
    elif name == "update_note":
        old = db.get("notes", identity)
        fields = {"title": old["title"], "body": old["body"]} | args.model_dump(exclude_unset=True, exclude={"name"})
        rows = [manual.write_note(db, scope, Note.model_validate(fields), identity)]
    elif name == "import_document":
        rows = [knowledge.upload_text(db, scope, args.title, args.text)]
    elif name == "update_document":
        rows = [knowledge.update_text(db, identity, args.title, args.text)]
    else:
        raise Conflict("This operation is unavailable.")
    return {"status": "saved", "target": target, "target_project_id": scope,
            "records": [{"id": row["id"], "title": row["title"]} for row in rows]}
