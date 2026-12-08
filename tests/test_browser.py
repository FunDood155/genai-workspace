import os
from threading import Thread
from uuid import uuid4

import pytest
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

from conftest import PASSWORD
from workspace.agent import add_event
from workspace.db import transaction


@pytest.mark.browser
def test_desktop_mobile_workspace_and_approval(app,accounts,ready,provider):
    with app.app_context(),transaction(ready) as db:
        project=db.insert("projects",title="Browser project")["id"]
        thread=db.insert("conversations",title="Browser conversation",project_id=project)["id"]
        for number in range(27):
            db.insert("conversations",title=f"Earlier conversation {number:02d}",project_id=project)
            item=db.insert("messages",conversation_id=thread,role="user",body=f"Earlier message {number}")
            if number < 3:
                run=db.insert("runs",conversation_id=thread,user_message_id=item["id"],request_id=uuid4(),
                              mode="discuss",status="completed")
                add_event(db,run["id"],"tool",{"name":"current_time","result":{"status":"saved"}})
    server=make_server("127.0.0.1",0,app,threaded=True)
    process=Thread(target=server.serve_forever,daemon=True)
    process.start()
    base=f"http://127.0.0.1:{server.server_port}"
    browser_executable=os.getenv("M06_CHROMIUM")
    try:
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(executable_path=browser_executable,args=["--no-sandbox"])
            page=browser.new_page(viewport={"width":1440,"height":920})
            page.set_default_timeout(8000)
            page.goto(base+"/login")
            page.get_by_label("Email").fill(accounts[0]["email"])
            page.get_by_label("Password").fill(PASSWORD)
            page.get_by_role("button",name="Sign in").click()
            page.get_by_role("heading",name="Assistant",exact=True).wait_for()
            for path,title in [("/projects","Projects"),("/tasks","All tasks"),("/knowledge","Knowledge"),
                               ("/memory","Memory"),("/settings","Settings")]:
                page.goto(base+path)
                page.get_by_role("heading",name=title,level=1,exact=True).wait_for()
            page.goto(base+f"/projects/{project}?tab=decisions")
            page.get_by_role("heading",name="Confirmed decisions").wait_for()
            page.goto(base+f"/assistant?chat={thread}")
            page.get_by_role("heading",name="Assistant",exact=True).wait_for()
            history_requests=[]
            page.on("request",lambda request: history_requests.append(request.url)
                    if "/api/runs/" in request.url or "/runs?id=" in request.url else None)
            for number in range(3):
                older=page.locator(".message").filter(has_text=f"Earlier message {number}").first
                older.get_by_role("button",name="Show actions and sources").click()
                older.get_by_text("Execution details").wait_for()
            assert len(history_requests)==1 and "/runs?id=" in history_requests[0]
            heights=page.evaluate("""() => {
              const history=document.querySelector('#history'), side=document.querySelector('.sidebar');
              const composer=document.querySelector('#composer');
              const before=composer.getBoundingClientRect().y;
              history.scrollTop=0; side.scrollTop=250;
              return [history.scrollHeight>history.clientHeight,side.scrollHeight>side.clientHeight,
                      history.scrollTop===0,side.scrollTop>0,before===composer.getBoundingClientRect().y];
            }""")
            assert all(heights),heights
            provider.call("create_tasks",tasks=[{"title":"Browser-approved task"}])
            provider.answer("Review the proposal. **Ready.** <img src=x onerror=alert(1)>")
            assert not page.get_by_role("group", name="Assistant mode").count()
            assert not page.get_by_role("button", name="Switch scope").count()
            compose = page.get_by_role("textbox", name="Message", exact=True)
            assert page.get_by_role("button", name="Send").is_disabled()
            compose.fill("Create task Browser-approved task")
            compose.press("Shift+Enter")
            assert compose.input_value().endswith("\n")
            compose.evaluate("(node) => node.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', isComposing: true, bubbles: true}))")
            assert not provider.requests
            compose.press("Enter")
            page.get_by_role("button", name="Approve exact changes").wait_for()
            page.reload()
            page.get_by_role("button", name="Approve exact changes").click()
            page.get_by_text("Task created: Browser-approved task.").wait_for()
            page.get_by_text("Execution details", exact=True).last.click()
            page.get_by_text("Review task batch · approved").wait_for()
            page.get_by_text(f"Model responded · {provider.requests[-1][3]} · Routine request").wait_for()
            assert not page.locator(".message img").count()
            page.set_viewport_size({"width":1024,"height":768})
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            assert page.get_by_role("button", name="Send").is_visible()
            assert page.get_by_text("It has not been applied.", exact=False).count() == 0
            page.get_by_role("button",name="Temporary chat").click()
            page.get_by_text("This conversation disappears when you leave.").wait_for()
            page.get_by_role("button",name="Temporary chat").click()
            page.set_viewport_size({"width":390,"height":844})
            page.reload()
            page.get_by_role("button",name="Toggle workspace sidebar").click()
            assert page.get_by_role("link",name="Global assistant").is_visible()
            page.keyboard.press("Escape")
            assert not page.get_by_role("link",name="Global assistant").is_visible()
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            assert page.get_by_role("button",name="Send").is_visible()
            page.get_by_role("button",name="Toggle workspace sidebar").click()
            page.get_by_role("button",name="Sign out").click()
            page.get_by_role("button",name="Sign in").wait_for()
            browser.close()
    finally:
        server.shutdown()
        process.join(timeout=5)


@pytest.mark.browser
def test_local_stream_reauth_restores_draft_and_request(app, accounts, ready):
    import json
    import httpx

    from test_ollama import Chunks, frame, install, native, ndjson

    calls, requests = [], []
    def model(request):
        calls.append(json.loads(request.content))
        if calls[-1]["options"]["num_predict"] == 32:
            return httpx.Response(200, content=ndjson(frame("Local draft recovery", done=True)))
        return httpx.Response(200, stream=Chunks(ndjson(frame(
            calls=[native("create_tasks", {"tasks": [{"title": "Recovered task"}]})], done=True))))

    install(app, model)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.getenv("M06_CHROMIUM"), args=["--no-sandbox"])
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.set_default_timeout(8000)
            def authenticate(target):
                target.get_by_label("Email").fill(accounts[0]["email"])
                target.get_by_label("Password").fill(PASSWORD)
                target.get_by_role("button", name="Sign in").click()
                target.get_by_role("heading", name="Assistant", exact=True).wait_for()
            page.goto(base + "/login")
            authenticate(page)
            page.goto(base + "/assistant")
            page.on("request", lambda request: requests.append(request.post_data_json)
                    if request.url.endswith("/api/turns/stream") else None)
            box = page.get_by_role("textbox", name="Message", exact=True)
            box.fill("Create a task: Recovered task")
            page.context.clear_cookies(name="workspace_access")
            box.press("Enter")
            recovery = page.get_by_role("link", name="Sign in again")
            recovery.wait_for()
            assert box.input_value() == "Create a task: Recovered task" and not calls
            with page.expect_popup() as popup:
                recovery.click()
            reauth = popup.value
            authenticate(reauth)
            reauth.close()
            page.reload()
            page.get_by_text("Draft restored.", exact=False).wait_for()
            box.press("Enter")
            page.get_by_role("button", name="Approve exact changes").wait_for()
            assert requests[0]["request_id"] == requests[1]["request_id"]
            page.get_by_text("1 change needs your review.").wait_for()
            page.reload()
            page.get_by_role("button", name="Approve exact changes").click()
            page.get_by_text("Task created: Recovered task.").wait_for()
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            browser.close()
        with app.app_context(), transaction(ready) as db:
            assert db.one("select count(*) as n from tasks where title='Recovered task'")["n"] == 1
    finally:
        server.shutdown()
        worker.join(timeout=5)
