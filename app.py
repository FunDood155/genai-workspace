"""Loopback-only Flask UI and state API for GenAI Agent Studio."""
import hmac
import os
from pathlib import Path
from secrets import token_urlsafe
from threading import Lock

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, session
from pydantic import ValidationError
from werkzeug.exceptions import BadRequest, HTTPException

from services.agent import ACTIVE_LIMIT, MODEL_LIMIT, TOOL_LIMIT, Agent
from services.database import StateError, Store
from services.gemini import MODEL, Gemini
from services.schemas import Decision, Empty, StartRun
from services.tools import REGISTRY

ROOT = Path(__file__).resolve().parent


def create_app(config=None):
    load_dotenv(ROOT / ".env")
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=token_urlsafe(32), TRUSTED_HOSTS=["localhost", "127.0.0.1", "[::1]"],
        MAX_CONTENT_LENGTH=32 * 1024,
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict",
        DB_PATH=ROOT / "data" / "agent.sqlite3",
        AI_ENABLED=os.getenv("AI_ENABLED", "").lower() == "true",
        GEMINI_API_KEY=os.getenv("GEMINI_API_KEY", "").strip(),
    )
    app.config.update(config or {})
    startup_lock = Lock()

    def agent():
        with startup_lock:
            if "studio_agent" not in app.extensions:
                store = Store(app.config["DB_PATH"])
                provider = app.config.get("PROVIDER") or Gemini(app.config["GEMINI_API_KEY"])
                weather = app.config.get("WEATHER")
                app.extensions["studio_agent"] = Agent(store, provider, weather) if weather else Agent(store, provider)
            return app.extensions["studio_agent"]

    def unavailable():
        if not app.config["AI_ENABLED"]:
            return "Generation is disabled. Set AI_ENABLED=true and configure your local Gemini key to start runs."
        if not app.config["GEMINI_API_KEY"] and not app.config.get("PROVIDER"):
            return "The local Gemini key is missing. Add GEMINI_API_KEY to .env and restart Flask."
        return None

    def failure(message, status):
        return jsonify(error=message), status

    @app.before_request
    def protect_api():
        if not request.path.startswith("/api/"):
            return None
        origin = request.headers.get("Origin")
        if (origin is not None and origin != request.host_url.rstrip("/")) or request.headers.get(
            "Sec-Fetch-Site"
        ) not in (None, "same-origin", "none"):
            return failure("Open the app on this local origin.", 403)
        if request.method == "POST":
            provided = request.headers.get("X-Studio-CSRF", "")
            expected = session.get("csrf", "")
            if not expected or not provided.isascii() or not hmac.compare_digest(provided, expected):
                return failure("Refresh the app to get a valid request token.", 403)
            if request.mimetype != "application/json":
                return failure("This request requires JSON.", 415)
        return None

    @app.after_request
    def headers(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.path == "/" or request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(StateError)
    def state_error(error):
        return failure(str(error), error.status)

    @app.errorhandler(HTTPException)
    def http_error(error):
        if request.path.startswith("/api/"):
            return failure(error.name, error.code)
        return error

    @app.errorhandler(Exception)
    def unexpected(error):
        app.logger.error("Studio operation failed (%s).", type(error).__name__)
        return failure("The local app could not finish this request.", 500)

    @app.get("/")
    def index():
        if "csrf" not in session:
            session["csrf"] = token_urlsafe(32)
        return render_template("index.html", csrf=session["csrf"])

    @app.get("/api/status")
    def status():
        message = unavailable()
        return jsonify(
            model=MODEL, generation_available=message is None, message=message,
            limits={"model_calls": MODEL_LIMIT, "tool_calls": TOOL_LIMIT, "active_seconds": ACTIVE_LIMIT},
            tools=[{"name": name, "description": tool.description, "write": tool.write}
                   for name, tool in REGISTRY.items()],
        )

    @app.get("/api/records")
    def records():
        return jsonify(**agent().store.records())

    @app.get("/api/runs")
    def recent():
        return jsonify(runs=agent().store.recent())

    @app.get("/api/runs/<run_id>")
    def detail(run_id):
        return jsonify(agent().store.view(run_id))

    def parse(schema):
        try:
            return schema.model_validate(request.get_json())
        except (BadRequest, ValidationError, RecursionError) as error:
            raise StateError("Check the request fields and try again.", 400) from error

    @app.post("/api/runs")
    def start():
        data = parse(StartRun)
        issue = unavailable()
        if issue:
            return failure(issue, 503)
        return jsonify(agent().start(data.prompt, data.request_id))

    @app.post("/api/runs/<run_id>/decision")
    def decide(run_id):
        data = parse(Decision)
        issue = unavailable()
        if issue:
            return failure(issue, 503)
        return jsonify(agent().decide(run_id, data.approval_id, data.decision))

    @app.post("/api/runs/<run_id>/cancel")
    def cancel(run_id):
        parse(Empty)
        return jsonify(agent().cancel(run_id))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
