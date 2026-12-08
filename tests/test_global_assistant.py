import json
from uuid import uuid4

import pytest

from conftest import form, post_json, send, tool_call
from workspace.db import transaction
from workspace.intent import capture_intent, turn_mode
from workspace.memory import save
from workspace.models import Memory, Turn
from workspace.provider import InvalidToolRequest, Reply
from workspace.quota import usage_status


@pytest.mark.parametrize(("prompt", "mode"), [
    ("Hi", "discuss"),
    ("What tasks are due?", "discuss"),
    ("How would I delete a task?", "discuss"),
    ("Could you explain how to create a project?", "discuss"),
    ("Suppose I remove the document", "discuss"),
    ("Create a task to revise loops tomorrow", "act"),
    ("Could you create a task for this?", "act"),
    ("Plan a two-week study schedule", "plan"),
    ("Plan my week and then create a task", "act"),
    ("What tasks are pending? Create task Read chapter three.", "act"),
    ("Plan only. Do not create any tasks.", "plan"),
])
def test_automatic_intent(prompt, mode):
    assert turn_mode(Turn(request_id=uuid4(), message=prompt)) == mode


def propose(client, provider, operation, prompt, *, thread=None, **arguments):
    provider.replies.append(Reply(calls=[tool_call(operation, arguments)]))
    response = send(client, prompt, mode=None, chat=thread)
    assert response.status_code == 200, response.json
    assert len(response.json["approvals"]) == 1, response.json
    return response.json


def approve(client, response, choice="approve"):
    identity = response["approvals"][0]["id"]
    result = post_json(client, f"/api/approvals/{identity}", {"choice": choice})
    assert result.status_code == 200, result.json
    return result.json


def tool_output(provider, index=-1):
    results = [json.loads(m["content"])["result"] for m in provider.requests[index][1] if m["role"] == "tool"]
    return results[-1]


def test_global_project_tasks_and_exact_resolutions(app, signed, ready, provider):
    client, other = signed
    assert b"Switch scope" not in client.get("/assistant").data
    result = propose(client, provider, "create_project", "Create project Atlas", title="Atlas")
    thread = result["conversation_id"]
    assert result["mode"] == "act" and "not been applied" in result["text"]
    assert result["approvals"][0]["display"]["after"]["private_memory"] is False
    pending = send(client, "Do it", chat=thread, mode=None).json
    assert pending["model_calls"] == 0 and "pending card" in pending["text"]
    assert other.get("/api/runs/" + result["id"]).status_code == 404
    receipt = approve(client, result)
    assert receipt["status"] == "approved"
    project = receipt["result"]["target_project_id"]

    result = propose(client, provider, "create_tasks", "Create a task called Review loops in that project",
                     thread=thread, tasks=[{"title":"Review loops","due":"2027-01-10"}])
    assert result["approvals"][0]["display"]["target"] == "Atlas"
    assert approve(client, result)["status"] == "approved"
    result = propose(client, provider, "create_tasks", "Create task Backup unassigned", thread=thread,
                     tasks=[{"title":"Backup"}])
    assert approve(client, result)["result"]["target"] == "Unassigned"
    provider.call("list_tasks")
    send(client, "List my pending tasks", chat=thread, mode=None)
    assert {t["project"] for t in tool_output(provider)["tasks"]} == {"Atlas", "Unassigned"}

    update = propose(client, provider, "update_task", "Rename Review loops and extend it by two days",
                     thread=thread, task_name="Review loops", title="Review iterations", extend_by_days=2)
    change = update["approvals"][0]["display"]
    assert change["before"]["due"] == "2027-01-10" and change["after"]["due"] == "2027-01-12"
    assert "create_tasks" not in {item["name"] for item in provider.requests[-2][2]}
    assert approve(client, update)["status"] == "approved"
    again = post_json(client, "/api/approvals/" + update["approvals"][0]["id"], {"choice":"approve"})
    assert again.status_code == 409

    completed = propose(client, provider, "update_task", "Complete Review iterations", thread=thread,
                        task_name="Review iterations", status="done")
    assert approve(client, completed)["status"] == "approved"
    deletion = propose(client, provider, "delete_task", "Delete Review iterations", thread=thread, name="Review iterations")
    assert approve(client, deletion)["result"]["status"] == "deleted"

    archive = propose(client, provider, "update_project", "Archive project Atlas", thread=thread, status="archived")
    assert approve(client, archive)["status"] == "approved"
    deletion = propose(client, provider, "delete_project", "Delete project Atlas", thread=thread)
    assert approve(client, deletion)["result"]["status"] == "deleted"
    with app.app_context(), transaction(ready) as db:
        assert not db.one("select id from projects where id=%s", (project,))
        assert db.one("select title,project_id from tasks") == {"title": "Backup", "project_id": None}


def test_explicit_named_project_privacy_and_memory_batch(app, signed, ready, provider):
    client = signed[0]
    with app.app_context(), transaction(ready) as db:
        secret = db.insert("projects", title="Quartz", private_memory=True)
        shared = db.insert("projects", title="Maple")
        save(db, secret["id"], Memory(category="project_decision",key="storage",value="Synthetic private protocol"))
        save(db, shared["id"], Memory(category="project_instruction",key="style",value="Maple-only style"))
    assert secret["private_memory"] and not shared["private_memory"]
    provider.call("search_records", query="protocol")
    result = send(client, "Recall Quartz project decisions", mode=None)
    assert "Synthetic private protocol" not in provider.requests[-2][0]
    assert tool_output(provider)["decisions"] == []
    assert "Synthetic private protocol" not in result.get_data(as_text=True)
    send(client, "Recall the decisions", mode=None, project=secret["id"])
    assert "Synthetic private protocol" in provider.requests[-1][0]
    send(client, "What do I prefer overall?", mode=None)
    assert "Maple-only style" not in provider.requests[-1][0]
    send(client, "What are the notes in project Maple?", mode=None)
    assert "Maple-only style" in provider.requests[-1][0]

    prompt = "Remember that my preferred code editor is VS Code. For all projects, always use beginner-friendly Python code."
    # Invalid entries do not prevent independent valid entries in the same native call.
    provider.call("save_memories", items=[
        {"category":"personal_preference","key":"code editor","value":"VS Code",
         "evidence":"Remember that my preferred code editor is VS Code","intent":"explicit"},
        {"category":"general_instruction","key":"missing fields"},
        {"category":"project_instruction","key":"python examples","value":"beginner-friendly Python code",
         "evidence":"For all projects, always use beginner-friendly Python code","intent":"explicit"},
    ])
    result = send(client, prompt, mode=None)
    outcomes = [e["detail"]["result"]["status"] for e in result.json["events"]
                if e["detail"].get("name") == "save_memory"]
    assert outcomes == ["saved", "skipped", "saved"]
    assert not capture_intent("wt do i prefer overall")
    send(client, "wt do i prefer overall", mode=None)
    assert "VS Code" in provider.requests[-1][0]
    assert "save_memory" not in {item["name"] for item in provider.requests[-1][2]}

    provider.call("revise_memory", category="personal_preference", key="editor preference", value="PyCharm",
                  evidence="I now prefer PyCharm instead of VS Code", intent="correction")
    reply = send(client, "What was my favorite editor? I now prefer PyCharm instead of VS Code.", mode=None)
    assert "Saved in Global" in reply.json["text"]
    with app.app_context(), transaction(ready) as db:
        editor = db.one("select current_revision,normalized_key from memories where category='personal_preference'")
        assert editor == {"current_revision": 2, "normalized_key": "code_editor"}


def test_document_note_and_memory_changes(app, signed, ready, provider):
    client = signed[0]
    note = propose(client,provider,"save_note","Save the note Study notes",title="Study notes",body="Loops are useful.")
    assert approve(client,note)["status"] == "approved"
    note = propose(client,provider,"update_note","Edit Study notes",name="Study notes",body="Lists are useful.")
    assert note["approvals"][0]["display"]["before"]["body"] == "Loops are useful."
    assert approve(client,note)["status"] == "approved"
    note = propose(client,provider,"delete_note","Delete Study notes",name="Study notes")
    assert approve(client,note)["status"] == "approved"

    document = propose(client,provider,"import_document","Import a document named Study guide. Loop notes.",
                       title="Study guide",text="Loop notes.")
    assert approve(client,document)["status"] == "approved"
    provider.call("search_knowledge",query="loop")
    send(client,"Search for loop knowledge",mode=None)
    assert "Study guide" in tool_output(provider)["passages"][0]["title"]
    assert tool_output(provider)["passages"][0]["href"].startswith("/knowledge#document-")
    document = propose(client,provider,"update_document","Update Study guide with this text: Lists and sets.",
                       name="Study guide",text="Lists and sets.")
    assert approve(client,document)["status"] == "approved"
    with app.app_context(), transaction(ready) as db:
        updated = db.one("select body,embedding_model from chunks")
        assert updated == {"body":"Lists and sets.","embedding_model":"gemini-embedding-001:768:v1"}
    document = propose(client,provider,"delete_document","Delete Study guide",name="Study guide")
    assert approve(client,document)["result"]["status"] == "deleted"
    with app.app_context(), transaction(ready) as db:
        save(db,None,Memory(category="personal_preference",key="favorite editor",value="VS Code"))
    removal = propose(client,provider,"delete_memory","Delete favorite editor memory",name="favorite editor")
    assert approve(client,removal)["status"] == "approved"


def test_bounded_recovery_titles_and_usage(app, signed, ready, provider):
    client = signed[0]
    provider.replies.append(InvalidToolRequest("Groq returned an invalid tool request."))
    provider.answer("Ready after recovery.")
    reply = send(client,"Explain loops",mode=None).json
    assert reply["status"] == "completed" and reply["model_calls"] == 2
    assert len(provider.requests) == 2 and not provider.requests[-1][2]
    assert provider.requests[0][3] == provider.requests[1][3]
    provider.answer("Loop examples")
    path = "/api/conversations/" + reply["conversation_id"] + "/title"
    assert post_json(client,path,{}).json["title"] == "Loop examples"
    assert post_json(client,path,{}).json["title"] == "Loop examples"
    assert len(provider.requests) == 3 and not provider.requests[-1][2]
    with app.app_context(), transaction(ready) as db:
        usage = usage_status(db,"Asia/Kolkata")
        assert usage["used"] == 3 and "05:30 IST" in usage["reset"]
        assert {r["purpose"]:r["used"] for r in usage["models"]} == {"assistant":2,"title":1}
    assert form(client,"/conversations/" + reply["conversation_id"], {"title":"My title"}).status_code == 302
    assert post_json(client,path,{}).json["title"] == "My title"
    assert len(provider.requests) == 3

    calls = [tool_call("save_memory", {"value":"Not authorized"}) for _ in range(2)]
    provider.replies.append(Reply(calls=calls))
    answer = send(client,"wt do i prefer overall",mode=None).json
    assert answer["model_calls"] == 2 and not answer["approvals"]
    assert not provider.requests[-1][2]


def test_global_privacy_revalidated_when_approving(app, signed, ready, provider):
    client = signed[0]
    with app.app_context(), transaction(ready) as db:
        project = db.insert("projects",title="Private switch")
        save(db,project["id"],Memory(category="project_decision",key="stack",value="SQLite"))
    provider.call("revise_memory", category="project_decision", key="stack", value="PostgreSQL",
                  evidence="Private switch: we decided to use PostgreSQL instead of SQLite", intent="correction")
    result = send(client,"Private switch: we decided to use PostgreSQL instead of SQLite.",mode=None).json
    assert result["approvals"]
    with app.app_context(), transaction(ready) as db:
        db.update("projects",project["id"],private_memory=True)
    assert client.get("/api/runs/" + result["id"]).json["approvals"] == []
    assert approve(client,result)["status"] == "stale"


def test_ambiguous_targets_and_temporary_never_mutate(app, signed, ready, provider):
    client = signed[0]
    with app.app_context(), transaction(ready) as db:
        db.insert("projects", title="Duplicate")
        db.insert("projects", title="Duplicate")
    failure = send(client, "Create task Plan review in Duplicate", mode="act").json
    assert "More than one project" in failure["text"] and failure["model_calls"] == 0
    failure = send(client, "Create task Plan review in Atlantis", mode="act").json
    assert "Which of your existing projects" in failure["text"] and failure["model_calls"] == 0
    provider.call("create_tasks", tasks=[{"title": "Blocked"}])
    temporary = send(client,"Create task Blocked",mode="act",temporary=True).json
    assert "id" not in temporary and "title_pending" not in temporary
    with app.app_context(), transaction(ready) as db:
        assert not db.all("select id from tasks")
        assert db.one("select count(*) as total from workspace_private.runs")["total"] == 2


def test_visibility_revoked_from_prior_read_and_history(app, signed, ready, provider):
    client = signed[0]
    with app.app_context(), transaction(ready) as db:
        project = db.insert("projects",title="Embassy")
        save(db,project["id"],Memory(category="project_decision",key="protocol",value="Blue synthetic protocol"))
    provider.call("list_memories",query="protocol")
    provider.answer("The decision is Blue synthetic protocol.")
    reply = send(client,"What is the protocol decision?",mode=None).json
    assert "Blue synthetic protocol" in reply["text"]
    assert form(client,"/projects/" + str(project["id"]),{
        "title":"Embassy","privacy_present":"yes","private_memory":"yes",
    }).status_code == 302
    path = "/assistant?chat=" + reply["conversation_id"]
    assert b"Blue synthetic protocol" not in client.get(path).data
    assert "now private" in client.get("/api/runs/" + reply["id"]).json["text"]
    send(client,"Can you explain that?",chat=reply["conversation_id"],mode=None)
    assert all("Blue synthetic protocol" not in item["content"] for item in provider.requests[-1][1])
