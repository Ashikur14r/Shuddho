from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .goal_schemas import _safe_text
from .notification_schemas import NotificationPreferences


WEEKDAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}

AutomationSafeTool = Literal[
    "report.create",
    "document.create",
    "career.create",
    "social.draft",
    "daily_plan.create",
    "personal_plan.create",
    "email.draft",
    "meeting.prepare",
]


def schedule_id(automation_id: str) -> str:
    return "shuddho-automation-" + automation_id


class AutomationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        raise ValueError("Datetime values must include a timezone offset")
    return value


def _timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except ZoneInfoNotFoundError as error:
        raise ValueError("Use a valid IANA timezone") from error
    return value


class AutomationSchedule(AutomationModel):
    kind: Literal["daily", "weekly"]
    hour: int = Field(ge=0, le=23)
    minute: int = Field(ge=0, le=59)
    weekdays: list[str] = Field(default_factory=list, max_length=7)

    @model_validator(mode="after")
    def valid_weekdays(self):
        values = [item.lower() for item in self.weekdays]
        if len(set(values)) != len(values) or any(item not in WEEKDAYS for item in values):
            raise ValueError("Weekdays must be unique values from mon through sun")
        if self.kind == "weekly" and not values:
            raise ValueError("Weekly schedules need at least one weekday")
        if self.kind == "daily" and values:
            raise ValueError("Daily schedules do not accept weekdays")
        self.weekdays = values
        return self


class AutomationOnceTrigger(AutomationModel):
    """One explicitly reviewed UTC instant, never a recurring local calendar."""

    kind: Literal["once"]
    run_at: datetime

    @field_validator("run_at", mode="before")
    @classmethod
    def explicit_timestamp(cls, value):
        if not isinstance(value, (str, datetime)):
            raise ValueError("Use an ISO 8601 timestamp with an explicit timezone offset")
        if isinstance(value, str) and "T" not in value:
            raise ValueError("Use an ISO 8601 timestamp with an explicit timezone offset")
        return value

    @field_validator("run_at")
    @classmethod
    def exact_instant(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("One-time reminders require an explicit timezone offset")
        try:
            value = value.astimezone(timezone.utc)
        except (OverflowError, ValueError) as error:
            raise ValueError("One-time reminder timestamp is outside the supported range") from error
        if value.microsecond:
            raise ValueError("One-time reminders require whole-second precision")
        if not 1970 <= value.year <= 2199:
            raise ValueError("One-time reminders require a year within Temporal's calendar range")
        return value


class AutomationEventTrigger(AutomationModel):
    """One explicit connected-read event source for bounded Agent wake-up."""

    kind: Literal["event"]
    grant_id: UUID


class AutomationMeetingTrigger(AutomationModel):
    """Periodically inspect one authorized calendar for upcoming meetings."""

    kind: Literal["meeting"]
    grant_id: UUID
    preparation_minutes: int = Field(default=30, ge=5, le=2880)
    scan_interval_minutes: Literal[5, 10, 15, 30, 60] = 15


AutomationTrigger = AutomationSchedule | AutomationOnceTrigger | AutomationEventTrigger | AutomationMeetingTrigger


class QuietHours(AutomationModel):
    start: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")

    @model_validator(mode="after")
    def not_empty(self):
        if self.start == self.end:
            raise ValueError("Quiet hours start and end must differ")
        return self


OutputLanguage = Annotated[str, Field(pattern=r"^(auto|[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)$", max_length=35)]


class WeeklyBriefingCreate(AutomationModel):
    """A reviewed Dhaka briefing. The server owns the budget, tool scope and recurrence."""

    objective: str = Field(min_length=3, max_length=4000)
    project_id: UUID
    document_ids: list[UUID] = Field(min_length=1, max_length=5)
    calendar_grant_id: UUID | None = None
    first_due_at: datetime
    output_language: OutputLanguage

    @model_validator(mode="after")
    def validate_review(self):
        _safe_text(self.objective)
        if len(set(self.document_ids)) != len(self.document_ids):
            raise ValueError("Select each document only once")
        due = self.first_due_at
        if due.tzinfo is None or due.second or due.microsecond or not 1970 <= due.year <= 2199:
            raise ValueError("Review a whole-minute timestamp with a timezone offset")
        self.first_due_at = due.astimezone(timezone.utc)
        return self


class AutomationCreate(AutomationModel):
    goal_id: UUID
    goal_revision: int = Field(ge=1)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    schedule: AutomationTrigger
    run_profile: Literal["goal", "reminder", "briefing", "meeting", "email", "deadline", "proactive"] = "goal"
    connector_read_grant_ids: list[UUID] = Field(default_factory=list, max_length=4)
    tool_allowlist: list[AutomationSafeTool] = Field(default_factory=list, max_length=4)
    output_language: OutputLanguage = "en"
    overlap_policy: Literal["skip", "buffer_one"] = "skip"
    catchup_window_seconds: int = Field(default=3600, ge=60, le=86400)
    quiet_hours: QuietHours | None = None
    expires_at: datetime | None = None

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        return _timezone(value)

    @field_validator("expires_at")
    @classmethod
    def aware_expiry(cls, value: datetime | None) -> datetime | None:
        return _aware(value)


class AutomationPatch(AutomationModel):
    expected_revision: int = Field(ge=1)
    goal_revision: int | None = Field(default=None, ge=1)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    schedule: AutomationTrigger | None = None
    run_profile: Literal["goal", "reminder", "briefing", "meeting", "email", "deadline", "proactive"] | None = None
    connector_read_grant_ids: list[UUID] | None = Field(default=None, max_length=4)
    tool_allowlist: list[AutomationSafeTool] | None = Field(default=None, max_length=4)
    output_language: str | None = Field(default=None, pattern=r"^(auto|[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)$", max_length=35)
    overlap_policy: Literal["skip", "buffer_one"] | None = None
    catchup_window_seconds: int | None = Field(default=None, ge=60, le=86400)
    quiet_hours: QuietHours | None = None
    expires_at: datetime | None = None

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str | None) -> str | None:
        return _timezone(value) if value is not None else None

    @field_validator("expires_at")
    @classmethod
    def aware_expiry(cls, value: datetime | None) -> datetime | None:
        return _aware(value)

    @model_validator(mode="after")
    def valid_patch(self):
        fields = self.model_fields_set - {"expected_revision"}
        if not fields:
            raise ValueError("Patch at least one automation field")
        required = {"goal_revision", "timezone", "schedule", "run_profile", "connector_read_grant_ids", "tool_allowlist", "output_language", "overlap_policy", "catchup_window_seconds"}
        if any(field in fields and getattr(self, field) is None for field in required):
            raise ValueError("Required automation fields cannot be null")
        return self


class AutomationTransition(AutomationModel):
    expected_revision: int = Field(ge=1)


# NotificationPreferences remains importable from this module for compatibility.


class NotificationRead(AutomationModel):
    notification_id: UUID
