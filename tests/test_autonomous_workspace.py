"""Handoff 004 regressions with isolated owners and scripted providers."""
from uuid import uuid4

import pytest

from conftest import form, post_json, send, tool_call
from workspace import execution, memory
from workspace.db import transaction
from workspace.models import Memory
from workspace.provider import ProviderError, Reply

CHECK = ("Check whether Build a Calculator already exists in Mindlo Test Lab. "
         "Create it only if it does not exist. Tell me what you found.")
CORRECT = "Correct my global test study time preference from 7 PM to 8 PM. Keep the other preferences unchanged."
LAB_TEXT = ("The Aurora prototype uses a lightweight Flask backend. Its internal milestone identifier is Cedar-47. "
            "The validation phase requires seven successful integration tests. "
            "The final review takes place on December 25, 2026.")
NOTE_TEXT = "Set up the environment, implement the features, test the application, and review the results."
BOTH = ('Under Mindlo Test Lab, save a note titled "Lab Development Checklist": "' + NOTE_TEXT + '" '
        'Also import a text document titled "Lab Reference Guide" using the following exact content: ' + LAB_TEXT)
SEARCH = ("Search the knowledge documents in Mindlo Test Lab. What is the identifier assigned to the prototype’s "
          "internal checkpoint, and how many integration checks must succeed before validation is complete? "
          "Cite the source document.")
MEMORIES = """Remember globally:
- Test editor: VS Code
- Test terminal: Git Bash
- Test learning method: practical exercises
- Test study time: 7 PM
- Test explanation style: beginner-friendly
For Mindlo Test Lab, remember:
- Project instruction: Use Python examples
- App: The app uses SQLite
- Confirmed: Flask backend
- Workflow: plan, implement, test, review
- Milestone: December 25 2026
Remember globally:
- Appearance: dark mode
- Learning examples: real-world examples"""


def opt_in(client, policy):
    return form(client, "/settings", {"action_policy":policy, "permission_confirmation":policy,
        "ai_allowed":"yes", "share_context":"yes", "use_memory":"yes", "auto_memory":"yes"})


def approve(client, card):
    return post_json(client, "/api/approvals/" + card["id"], {"choice":"approve"})


def lab(app, owner):
    with app.app_context(), transaction(owner) as db:
        return db.insert("projects", title="Mindlo Test Lab")["id"]


def test_conditional_task_is_verified_and_rechecked_on_approval(app,signed,ready,provider):
    alice = signed[0]
    project = lab(app,ready)
    absent = send(alice,CHECK).json
    assert len(absent["approvals"]) == 1 and absent["model_calls"] == 0
    with app.app_context(), transaction(ready) as db:
        db.insert("tasks", project_id=project, title="Build a Calculator")
    result = approve(alice,absent["approvals"][0])
    assert result.json["result"]["status"] == "unchanged"
    assert opt_in(alice,"allow_all").status_code == 302
    request_id = str(uuid4())
    again = send(alice,CHECK,request_id=request_id).json
    replay = send(alice,CHECK,request_id=request_id).json
    assert again["id"] == replay["id"] and "already exists" in again["summary"]["text"]
    assert not again["approvals"] and not provider.requests
    with app.app_context(), transaction(ready) as db:
        assert db.one("select count(*) as n from tasks")["n"] == 1
        db.execute("delete from tasks")
    actual = send(alice,CHECK).json
    assert actual["summary"]["text"] == "Task created: Build a Calculator."
    # A new request still encounters the same exact task rather than creating another.
    assert "already exists" in send(alice,CHECK).json["summary"]["text"]


def test_permissions_consent_legacy_and_live_revocation(app,signed,ready,provider):
    alice,bob = signed
    assert form(alice,"/settings",{"action_policy":"allow_all"}).status_code == 400
    assert opt_in(alice,"low_risk").status_code == 302
    provider.call("create_tasks",tasks=[{"title":"Exact task"}])
    low = send(alice,"Create task Exact task").json
    assert low["summary"]["text"] == "Task created: Exact task."
    assert not low["approvals"]
    assert opt_in(alice,"allow_all").status_code == 302

    def downgraded(system,history,tools,model,timeout):
        with app.app_context(),transaction(ready) as db:
            db.execute("update workspace_private.settings set action_policy='approval',persistent_agent_consent=false")
        provider.generate = original
        return Reply(calls=[tool_call("delete_task",{"name":"Exact task"})])
    original = provider.generate
    provider.generate = downgraded
    result = send(alice,"Delete task Exact task.").json
    assert len(result["approvals"]) == 1 and "needs your review" in result["summary"]["text"]
    assert bob.get("/api/runs/"+result["id"]).status_code == 404
    with app.app_context(),transaction(ready) as db:
        assert db.one("select count(*) as n from tasks")["n"] == 1
        assert db.settings()["action_policy"] == "approval"
        assert not db.one("select has_schema_privilege(current_user,'auth','USAGE') as ok")["ok"]


def test_autonomous_exact_deletion_rejects_broad_and_wrong_target(app,signed,ready,provider):
    alice=signed[0]
    project=lab(app,ready)
    assert opt_in(alice,"allow_all").status_code == 302
    with app.app_context(),transaction(ready) as db:
        db.insert("tasks",project_id=project,title="First item")
        db.insert("tasks",project_id=project,title="Second item")
    for prompt in ["Delete all tasks in Mindlo Test Lab.", "Delete task First item and Second item."]:
        provider.replies.append(Reply(calls=[tool_call("delete_task",{"name":"First item"})]))
        reply=send(alice,prompt).json
        assert not reply["summary"]["receipts"]
    provider.replies.append(Reply(calls=[tool_call("delete_task",{"name":"First item"})]))
    deleted=send(alice,'Delete task "First item".',project=project).json
    assert deleted["summary"]["text"] == "Task deleted: First item."
    provider.call("delete_project")
    send(alice,"Delete project Mindlo Test Lab.")
    with app.app_context(),transaction(ready) as db:
        assert db.get("projects",project)
        assert [row["title"] for row in db.all("select title from tasks")] == ["Second item"]


def test_labeled_batch_exact_correction_and_retrieval(app,signed,ready,provider):
    alice = signed[0]
    project = lab(app,ready)
    assert opt_in(alice,"allow_all").status_code == 302
    first = send(alice,MEMORIES).json
    assert not first["approvals"] and len(first["summary"]["receipts"]) == 12, first
    assert first["model_calls"] == 0
    assert len(first["summary"]["ledger"]) == 12
    repeat = send(alice,MEMORIES).json
    assert not repeat["summary"]["receipts"]
    amended = send(alice,CORRECT).json
    assert amended["summary"]["text"] == "Memory saved: test study time."
    with app.app_context(), transaction(ready) as db:
        rows=db.all("""select m.project_id,m.category,m.normalized_key,r.value,r.revision,r.source_message_id
            from memories m join memory_revisions r on m.id=r.memory_id order by m.normalized_key,r.revision""")
        assert len(rows)==13 and all(row["source_message_id"] for row in rows)
        assert {row["category"] for row in rows if row["project_id"] == project} == {
            "project_memory","project_decision","project_instruction","project_workflow"}
        assert [(row["revision"],row["value"]) for row in rows if row["normalized_key"]=="test_study_time"] == [(1,"7 PM"),(2,"8 PM")]
    provider.call("list_memories",query="study time")
    provider.answer("Your study time is 8 PM.")
    recalled=send(alice,"What is my remembered study time?").json
    assert "8 PM" in recalled["answer"]
    assert not recalled["summary"]["receipts"]


@pytest.mark.parametrize("policy",["approval","low_risk","allow_all"])
def test_correction_requires_exact_existing_topic_and_respects_policy(app,signed,ready,policy):
    alice=signed[0]
    assert opt_in(alice,policy).status_code == 302
    missing=send(alice,CORRECT).json
    assert "exact existing" in missing["summary"]["text"]
    with app.app_context(), transaction(ready) as db:
        memory.save(db,None,Memory(category="personal_preference",key="test_study_time",value="7 PM"))
        memory.save(db,None,Memory(category="personal_preference",key="other",value="7 PM"))
    result=send(alice,CORRECT).json
    if policy!="allow_all":
        assert len(result["approvals"])==1
        assert approve(alice,result["approvals"][0]).json["status"]=="approved"
    else:
        assert not result["approvals"]
    with app.app_context(), transaction(ready) as db:
        assert memory.active(db,None,"personal_preference","test_study_time")["value"]=="8 PM"
        assert memory.active(db,None,"personal_preference","other")["value"]=="7 PM"


def test_proposal_receipts_refresh_and_auto_indexed_semantic_retrieval(app,signed,ready,provider):
    alice=signed[0]
    project=lab(app,ready)
    provider.replies.append(Reply(calls=[
        tool_call("save_note",{"title":"Lab Development Checklist","body":NOTE_TEXT}),
        tool_call("import_document",{"title":"Lab Reference Guide","text":LAB_TEXT}),
    ]))
    result=send(alice,BOTH).json
    assert len(result["approvals"])==2
    assert result["summary"]["text"]=="2 changes need your review."
    for card in result["approvals"]:
        assert approve(alice,card).json["status"] == "approved"
    fresh=alice.get("/api/runs/"+result["id"]).json
    assert "needs your review" not in fresh["summary"]["text"]
    assert "Lab Reference Guide" in fresh["summary"]["text"] and "not been applied" not in fresh["answer"]
    with app.app_context(), transaction(ready) as db:
        assert db.one("select body from notes where project_id=%s",(project,))["body"]==NOTE_TEXT
        doc=db.one("select d.id,c.body,c.embedding_model from documents d join chunks c on c.document_id=d.id where d.project_id=%s",(project,))
        assert doc["body"]==LAB_TEXT and doc["embedding_model"]=="gemini-embedding-001:768:v1"
    for scope in (None,project):
        provider.call("search_knowledge",query="internal checkpoint and integration checks")
        provider.answer("Cedar-47. Seven checks must succeed.")
        response=send(alice,SEARCH,project=scope).json
        assert "Cedar-47" in response["answer"]
        events=[e["detail"]["result"] for e in response["events"] if e["kind"]=="tool"]
        hit=next(e for e in events if e.get("mode") == "semantic")
        assert hit["sources"][0]["href"].endswith("#document-"+str(doc["id"]))
    provider.fail_embedding=True
    provider.call("search_knowledge",query="Aurora")
    provider.answer("The Aurora checkpoint is Cedar-47.")
    fallback=send(alice,SEARCH,project=project).json
    assert any(e["detail"].get("result",{}).get("mode")=="keyword" for e in fallback["events"])


def test_unverified_claim_repairs_or_reports_no_completion(app,signed,ready,provider):
    alice=signed[0]
    provider.answer("I will create the task.")
    provider.answer("The task was saved.")
    result=send(alice,"Create a task: Learn Flask").json
    assert result["status"]=="limited" and result["model_calls"]==2
    assert "saved" not in result["answer"].lower() and not result["summary"]["receipts"]
    assert result["summary"]["ledger"][0]["status"]=="not attempted"


def test_no_provider_call_for_conditional_and_labeled_batches():
    assert execution.CONDITIONAL.fullmatch(CHECK)
    assert len(execution.labeled_captures(MEMORIES,"Mindlo Test Lab")) == 12
    assert not execution.labeled_captures("For example, remember globally:\nEditor: Vim")


def test_dependent_project_create_before_parallel_tasks(app,signed,ready,provider):
    alice=signed[0]
    assert opt_in(alice,"allow_all").status_code==302
    provider.replies.append(Reply(calls=[
        tool_call("create_tasks",{"tasks":[{"title":"Read a Python chapter"},{"title":"Write a small script"}]}),
        tool_call("create_project",{"title":"Study Lab"}),
    ]))
    result=send(alice,"Create a project Study Lab and create two tasks for learning Python in that project.").json
    assert not result["approvals"] and len(result["summary"]["receipts"])==3, result
    with app.app_context(), transaction(ready) as db:
        project=db.one("select id from projects where title='Study Lab'")
        assert db.one("select count(*) as n from tasks where project_id=%s",(project["id"],))["n"]==2


def test_allow_all_note_and_document_and_safe_index_failure(app,signed,ready,provider):
    alice=signed[0]
    project=lab(app,ready)
    assert opt_in(alice,"allow_all").status_code==302
    provider.fail_embedding=True
    provider.replies.append(Reply(calls=[
        tool_call("save_note",{"title":"Lab Development Checklist","body":NOTE_TEXT}),
        tool_call("import_document",{"title":"Lab Reference Guide","text":LAB_TEXT}),
    ]))
    result=send(alice,BOTH).json
    assert not result["approvals"] and len(result["summary"]["receipts"])==2, result
    assert "indexing needs attention" in result["summary"]["text"]
    with app.app_context(), transaction(ready) as db:
        assert db.one("select count(*) as n from documents where project_id=%s",(project,))["n"]==1
        assert db.one("select embedding from chunks")["embedding"] is None


def test_explicit_continuation_keeps_original_user_evidence(app,signed,ready):
    alice=signed[0]
    assert opt_in(alice,"allow_all").status_code==302
    lines=["Remember globally:",*(f"- Topic {i}: preference value {i}" for i in range(21))]
    result=send(alice,"\n".join(lines)).json
    original_id=result["id"]
    assert result["status"]=="limited" and len(result["summary"]["receipts"])==20
    rest=send(alice,"Continue",chat=result["conversation_id"]).json
    assert len(rest["summary"]["receipts"])==1 and rest["status"]=="completed"
    with app.app_context(), transaction(ready) as db:
        assert db.one("select count(*) as n,count(distinct source_message_id) as sources from memory_revisions") == {
            "n":21,"sources":1}
        assert db.one("select user_message_id from workspace_private.runs where id=%s",(original_id,))["user_message_id"] == (
            db.one("select source_message_id from memory_revisions limit 1")["source_message_id"])


def test_show_tasks_returns_database_grounded_rows(app,signed,ready,provider):
    with app.app_context(),transaction(ready) as db:
        row=db.insert("tasks",title="Verified title",priority="high")
    result=send(signed[0],"Show my tasks").json
    assert not provider.requests
    assert "High priority" in result["answer"]
    assert "/tasks#task-"+str(row["id"]) in result["answer_html"]


def test_do_it_resumes_exact_unfinished_task_and_respects_revocation(app,signed,ready,provider):
    alice=signed[0]
    assert opt_in(alice,"allow_all").status_code==302
    provider.answer("I will create the task.")
    first=send(alice,"Create a task: Review Flask").json
    assert first["status"]=="limited" and not first["summary"]["receipts"]
    assert opt_in(alice,"approval").status_code==302
    next_run=send(alice,"Do it",chat=first["conversation_id"]).json
    assert len(next_run["approvals"])==1 and next_run["model_calls"]==0
    assert next_run["approvals"][0]["display"]["after"]["tasks"][0]["title"]=="Review Flask"
    later=send(alice,"Do it",chat=first["conversation_id"]).json
    assert not later["approvals"] and "pending card" in later["answer"]
    with app.app_context(),transaction(ready) as db:
        assert db.one("select count(*) as n from tasks")["n"]==0


def test_native_ollama_auto_index_and_semantic_source(app,signed,ready):
    import json
    import httpx
    from test_ollama import frame, install, native, ndjson
    from workspace.ollama import EMBED_MODEL

    alice=signed[0]
    project=lab(app,ready)
    assert opt_in(alice,"allow_all").status_code==302
    calls=[]
    def handler(request):
        payload=json.loads(request.content)
        if request.url.path=="/api/embed":
            text=payload["input"][0]
            calls.append(text)
            axis=4
            return httpx.Response(200,json={"model":EMBED_MODEL,"embeddings":[[float(i==axis) for i in range(768)]]})
        user=next(row["content"] for row in reversed(payload["messages"]) if row["role"]=="user")
        if payload["messages"][-1]["role"]=="tool":
            reply=frame("Cedar-47, with seven successful checks.",done=True)
        elif user.startswith("Search"):
            reply=frame(calls=[native("search_knowledge",{"query":"checkpoint and checks"})],done=True)
        else:
            reply=frame(calls=[native("import_document",{"title":"Lab Reference Guide","text":LAB_TEXT})],done=True)
        return httpx.Response(200,content=ndjson(reply))
    install(app,handler)
    imported=send(alice,'Import document "Lab Reference Guide" with this exact text: '+LAB_TEXT,project=project).json
    assert len(imported["summary"]["receipts"])==1, imported
    assert calls==["search_document: "+LAB_TEXT]
    result=send(alice,SEARCH).json
    assert "Cedar-47" in result["answer"] and "seven" in result["answer"]
    assert calls[-1]=="search_query: checkpoint and checks"
    source=next(e["detail"]["result"]["sources"][0] for e in result["events"] if e["kind"]=="tool"
                and e["detail"]["result"].get("mode")=="semantic")
    assert source["href"].startswith("/knowledge?project="+str(project)+"#document-")
    with app.app_context(),transaction(ready) as db:
        row=db.one("select embedding,nomic_embedding_model from chunks")
        assert row=={"embedding":None,"nomic_embedding_model":"nomic-embed-text:v1.5:768:prefix-v1"}



def test_concurrent_conditional_requests_leave_one_task(app, signed, ready):
    from concurrent.futures import ThreadPoolExecutor
    from workspace.agent import run_turn
    from workspace.models import Turn
    from werkzeug.exceptions import Conflict

    lab(app, ready)
    assert opt_in(signed[0],"allow_all").status_code==302
    request = Turn(request_id=uuid4(), message=CHECK)
    def check():
        with app.app_context():
            try:
                return run_turn(ready, request)
            except Conflict:
                return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: check(), range(2)))
    final = check()
    assert any(r and r["id"] == final["id"] for r in replies)
    with app.app_context(), transaction(ready) as db:
        assert db.one("select count(*) as n from tasks")["n"]==1
        assert db.one("select count(*) as n from workspace_private.runs")["n"]==1


@pytest.mark.parametrize("size", [4096, 8192])
def test_local_context_compaction_keeps_all_current_clauses(size):
    from workspace.ollama import compact_history

    current = {"role":"user","content":"Show my notes, save this fact, and look up the due task."}
    old = [{"role":"user","content":"old" * size}, {"role":"assistant","content":"old response"}]
    assert compact_history("Retain execution and safety instructions.",old + [current],[],size,560) == [current]
    with pytest.raises(ProviderError, match="context limit"):
        compact_history("Retain execution and safety instructions.",
                        [{"role":"user","content":current["content"] * size}],[],size,560)
