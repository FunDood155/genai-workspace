"""Strict schemas shared by Gemini declarations and local input validation."""
from datetime import date
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def meaningful(value: str) -> str:
    value.encode("utf-8")
    if not value.strip() or "\x00" in value:
        raise ValueError("Enter readable text.")
    return value.strip()


def valid_date(value: str) -> str:
    date.fromisoformat(value)
    return value


Title = Annotated[str, Field(min_length=1, max_length=120), AfterValidator(meaningful)]
DateString = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$"), AfterValidator(valid_date)]
RecordID = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
RequestID = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class StartRun(StrictModel):
    prompt: Annotated[str, Field(min_length=1, max_length=4000), AfterValidator(meaningful)]
    request_id: RequestID


class Decision(StrictModel):
    approval_id: RecordID
    decision: Literal["approve", "reject"]


class Empty(StrictModel):
    pass


class Calculate(StrictModel):
    expression: Annotated[str, Field(min_length=1, max_length=120), AfterValidator(meaningful)]


class Weather(StrictModel):
    location: Title
    day: Literal["today", "tomorrow"] = "today"
    region: Annotated[str, Field(min_length=1, max_length=80), AfterValidator(meaningful)] | None = None
    country_code: Annotated[str, Field(pattern=r"^[A-Z]{2}$")] | None = None


class DateTime(StrictModel):
    timezone: Annotated[str, Field(min_length=1, max_length=64), AfterValidator(meaningful)] = "Asia/Kolkata"


class CreateTask(StrictModel):
    minimum_rain_probability: Annotated[int, Field(ge=0, le=100)] | None = None
    title: Title
    due_date: DateString | None = None
    description: Annotated[str, Field(max_length=600), AfterValidator(meaningful)] | None = None


class ListTasks(StrictModel):
    status: Literal["pending", "completed", "all"] = "pending"
    limit: Annotated[int, Field(ge=1, le=8)] = 5


class CompleteTask(StrictModel):
    task_id: RecordID


class CreateNote(StrictModel):
    title: Title
    content: Annotated[str, Field(min_length=1, max_length=2000), AfterValidator(meaningful)]


class SearchNotes(StrictModel):
    keyword: Title
    limit: Annotated[int, Field(ge=1, le=5)] = 4


class RememberPreference(StrictModel):
    key: Annotated[str, Field(min_length=1, max_length=64), AfterValidator(meaningful)]
    value: Annotated[str, Field(min_length=1, max_length=240), AfterValidator(meaningful)]


class ListPreferences(StrictModel):
    keyword: Title
