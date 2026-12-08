from datetime import timedelta

from werkzeug.exceptions import Conflict, NotFound

from .models import Note, Task, TaskUpdate


def write_task(db, scope, data: Task, record_id=None):
    db.scope(scope, writable=True)
    fields = data.model_dump()
    if record_id:
        return db.update("tasks", record_id, project_id=scope, **fields)
    return db.insert("tasks", project_id=scope, **fields)


def write_note(db, scope, data: Note, record_id=None):
    db.scope(scope, writable=True)
    fields = data.model_dump()
    if record_id:
        return db.update("notes", record_id, project_id=scope, **fields)
    return db.insert("notes", project_id=scope, **fields)


def task_patch(db, scope, patch: TaskUpdate):
    task = db.get("tasks", patch.task_id, lock=True)
    if task["project_id"] != scope:
        raise NotFound("That task is outside this conversation's scope.")
    changes = patch.model_dump(exclude_unset=True, exclude={"task_id", "task_name", "extend_by_days"})
    if patch.extend_by_days is not None:
        if not task["due"] or "due" in changes:
            raise Conflict("Extension requires an existing deadline and no separate replacement date.")
        changes["due"] = task["due"] + timedelta(days=patch.extend_by_days)
    if not changes or any(value is None for key, value in changes.items() if key != "due"):
        raise Conflict("Supply at least one valid task change.")
    current = {key: task[key] for key in Task.model_fields}
    return write_task(db, scope, Task.model_validate(current | changes), patch.task_id)


def project_summary(db, scope, project=None):
    project = project or db.scope(scope)
    if not project:
        return {"scope": "Global"}
    counts = db.one("""select count(*) as total, count(*) filter(where status='done') as done
                       from tasks where project_id=%s""", (scope,))
    return {key: project[key] for key in ("id", "title", "description", "status", "due")} | counts


def list_tasks(db, scope, status="any"):
    return db.all("""select id,title,description,status,priority,due from tasks
                 where project_id is not distinct from %s::uuid and (%s='any' or status=%s)
                 order by status='done',due nulls last,created_at limit 20""", (scope,status,status))


def list_owned_tasks(db, status, scope=None):
    return db.all("""select t.id,t.title,t.description,t.status,t.priority,t.due,
                            coalesce(p.title,'Unassigned') as project
                     from tasks t left join projects p on p.id=t.project_id
                     where (%s::uuid is null or t.project_id=%s)
                       and (%s='any' or t.status=%s)
                     order by t.status='done',t.due nulls last,t.created_at,t.id limit 25""",
                  (scope, scope, status, status))
