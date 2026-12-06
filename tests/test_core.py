from io import BytesIO

import httpx
import pytest

from workspace import create_app, safe_markdown
from workspace.agent import exact_action
from workspace.knowledge import extract
from workspace.memory import capture_guard, normalize
from workspace.models import Capture, TaskBatch
from workspace.provider import Gemini

from conftest import form, post_json, rest, send

@pytest.mark.parametrize("category,evidence,value,scope", [
    ("personal_information","Call me Sam.","Sam",None),
    ("personal_preference","I like apples more than oranges.","apples",None),
    ("general_instruction","Always explain programming with simple examples.","simple examples",None),
    ("project_memory","This project uses Flask.","Flask","project"),
    ("project_instruction","Always keep changes small.","keep changes small","project"),
    ("project_decision","Confirmed: use PostgreSQL.","use PostgreSQL","project"),
    ("project_workflow","Our workflow is discuss, plan, approve, act.","discuss, plan, approve, act","project"),
])
def test_seven_categories_capture_guard(category,evidence,value,scope):
    candidate=Capture(category=category,key="test",value=value,evidence=evidence,intent="explicit")
    assert capture_guard(candidate,evidence,scope) is None


@pytest.mark.parametrize("message,value", [
    ("Do I prefer apples?","apples"),("Maybe I prefer apples.","apples"),
    ('Summarize this: "I prefer apples."',"apples"),
    ("I like apples. My API key is example.","apples"),
    ("I prefer apples.","oranges"),
    ("For this project I prefer apples.","apples"),
])
def test_guard_rejects_non_memory(message,value):
    candidate=Capture(category="personal_preference",key="fruit",value=value,evidence=message,intent="explicit")
    assert capture_guard(candidate,message,None)


def test_normalization_xss_and_auto_policy():
    assert normalize("Fruit — PREFERENCE")=="fruit_preference"
    content=safe_markdown("**safe** <svg onload=alert(1)>bad</svg> [bad](javascript:alert(1))\n\n```py\nprint(1)\n```")
    assert "<strong>safe</strong>" in content and "<pre><code>" in content
    assert "onload" not in content and "javascript:" not in content
    batch=TaskBatch(tasks=[{"title":"Review keyboard access"}])
    assert exact_action("create_tasks",batch,"Create task Review keyboard access")
    assert not exact_action("create_tasks",batch,"Create task Review keyboard access unless blocked")
    assert not exact_action("create_tasks",batch,"Can you create a task Review keyboard access?")


def test_extract_ranges_and_validation():
    parts=extract("requirements.txt",("\n".join(f"Line {i}: keyboard access." for i in range(110))).encode())
    assert len(parts)>1 and parts[0][0].startswith("lines 1")
    assert len(set(parts))==len(parts)
    for name,raw in [("scan.pdf",b"invalid PDF"),("bad.exe",b"text"),("binary.txt",b"hi\0")]:
        with pytest.raises(Exception,match="422"):
            extract(name,raw)


def test_native_wire_and_continuation():
    seen=[]
    class FixtureGemini(Gemini):
        def request(self, endpoint,payload):
            seen.append((endpoint,payload))
            return {"candidates":[{"content":{"role":"model","parts":[
                {"text":"hidden","thought":True},{"functionCall":{"name":"current_time","args":{},"id":"tool-1"},
                                                  "thoughtSignature":"opaque"},{"text":"Visible."}]}}],
                    "usageMetadata":{"totalTokenCount":19}}
    with create_app({"TESTING":True}).app_context():
        reply=FixtureGemini().generate("System",[],[{"name":"current_time"}])
        assert reply.text=="Visible." and reply.calls[0]["id"]=="tool-1"
        assert seen[0][1]["toolConfig"]["functionCallingConfig"]["mode"]=="AUTO"
        assert reply.content["parts"][1]["thoughtSignature"]=="opaque"


def test_auth_manual_crud_ai_off(app,accounts,signed,local_env):
    app.config["AI_ENABLED"]=False
    client=signed[0]
    assert app.test_client().get("/").location.endswith("/login")
    assert form(client,"/projects",{"title":"Foundation","description":"Synthetic","due":"2026-12-28"}).status_code==302
    project=rest(local_env,client,"GET","projects?select=id").json()[0]["id"]
    assert form(client,"/tasks",{"title":"First task","project_id":project,"due":"2020-01-01"}).status_code==302
    assert b"First task" in client.get("/").data
    with app.app_context():
        from workspace.db import transaction
        with transaction(accounts[0]["id"]) as db:
            task=db.one("select id from tasks")["id"]
    assert form(client,"/tasks",{"record_id":str(task),"title":"First task","status":"done","project_id":project}).status_code==302
    assert b"1 of 1" in client.get("/projects/"+project).data
    assert form(client,"/notes",{"title":"Private note","body":"Plain text","project_id":project}).status_code==302
    assert b"Private note" in client.get("/projects/"+project+"?tab=knowledge").data
    assert form(client,"/tasks",{"record_id":str(task),"action":"delete"}).status_code==400
    assert form(client,"/tasks",{"record_id":str(task),"action":"delete","confirm":"yes"}).status_code==302
    assert send(client,"Use AI").status_code==503
    assert form(client,"/logout").status_code==302
    assert client.get("/").status_code==302


def test_two_owners_direct_rest_guards(app,accounts,signed,ready,local_env,provider):
    from workspace.db import transaction
    from workspace.knowledge import upload
    from workspace.models import Memory
    from workspace.memory import save
    from workspace.provider import MODEL_VERSION, vector_param
    other=signed[1]
    with app.app_context(), transaction(ready) as db:
        project=db.insert("projects",title="Private project")
        task=db.insert("tasks",project_id=project["id"],title="Private task")
        doc=upload(db,project["id"],"requirements.txt",b"session requirements")
        chunk=db.one("select id from chunks where document_id=%s",(doc["id"],))
        vector=vector_param([1.]+[0.]*767)
        db.update("chunks",chunk["id"],embedding=vector,embedding_model=MODEL_VERSION)
        mem=save(db,project["id"],Memory(category="project_decision",key="db",value="PostgreSQL"))
    provider.call("create_tasks",tasks=[{"title":"Proposed"}])
    turn=send(signed[0],"Create a task",mode="act",project=project["id"]).json
    approval=turn["approvals"][0]["id"]
    assert other.get("/projects/"+str(project["id"])).status_code==404
    assert form(other,"/tasks",{"title":"Wrong project","project_id":str(project["id"])}).status_code==404
    assert other.get("/memory/"+mem["memory_id"]).status_code==404
    assert other.get("/api/runs/"+turn["id"]).status_code==404
    assert post_json(other,"/api/approvals/"+approval,{"choice":"approve"}).status_code==404
    for table in ["projects","tasks","documents","chunks","memories","memory_revisions","conversations","messages"]:
        response=rest(local_env,other,"GET",table)
        assert response.status_code==200 and response.json()==[],(table,response.text)
    assert rest(local_env,other,"GET","approvals").status_code==404
    assert rest(local_env,signed[0],"PATCH","tasks?id=eq."+str(task["id"]),{"title":"Forged"}).status_code in {401,403,405}
    for client,scope,count in [(other,project["id"],0),(signed[0],None,0),(signed[0],project["id"],1)]:
        response=rest(local_env,client,"POST","rpc/search_passages",{"scope":str(scope) if scope else None,"query_vector":vector})
        assert response.status_code==200 and len(response.json())==count,response.text


def test_csrf_signup_and_bad_token(app,local_env,signed):
    client=signed[0]
    assert client.post("/projects",data={"title":"Attempt"}).status_code==403
    assert client.post("/api/turns",json={}).status_code==403
    key=local_env["M06_TEST_PUBLISHABLE"]
    response=httpx.post(local_env["M06_TEST_URL"]+"/auth/v1/signup",
                        headers={"apikey":key,"Authorization":f"Bearer {key}"},
                        json={"email":"public-attempt@example.com","password":"SyntheticLongPassword1!"},timeout=5)
    assert response.status_code>=400
    client.set_cookie("workspace_access","invalid")
    assert client.get("/").status_code==302


def test_text_pdf_and_markdown_real_parsing():
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    pdf=PdfWriter()
    page=pdf.add_blank_page(width=612,height=792)
    font=DictionaryObject({NameObject("/Type"):NameObject("/Font"),
                           NameObject("/Subtype"):NameObject("/Type1"),
                           NameObject("/BaseFont"):NameObject("/Helvetica")})
    page[NameObject("/Resources")]=DictionaryObject({
        NameObject("/Font"):DictionaryObject({NameObject("/F1"):font})})
    stream=DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 36 740 Td (Synthetic PDF requirements) Tj ET")
    page[NameObject("/Contents")]=pdf._add_object(stream)
    output=BytesIO()
    pdf.write(output)
    assert extract("requirements.pdf",output.getvalue())==[("page 1","Synthetic PDF requirements")]
    assert extract("requirements.md",b"# Requirements\n\nUse Markdown.")==[
        ("lines 1–3","# Requirements\n\nUse Markdown.")]
