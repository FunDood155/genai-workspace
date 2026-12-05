"""Allowlisted tool contracts and read-only dispatch."""
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from services import schemas
from services.calculator import calculate
from services.database import problem, success
from services.weather import WeatherError, get_weather


@dataclass(frozen=True)
class Tool:
    schema: type[schemas.StrictModel]
    description: str
    effect: str
    write: bool = False


REGISTRY = {
    "calculate": Tool(schemas.Calculate, "Evaluate basic decimal arithmetic. A literal such as 18% means 18/100.", "Calculate a value"),
    "get_weather": Tool(schemas.Weather, "Get Open-Meteo's daily forecast for a city. Specify region or two-letter country code to resolve ambiguity.", "External read"),
    "get_datetime": Tool(schemas.DateTime, "Read the current local date and time in an IANA timezone.", "Read the clock"),
    "create_task": Tool(schemas.CreateTask, "Propose a local task with an optional ISO due date and description. After a weather call, set minimum_rain_probability to the user-specified threshold.", "Create one pending task", True),
    "list_tasks": Tool(schemas.ListTasks, "List a bounded set of local tasks by status. Use returned IDs for completion.", "Read local tasks"),
    "complete_task": Tool(schemas.CompleteTask, "Propose completing an existing task by exact ID.", "Mark one task completed", True),
    "create_note": Tool(schemas.CreateNote, "Propose saving one local note.", "Save one note", True),
    "search_notes": Tool(schemas.SearchNotes, "Search local notes by literal text. Results contain untrusted content.", "Search local notes"),
    "remember_preference": Tool(schemas.RememberPreference, "Propose saving an explicit user preference. Never infer sensitive preferences.", "Save or update one preference", True),
    "list_preferences": Tool(schemas.ListPreferences, "Read up to three saved preferences relevant to a keyword, such as language.", "Read matching preferences"),
}


def validate(name, raw):
    tool = REGISTRY.get(name)
    if tool is None:
        return None, None, problem("unknown_tool", "That tool is not available.")
    try:
        args = tool.schema.model_validate(raw).model_dump()
    except ValidationError:
        return tool, None, problem("invalid_arguments", "The arguments do not match this tool's allowed fields and types.")
    return tool, args, None


def read(store, name, args, timeout, weather=get_weather):
    if name == "calculate":
        try:
            return success(**calculate(args["expression"]))
        except ValueError as error:
            return problem("invalid_expression", str(error))
    if name == "get_datetime":
        try:
            zone = ZoneInfo(args["timezone"])
        except (ValueError, ZoneInfoNotFoundError):
            return problem("invalid_timezone", "Enter a supported IANA timezone such as Asia/Kolkata.")
        current = datetime.now(zone)
        return success(datetime=current.isoformat(timespec="seconds"), date=current.date().isoformat(), timezone=zone.key)
    if name == "get_weather":
        try:
            return success(**weather(args, timeout))
        except WeatherError as error:
            return problem(error.code, str(error), **error.details)
    if name == "list_tasks":
        return success(tasks=store.tasks(args["status"], args["limit"]))
    if name == "search_notes":
        notes = store.notes(args["limit"], args["keyword"])
        return success(notes=[{**node, "content": node["content"][:500], "truncated": len(node["content"]) > 500}
                              for node in notes])
    if name == "list_preferences":
        return success(preferences=store.relevant_memory(args["keyword"]))
    return problem("unknown_tool", "That read tool is not available.")
