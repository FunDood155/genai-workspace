from flask import current_app
from werkzeug.exceptions import Forbidden, NotFound, ServiceUnavailable, TooManyRequests

from .db import transaction


def allowed(settings, context=False):
    config = current_app.config
    if not config["AI_ENABLED"] or not (config["GEMINI_API_KEY"] or config.get("PROVIDER_FACTORY")):
        raise ServiceUnavailable("AI is disabled. The manual workspace is available.")
    if not settings["ai_allowed"]:
        raise Forbidden("Enable Gemini processing in Settings to use AI.")
    if context and not settings["share_context"]:
        raise Forbidden("Enable saved context sharing in Settings to send records to Gemini.")


def reserve(actor, context=False, *, run=None, attempt=0, tokens=0):
    config = current_app.config
    with transaction(actor) as db:
        allowed(db.settings(), context)
        # Each successive reservation depends on the previous one, preserving lock order
        # between callers. Any failed check rolls back every counter in this transaction.
        counts = db.one("""with daily as (
                    insert into workspace_private.app_budget as b(period,bucket,used)
                    values ('day',date_trunc('day',now() at time zone 'UTC') at time zone 'UTC',1)
                    on conflict (period,bucket) do update set used=b.used+1
                    where b.used<%s returning used
                ), minute as (
                    insert into workspace_private.app_budget as b(period,bucket,used)
                    select 'minute',date_trunc('minute',now() at time zone 'UTC') at time zone 'UTC',1 from daily
                    on conflict (period,bucket) do update set used=b.used+1
                    where b.used<%s returning used
                ), personal as (
                    insert into workspace_private.user_budget as b(owner_id,bucket,used)
                    select %s::uuid,(now() at time zone 'UTC')::date,1 from minute
                    on conflict (owner_id,bucket) do update set used=b.used+1
                    where b.used<%s returning used
                ), recorded as (
                    update workspace_private.runs
                    set model_calls=%s, provider_tokens=provider_tokens+%s
                    where id=%s and exists (select 1 from personal) returning id
                ), pruned as (
                    delete from workspace_private.app_budget where bucket<now()-interval '3 days'
                      and exists (select 1 from personal)
                )
                select exists (select 1 from minute) as app,
                       exists (select 1 from personal) as personal,
                       exists (select 1 from recorded) as recorded""",
                (config["AI_APP_DAILY_CAP"], config["AI_APP_MINUTE_CAP"], actor,
                 config["AI_USER_DAILY_CAP"], attempt, tokens, run))
        if not counts["app"]:
            raise TooManyRequests("Workspace AI limit reached. Try again when the usage window resets.")
        if not counts["personal"]:
            raise TooManyRequests("Your daily AI limit has been reached. It resets at midnight UTC.")
        if run and not counts["recorded"]:
            raise NotFound("That record is unavailable.")
