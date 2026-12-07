import json
import os
from collections import deque
from uuid import uuid4

import httpx
import pytest

from workspace import create_app
from workspace.db import transaction
from workspace.provider import ProviderError, Reply


def tool_call(name, args, identity=None):
    return {"id": identity or f"call_{uuid4().hex}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class ScriptedProvider:
    def __init__(self):
        self.replies = deque()
        self.requests = []
        self.embedding_requests = []
        self.fail_embedding = False

    def generate(self, system, history, tools, model, timeout):
        self.requests.append((system, history.copy(), tools, model))
        if not self.replies:
            return Reply("Ready.", 15)
        reply = self.replies.popleft()
        if isinstance(reply, Exception):
            raise reply
        return reply

    def call(self, name, **kwargs):
        self.replies.append(Reply(tokens=18, calls=[tool_call(name, kwargs)]))

    def answer(self, text):
        self.replies.append(Reply(text, 14))

    def embed(self, texts, kind):
        self.embedding_requests.append((texts,kind))
        if self.fail_embedding:
            raise ProviderError("Synthetic embedding failure.")
        vectors = []
        for text in texts:
            axis = next((i for i, token in enumerate(CORPUS) if token in text.lower()), 25)
            vectors.append([float(index == axis) for index in range(768)])
        return vectors


CORPUS = {
    "session": ("Auth requirements", "Session expiry is sixty minutes.", "When does a session expire?"),
    "keyboard": ("Accessibility requirements", "Keyboard shortcuts must be discoverable.", "What keyboard accommodation is required?"),
    "signed": ("Approval requirements", "Signed approvals expire after fifteen minutes.", "When is a signed approval invalid?"),
    "retention": ("Privacy requirements", "Retention policy keeps documents for ninety days.", "What is the retention period?"),
    "deadline": ("Task requirements", "Deadline displays the account timezone.", "Which timezone does the deadline use?"),
    "reindex": ("Search requirements", "Reindex operates on up to six passages at a time.", "How many passages can reindex process?"),
    "recovery": ("Account requirements", "Recovery is handled by an administrator.", "Who handles recovery?"),
    "mobile": ("Layout requirements", "Mobile uses a collapsible sidebar.", "What is the mobile layout rule?"),
}
PASSWORD = "SyntheticStarter-Only-382!"


@pytest.fixture
def provider():
    return ScriptedProvider()


@pytest.fixture
def local_env():
    variables = ("M06_TEST_URL","M06_TEST_DB","M06_TEST_PUBLISHABLE","M06_TEST_ADMIN_KEY")
    data = {key:os.getenv(key) for key in variables}
    if not all(data.values()):
        pytest.skip("Set M06_TEST_* for the isolated Supabase integration suite.")
    from urllib.parse import urlparse
    assert all(urlparse(data[key]).hostname in {"localhost","127.0.0.1","::1"}
               for key in ("M06_TEST_URL","M06_TEST_DB")), "Integration fixtures require loopback services."
    return data


def admin(local_env, method, path, payload=None):
    key = local_env["M06_TEST_ADMIN_KEY"]
    return httpx.request(method, local_env["M06_TEST_URL"]+"/auth/v1/admin/"+path,
                         headers={"apikey":key,"Authorization":f"Bearer {key}"},json=payload,timeout=5)


@pytest.fixture
def accounts(local_env):
    users = []
    for _ in range(2):
        email = f"workspace-test-{uuid4().hex[:16]}@example.com"
        res = admin(local_env,"POST","users",{"email":email,"password":PASSWORD,"email_confirm":True})
        assert res.status_code in {200,201}, res.text
        users.append(res.json())
    yield users
    for user in users:
        admin(local_env,"DELETE","users/"+user["id"])


@pytest.fixture
def app(local_env,provider):
    application = create_app(dict(TESTING=True,DATABASE_URL=local_env["M06_TEST_DB"],
                           SUPABASE_URL=local_env["M06_TEST_URL"],
                           SUPABASE_PUBLISHABLE_KEY=local_env["M06_TEST_PUBLISHABLE"],COOKIE_SECURE=False,
                           SECRET_KEY="test-only-flash-config",AI_ENABLED=True,PROVIDER_FACTORY=lambda:provider,
                           EMBEDDING_FACTORY=lambda:provider,
                           AI_APP_MINUTE_CAP=10000,AI_APP_DAILY_CAP=100000,AI_USER_DAILY_CAP=200))
    yield application
    application.extensions["workspace_connections"].close()


def form(client, path, data=None, **kwargs):
    token = client.get_cookie("workspace_csrf").value
    return client.post(path,data={"csrf":token, **(data or {})},**kwargs)


def login(app, user):
    client = app.test_client()
    assert client.get("/login").status_code == 200
    reply = form(client,"/login",{"email":user["email"],"password":PASSWORD})
    assert reply.status_code == 302, reply.data
    return client


@pytest.fixture
def signed(app, accounts):
    return [login(app,user) for user in accounts]


@pytest.fixture
def ready(app, accounts):
    with app.app_context(), transaction(accounts[0]["id"]) as db:
        db.execute("""insert into workspace_private.settings(owner_id,ai_allowed,share_context,auto_memory)
                      values (%s,true,true,true)""",(accounts[0]["id"],))
    return accounts[0]["id"]


def post_json(client,path,data):
    return client.post(path,json=data,headers={"X-CSRF-Token":client.get_cookie("workspace_csrf").value})


def send(client,message,mode="discuss",project=None,chat=None,**extra):
    body = dict(request_id=str(uuid4()), mode=mode, project_id=str(project) if project else None,
                conversation_id=str(chat) if chat else None, message=message)
    return post_json(client,"/api/turns",body|extra)


def capture(provider, message, value, category="personal_preference", key="fruit_preference", intent="explicit"):
    provider.call("save_memory", category=category, key=key, value=value, evidence=message, intent=intent)


def rest(local_env,client,method,path,body=None):
    token = client.get_cookie("workspace_access").value
    return httpx.request(method,local_env["M06_TEST_URL"]+"/rest/v1/"+path,
                         headers={"apikey":local_env["M06_TEST_PUBLISHABLE"],"Authorization":f"Bearer {token}"},
                         json=body,timeout=5)
