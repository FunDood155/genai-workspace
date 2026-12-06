from flask import current_app
from werkzeug.exceptions import Forbidden, ServiceUnavailable, TooManyRequests

from .db import transaction


def allowed(settings, context=False):
    config = current_app.config
    if not config["AI_ENABLED"] or not (config["GEMINI_API_KEY"] or config.get("PROVIDER_FACTORY")):
        raise ServiceUnavailable("AI is disabled. The manual workspace is available.")
    if not settings["ai_allowed"]:
        raise Forbidden("Enable Gemini processing in Settings to use AI.")
    if context and not settings["share_context"]:
        raise Forbidden("Enable saved context sharing in Settings to send records to Gemini.")


def reserve(actor, context=False):
    config = current_app.config
    with transaction(actor) as db:
        allowed(db.settings(), context)
        for window, cap in [("day", config["AI_APP_DAILY_CAP"]), ("minute", config["AI_APP_MINUTE_CAP"])]:
            row = db.one("""insert into workspace_private.app_budget as b(period,bucket,used)
                            values (%s,(date_trunc(%s,now() at time zone 'UTC') at time zone 'UTC'),1)
                            on conflict (period,bucket) do update set used=b.used+1
                            where b.used<%s returning used""", (window, window, cap))
            if not row:
                raise TooManyRequests("Workspace AI limit reached. Try again when the usage window resets.")
        row = db.one("""insert into workspace_private.user_budget as b(owner_id,bucket,used)
                        values (%s,(now() at time zone 'UTC')::date,1)
                        on conflict (owner_id,bucket) do update set used=b.used+1
                        where b.used<%s returning used""", (actor, config["AI_USER_DAILY_CAP"]))
        if not row:
            raise TooManyRequests("Your daily AI limit has been reached. It resets at midnight UTC.")
        db.execute("delete from workspace_private.app_budget where bucket<now()-interval '3 days'")
