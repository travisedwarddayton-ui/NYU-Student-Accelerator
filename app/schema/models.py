"""Pydantic models for golden record entities. Single source of truth for schema."""

import hashlib
from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


# --- Enums ---

class EntityStatus(str, Enum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    COMPLETED = "completed"
    EXPIRED = "expired"
    DISMISSED = "dismissed"

class Priority(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    NORMAL = "normal"
    LOW = "low"

class DeadlineType(str, Enum):
    ASSESSMENT = "assessment"
    ENROLLMENT = "enrollment"
    PAYMENT = "payment"
    REGISTRATION = "registration"
    FORM = "form"
    OTHER = "other"

class ScheduleChangeType(str, Enum):
    TIME = "time"
    LOCATION = "location"
    CANCELLATION = "cancellation"
    ADDITION = "addition"
    INSTRUCTOR = "instructor"
    OTHER = "other"

class FinancialEventType(str, Enum):
    TUITION = "tuition"
    SCHOLARSHIP = "scholarship"
    REFUND = "refund"
    FEE = "fee"
    FINANCIAL_AID = "financial_aid"
    PAYMENT_CONFIRMATION = "payment_confirmation"
    OTHER = "other"

class ActionItemType(str, Enum):
    FORM = "form"
    SURVEY = "survey"
    DOCUMENT_UPLOAD = "document_upload"
    REPLY_NEEDED = "reply_needed"
    APPOINTMENT = "appointment"
    REGISTRATION = "registration"
    PAYMENT = "payment"
    OTHER = "other"

class AlertType(str, Enum):
    NEW_DEADLINE = "new_deadline"
    CHANGED_DEADLINE = "changed_deadline"
    APPROACHING_DEADLINE = "approaching_deadline"
    FINANCIAL = "financial"
    GRADE = "grade"
    ACTION_REQUIRED = "action_required"
    PATTERN = "pattern"
    MISSING_RESPONSE = "missing_response"
    NEW_TOPIC = "new_topic"
    ANOMALY = "anomaly"
    CONTACT_SPIKE = "contact_spike"

class AlertStatus(str, Enum):
    NEW = "new"
    SEEN = "seen"
    DISMISSED = "dismissed"
    ACTIONED = "actioned"


# --- Helpers ---

def make_id(*parts: str) -> str:
    """Deterministic ID from parts. Same input = same ID = deduplication."""
    raw = ":".join(str(p).lower().strip() for p in parts if p)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# --- Entity Models ---

class Deadline(BaseModel):
    title: str
    due_date: Optional[str] = None
    course_code: Optional[str] = None
    type: DeadlineType = DeadlineType.OTHER
    confidence: float = Field(ge=0.0, le=1.0)

    def entity_id(self, student_email: str) -> str:
        return make_id(student_email, "deadline", self.title, self.due_date or "")


class ScheduleChange(BaseModel):
    description: str
    change_type: ScheduleChangeType
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    effective_date: Optional[str] = None
    course_code: Optional[str] = None
    confidence: float = Field(ge=0.0, le=1.0)

    def entity_id(self, student_email: str) -> str:
        return make_id(student_email, "schedule", self.description)


class FinancialEvent(BaseModel):
    title: str
    type: FinancialEventType
    amount: Optional[float] = None
    currency: str = "USD"
    due_date: Optional[str] = None
    action_required: bool = False
    confidence: float = Field(ge=0.0, le=1.0)

    def entity_id(self, student_email: str) -> str:
        return make_id(student_email, "financial", self.title, str(self.amount or ""))


class GradeUpdate(BaseModel):
    course_code: Optional[str] = None
    assessment: Optional[str] = None
    result: Optional[str] = None
    score: Optional[float] = None
    date: Optional[str] = None
    confidence: float = Field(ge=0.0, le=1.0)

    def entity_id(self, student_email: str) -> str:
        return make_id(student_email, "grade", self.course_code or "", self.result, self.date or "")


class ActionItem(BaseModel):
    description: str
    type: ActionItemType = ActionItemType.OTHER
    priority: Priority = Priority.NORMAL
    due_date: Optional[str] = None
    confidence: float = Field(ge=0.0, le=1.0)

    def entity_id(self, student_email: str) -> str:
        return make_id(student_email, "action", self.description)


class StudentAlert(BaseModel):
    type: AlertType
    title: str
    body: str
    priority: Priority
    entity_type: str
    student_email: str

    def alert_id(self) -> str:
        return make_id(self.student_email, "alert", self.title, self.type.value)


# --- Enrichment result from LLM ---

class EmailEnrichmentResult(BaseModel):
    """What the LLM returns for a batch of emails."""
    deadlines: list[Deadline] = []
    schedule_changes: list[ScheduleChange] = []
    financial_events: list[FinancialEvent] = []
    grade_updates: list[GradeUpdate] = []
    action_items: list[ActionItem] = []
    # Which email index (in the batch) each entity came from
    source_indices: dict[str, list[int]] = {}
    # LLM-assigned category per email index: {"0": "academic", "1": "marketing", ...}
    categories: dict[str, str] = {}
