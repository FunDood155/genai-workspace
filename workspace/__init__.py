import os
from pathlib import Path

import markdown
import nh3
import psycopg
from dotenv import load_dotenv
from flask import Flask, abort, g, jsonify, redirect, render_template, request, url_for
from markupsafe import Markup
from pydantic import ValidationError
from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests as PoolQueueFull
from werkzeug.exceptions import HTTPException

from . import auth, ollama
from .connections import init_connections
from .provider import ProviderError


def boolean(name, default=False):
    return os.environ.get(name, str(default)).lower() == "true"


def create_app(overrides=None):
    load_dotenv()
    public = Path(__file__).resolve().parent.parent / "public" / "static"
    app = Flask(__name__, static_folder=str(public), static_url_path="/static")
    app.config.update(
        SUPABASE_URL=os.environ.get("SUPABASE_URL", ""), SUPABASE_PUBLISHABLE_KEY=os.environ.get("SUPABASE_PUBLISHABLE_KEY", ""),
        DATABASE_URL=os.environ.get("DATABASE_URL", ""),
        DB_POOL_SIZE=max(1, min(16, int(os.environ.get("DB_POOL_SIZE", 4)))),
        DB_LEASE_POOL_SIZE=max(1, min(8, int(os.environ.get("DB_LEASE_POOL_SIZE", 2)))),
        DB_POOL_TIMEOUT=max(0.1, min(10.0, float(os.environ.get("DB_POOL_TIMEOUT", 3)))),
        DB_POOL_MAX_IDLE=max(1.0, float(os.environ.get("DB_POOL_MAX_IDLE", 60))),
        DB_POOL_MAX_LIFETIME=max(1.0, float(os.environ.get("DB_POOL_MAX_LIFETIME", 600))),
        COOKIE_SECURE=boolean("COOKIE_SECURE", bool(os.getenv("VERCEL"))),
        AI_ENABLED=boolean("AI_ENABLED"), GROQ_API_KEY=os.environ.get("GROQ_API_KEY", "").strip(),
        AI_PROVIDER=os.environ.get("AI_PROVIDER", "groq"),
        EMBEDDING_PROVIDER=os.environ.get("EMBEDDING_PROVIDER", "gemini"),
        OLLAMA_BASE_URL=os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
        OLLAMA_MODEL=os.environ.get("OLLAMA_MODEL", ollama.CHAT_MODEL),
        EMBEDDING_MODEL=os.environ.get("EMBEDDING_MODEL", ollama.EMBED_MODEL),
        OLLAMA_NUM_CTX=int(os.environ.get("OLLAMA_NUM_CTX", 4096)),
        OLLAMA_TIMEOUT=float(os.environ.get("OLLAMA_TIMEOUT", 120)),
        OLLAMA_TURN_TIMEOUT=float(os.environ.get("OLLAMA_TURN_TIMEOUT", 240)),
        OLLAMA_THINK=boolean("OLLAMA_THINK"),
        GEMINI_API_KEY=os.environ.get("GEMINI_API_KEY", "").strip(),
        AI_USER_DAILY_CAP=max(1, int(os.environ.get("AI_USER_DAILY_CAP", 80))),
        AI_APP_DAILY_CAP=max(1, int(os.environ.get("AI_APP_DAILY_CAP", 150))),
        AI_APP_MINUTE_CAP=max(1, int(os.environ.get("AI_APP_MINUTE_CAP", 12))),
        RAG_MIN_SIMILARITY=max(.30, min(.99, float(os.environ.get("RAG_MIN_SIMILARITY", .55)))),
        SECRET_KEY=os.environ.get("FLASK_SECRET_KEY") or os.urandom(32),
        SESSION_COOKIE_SECURE=boolean("COOKIE_SECURE", bool(os.getenv("VERCEL"))),
        SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True,
        MAX_CONTENT_LENGTH=2 * 1024 * 1024 + 32768, MAX_FORM_PARTS=30, MAX_FORM_MEMORY_SIZE=65536,
    )
    app.config.update(overrides or {})
    ollama.validate(app.config)
    init_connections(app)
    from .views import pages
    app.register_blueprint(pages)

    @app.before_request
    def guard():
        if request.endpoint in {"static", "pages.health"}:
            return None
        auth.browser_security()
        g.user = None
        if request.endpoint in {"pages.login", None}:
            return None
        token = request.cookies.get(auth.ACCESS)
        if token:
            g.user = auth.verify(token)
        if not g.user:
            if request.path.startswith("/api/"):
                abort(401, "Sign in again to continue.")
            return redirect(url_for("pages.login"))

    @app.after_request
    def headers(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'; img-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        if hasattr(g, "csrf"):
            auth.set_csrf(response)
        return response

    @app.context_processor
    def shared():
        return {"csrf": getattr(g, "csrf", ""), "user": getattr(g, "user", None)}

    def error(message, code):
        return (jsonify(error=message), code) if request.path.startswith("/api/") else (
            render_template("error.html", message=message, code=code), code)

    @app.errorhandler(HTTPException)
    def http_error(exc):
        return error(exc.description, exc.code)

    @app.errorhandler(ValidationError)
    def validation_error(exc):
        fields = "; ".join(f"{'.'.join(map(str, item['loc']))}: {item['msg'].split(',')[0]}"
                           for item in exc.errors(include_input=False)[:4])
        return error(fields, 422)

    @app.errorhandler(ProviderError)
    def provider_error(exc):
        return error(str(exc), 503)

    @app.errorhandler(psycopg.Error)
    def database_error(exc):
        if isinstance(exc, (PoolClosed, PoolTimeout, PoolQueueFull)):
            return error("Workspace database capacity is busy. Try again shortly.", 503)
        if isinstance(exc, (psycopg.errors.UniqueViolation, psycopg.errors.ForeignKeyViolation,
                            psycopg.errors.LockNotAvailable)):
            return error("A record already exists, changed concurrently or has dependent records.", 409)
        app.logger.error("Database request failed (%s)", type(exc).__name__)
        return error("The workspace database is unavailable. Check the local setup and retry.", 503)

    app.add_template_filter(safe_markdown, "markdown")
    return app


def safe_markdown(text):
    html = markdown.markdown(text, extensions=["fenced_code", "tables", "sane_lists"])
    return Markup(nh3.clean(html, tags={"p", "h1", "h2", "h3", "h4", "strong", "em", "ul", "ol", "li",
                                      "a", "pre", "code", "blockquote", "br", "hr", "table",
                                      "thead", "tbody", "td", "th", "tr"},
                            attributes={"a": {"href","title"}}, url_schemes={"http","https","mailto"},
                            clean_content_tags={"script","style","svg","math"}))
