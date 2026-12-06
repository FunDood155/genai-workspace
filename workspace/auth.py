import secrets
from uuid import UUID

import httpx
from flask import abort, current_app, g, request

ACCESS = "workspace_access"
CSRF = "workspace_csrf"


def auth_request(method, path, token=None, payload=None):
    config = current_app.config
    if not config["SUPABASE_URL"] or not config["SUPABASE_PUBLISHABLE_KEY"]:
        abort(503, "Configure the Supabase URL and publishable key.")
    headers = {"apikey": config["SUPABASE_PUBLISHABLE_KEY"]}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        return current_app.extensions["workspace_connections"].http("auth").request(method, config["SUPABASE_URL"].rstrip("/") + "/auth/v1/" + path,
                             headers=headers, json=payload, timeout=5.0)
    except httpx.RequestError:
        abort(503, "Supabase Auth is unavailable. Try again shortly.")


def verify(token):
    response = auth_request("GET", "user", token)
    if response.status_code == 429 or response.status_code >= 500:
        abort(503, "Supabase Auth is temporarily unavailable.")
    if response.is_success:
        body = response.json()
        try:
            return {"id": UUID(body["id"]), "email": body.get("email", "")}
        except (ValueError, KeyError, TypeError):
            return None
    return None


def browser_security():
    g.csrf = request.cookies.get(CSRF) or secrets.token_urlsafe(32)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        submitted = request.headers.get("X-CSRF-Token") or request.form.get("csrf", "")
        if not submitted.isascii() or not secrets.compare_digest(g.csrf, submitted):
            abort(403, "Refresh the page before submitting this form.")


def set_csrf(response):
    if not request.cookies.get(CSRF):
        set_cookie(response, CSRF, g.csrf, 3600 * 12)


def set_cookie(response, key, value, age):
    response.set_cookie(key, value, max_age=age, httponly=True,
                        secure=current_app.config["COOKIE_SECURE"], samesite="Lax", path="/")
