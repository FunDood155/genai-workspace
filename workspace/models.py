from datetime import date
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=140)]
Body = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)]
Value = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=800)]
Query = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Mode = Literal["discuss", "plan", "act"]
Category = Literal["personal_information", "personal_preference", "general_instruction",
                   "project_memory", "project_instruction", "project_decision", "project_workflow"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Project(Input):
    title: Title
    description: str = Field("", max_length=5000)
    status: Literal["active", "paused", "completed", "archived"] = "active"
    due: date | None = None


class Task(Input):
    title: Title
    description: str = Field("", max_length=5000)
    status: Literal["todo", "doing", "done"] = "todo"
    priority: Literal["low", "normal", "high"] = "normal"
    due: date | None = None


class Note(Input):
    title: Title
    body: Body


class Conversation(Input):
    title: Title
    archived: bool = False


class Settings(Input):
    display_name: str = Field("", max_length=100)
    timezone: str = Field("UTC", max_length=70)
    ai_allowed: bool = False
    share_context: bool = False
    auto_memory: bool = False
    use_memory: bool = True
    action_policy: Literal["approval", "low_risk", "allow_all"] = "approval"

    @field_validator("timezone")
    @classmethod
    def timezone_exists(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Enter an IANA timezone such as Asia/Kolkata.") from None
        return value


class Turn(Input):
    conversation_id: UUID | None = None
    project_id: UUID | None = None
    request_id: UUID
    mode: Mode | None = None
    temporary: bool = False
    allow_auto: bool = False
    message: Body
    temporary_history: list["History"] = Field(default_factory=list, max_length=8)


class History(Input):
    user: Annotated[str, StringConstraints(max_length=3000)]
    assistant: Annotated[str, StringConstraints(max_length=3500)]


class Memory(Input):
    category: Category
    key: Annotated[str, StringConstraints(min_length=1, max_length=70)]
    value: Value


class Capture(Memory):
    evidence: Annotated[str, StringConstraints(min_length=8, max_length=1000)]
    intent: Literal["explicit", "correction", "confirmed", "material_change", "ambiguous", "tentative"]


class Search(Input):
    query: Query


class Empty(Input):
    pass


class TaskList(Input):
    status: Literal["any", "todo", "doing", "done"] = "any"


class TaskBatch(Input):
    tasks: list[Task] = Field(min_length=1, max_length=5)


class TaskUpdate(Input):
    task_id: UUID | None = None
    task_name: Title | None = None
    extend_by_days: int | None = Field(None, ge=1, le=365)
    status: Literal["todo", "doing", "done"] | None = None
    priority: Literal["low", "normal", "high"] | None = None
    title: Title | None = None
    due: date | None = None


class NewChat(Input):
    title: Title = "New conversation"
    project_id: UUID | None = None


class NamedTarget(Input):
    name: Title


class ListRecords(Input):
    query: Query | None = None


class ProjectPatch(Input):
    title: Title | None = None
    description: Annotated[str, StringConstraints(max_length=5000)] | None = None
    status: Literal["active", "paused", "completed", "archived"] | None = None
    due: date | None = None


class NotePatch(NamedTarget):
    title: Title | None = None
    body: Body | None = None


class DocumentPatch(NamedTarget):
    title: Title | None = None
    text: Body | None = None


class DocumentText(Input):
    title: Title
    text: Body


class CaptureBatch(Input):
    items: list[Capture] = Field(min_length=1, max_length=5)
