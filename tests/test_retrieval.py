from io import BytesIO
from uuid import UUID

import pytest

from conftest import CORPUS, form
from workspace import knowledge
from workspace.db import transaction
from workspace.models import Memory
from workspace import memory


@pytest.fixture
def corpus(app,ready):
    with app.app_context(),transaction(ready) as db:
        project=db.insert("projects",title="Synthetic requirements")["id"]
        docs=[knowledge.upload(db,project,title+".txt",text.encode())["id"]
              for title,text,_ in CORPUS.values()]
    with app.app_context():
        for doc in docs:
            assert knowledge.index_document(ready,doc)=="Document indexing complete."
    return project


def test_search_passages_is_preparsed_and_security_invoker(app, ready):
    with app.app_context(), transaction(ready) as db:
        function = db.one("""select prosqlbody is not null as bound_at_creation,
                                    not prosecdef as security_invoker
                             from pg_proc
                             where oid='public.search_passages(uuid, extensions.vector, real)'::regprocedure""")
        assert function == {"bound_at_creation": True, "security_invoker": True}


def test_ten_question_retrieval_evaluation(app,ready,corpus,provider):
    good,false_matches=0,0
    with app.app_context():
        for title,_,question in CORPUS.values():
            result=knowledge.search(ready,corpus,question)
            assert result["mode"]=="semantic"
            assert result["passages"][0]["locator"]=="lines 1–1"
            good+=int(result["passages"][0]["title"]==title+".txt")
        for question in ["What is the cafeteria menu?","Were lunar samples analyzed?"]:
            result=knowledge.search(ready,corpus,question)
            false_matches+=int(bool(result["passages"]))
        assert not knowledge.search(ready,None,"session")["passages"]
    assert good==8 and false_matches==0
    assert {kind for _,kind in provider.embedding_requests}=={"RETRIEVAL_DOCUMENT","RETRIEVAL_QUERY"}
    print(f"Retrieval evaluation at cutoff 0.55 / top-4: {good}/8 hits, {false_matches}/2 false matches.")


def test_keyword_fallback_failed_index_duplicate_delete(app,ready,signed,provider):
    client=signed[0]
    with app.app_context(),transaction(ready) as db:
        db.execute("update workspace_private.settings set auto_index=false")
    def payload():
        return {"file":(BytesIO(b"session expiry must be sixty minutes"),"scope.txt")}
    assert form(client,"/documents",payload(),content_type="multipart/form-data").status_code==302
    assert form(client,"/documents",payload(),content_type="multipart/form-data").status_code==409
    with app.app_context(),transaction(ready) as db:
        doc=db.one("select id from documents")["id"]
    provider.fail_embedding=True
    with app.app_context():
        assert "Indexing paused" in knowledge.index_document(ready,doc)
        result=knowledge.search(ready,None,"session")
        assert result["mode"]=="keyword" and result["passages"][0]["title"]=="scope.txt"
    provider.fail_embedding=False
    with app.app_context():
        assert knowledge.index_document(ready,doc)=="Document indexing complete."
        assert knowledge.search(ready,None,"session")["mode"]=="semantic"
    assert form(client,"/documents/"+str(doc),{"action":"delete","confirm":"yes"}).status_code==302
    with app.app_context():
        assert not knowledge.search(ready,None,"session")["passages"]


def test_memory_indexing_retrieves_only_active_revision(app,ready,provider):
    with app.app_context(),transaction(ready) as db:
        entry=memory.save(db,None,Memory(category="personal_preference",key="session",value="session notes"))
    mid=UUID(entry["memory_id"])
    with app.app_context():
        knowledge.index_memory(ready,mid)
        result=knowledge.search(ready,None,"session",include_memory=True)
        assert result["memories"][0]["value"]=="session notes"
    with app.app_context(),transaction(ready) as db:
        memory.save(db,None,Memory(category="personal_preference",key="session",value="mobile notes"))
    with app.app_context():
        assert not knowledge.search(ready,None,"session",include_memory=True)["memories"]
