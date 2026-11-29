"""Structured reply schema and evidence-backed notes for a troubleshooting session."""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from diagnostic_registry import DiagnosticRecord


SpecializedCategory = Literal["internet", "performance", "storage", "audio", "gaming"]
Category = Literal[SpecializedCategory, "general"]
FactKind = Literal["system_information", "symptoms", "recent_changes", "attempted_steps", "reported_results"]

FACT_LABELS: dict[FactKind, str] = {
    "system_information": "System information",
    "symptoms": "Reported symptoms",
    "recent_changes": "Recent changes",
    "attempted_steps": "Steps already tried",
    "reported_results": "Reported results",
}


class Stage(StrEnum):
    IDENTIFY = "Problem identification"
    GATHER = "Gathering diagnostic information"
    EVALUATE = "Evaluating possible causes"
    GUIDE = "Guided troubleshooting"
    RESOLVE = "Resolution or escalation"


class SessionOutcome(StrEnum):
    IN_PROGRESS = "Troubleshooting in progress"
    RESOLVED = "Problem resolved"
    UNRESOLVED = "Problem unresolved"
    ESCALATE = "Professional assistance recommended"


class ReportedFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quote: str = Field(description="An exact excerpt of a user message, including relevant qualifiers.")
    replaces: str | None = Field(description="The exact old note an explicit user correction supersedes, or null.")


class FactUpdates(BaseModel):
    model_config = ConfigDict(extra="forbid")

    system_information: list[ReportedFact] = Field(description="Reported Windows version or relevant hardware.")
    symptoms: list[ReportedFact] = Field(description="Specific behavior or an error reported by the user.")
    recent_changes: list[ReportedFact] = Field(description="Reported changes around the time the problem began.")
    attempted_steps: list[ReportedFact] = Field(description="Actions the user reports already taking.")
    reported_results: list[ReportedFact] = Field(description="What the user reports happened after an action.")


class PossibleCause(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hypothesis: str
    evidence: str


class GuidedStep(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    title: str
    instructions: str
    expected: str = Field(description="What to look for or what should happen, without promising a fix.")
    safety: str | None = Field(description="Necessary warnings, prerequisites, or a safer alternative, or null.")


class StepOutcome(StrEnum):
    SOLVED = "Problem solved"
    STILL_A_PROBLEM = "Still having the problem"
    UNABLE = "Unable to complete this step"


@dataclass(frozen=True)
class StepFeedback:
    title: str
    instructions: str
    outcome: StepOutcome
    details: str


class DiagnosticReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reply: str = Field(
        description="Text for the user. An available diagnostic proposal belongs in a function call, not in this text."
    )
    detected_category: Category | None
    stage: Stage
    new_facts: FactUpdates
    possible_causes: list[PossibleCause]
    unresolved_questions: list[str]
    citation_ids: list[str] = Field(description="IDs of supplied references actually used to support this reply.")
    step: GuidedStep | None = Field(
        description="One action the user can perform or null. Leave null for an app diagnostic proposal."
    )
    diagnostic_to_offer: str | None = Field(
        description=(
            "If your next action should obtain a new measurement with an offered tool and you are returning JSON, "
            "give the exact function name. Use null for questions, manual steps, and result interpretation."
        )
    )
    session_outcome: Literal[SessionOutcome.UNRESOLVED, SessionOutcome.ESCALATE] | None = Field(
        description=(
            "Null for a question about a measurement, even when the question has been fully answered. "
            "Use Problem unresolved only when the user wants to end unresolved; recommend professional "
            "assistance when escalation is warranted."
        )
    )
    escalation_reason: str | None = Field(
        description="Why professional assistance may help, grounded in this session, or null."
    )

    @model_validator(mode="before")
    @classmethod
    def normalize_reply_fields(cls, data):
        """Keep usable guidance when a reply omits optional content."""
        if not isinstance(data, dict):
            return data
        ids = data.get("citation_ids")
        return {
            **data,
            "citation_ids": [item for item in ids if isinstance(item, str)] if isinstance(ids, list) else [],
            "diagnostic_to_offer": data.get("diagnostic_to_offer"),
            "session_outcome": data.get("session_outcome"),
            "escalation_reason": data.get("escalation_reason"),
        }


@dataclass
class DiagnosticMemory:
    original_problem: str | None = None
    detected_category: Category | None = None
    stage: Stage = Stage.IDENTIFY
    facts: dict[FactKind, list[str]] = field(default_factory=dict)
    possible_causes: list[str] = field(default_factory=list)
    unresolved_questions: list[str] = field(default_factory=list)
    step_history: list[StepFeedback] = field(default_factory=list)
    diagnostic_results: list[DiagnosticRecord] = field(default_factory=list)
    declined_diagnostics: list[str] = field(default_factory=list)
    outcome: SessionOutcome = SessionOutcome.IN_PROGRESS
    resolution_note: str | None = None
    escalation_reason: str | None = None

    def confirm_resolution(self, note: str = "") -> None:
        """Record the result of an explicit user action."""
        self.outcome = SessionOutcome.RESOLVED
        self.stage = Stage.RESOLVE
        self.resolution_note = note.strip() or "User confirmed the problem was resolved."
        self.escalation_reason = None

    def mark_unresolved(self) -> None:
        self.outcome = SessionOutcome.UNRESOLVED
        self.stage = Stage.RESOLVE
        self.resolution_note = None
        self.escalation_reason = None

    def reopen(self) -> None:
        self.outcome = SessionOutcome.IN_PROGRESS
        if self.stage == Stage.RESOLVE:
            self.stage = Stage.GATHER if self.original_problem else Stage.IDENTIFY
        self.resolution_note = None
        self.escalation_reason = None

    def apply(self, reply: DiagnosticReply, user_reports: list[str]) -> None:
        """Apply one valid turn, keeping reported details until an explicit correction."""

        # Look up symptoms/results in assertions, so dropping the '?' from a
        # proposed excerpt cannot turn a question into a user observation.
        assertions = [
            sentence for report in user_reports
            for sentence in re.split(
                r"(?<=[.!?])\s+|[\r\n]+|[,;]\s*(?=(?:can|could|should|is|are|what|which|when|why|how|does|did)\b)",
                report, flags=re.I,
            )
            if "?" not in sentence and not re.match(
                r"\s*(?:what|why|how|when (?:is|did)|which|(?:is|are|can|could|does|did|should) "
                r"(?:my|the|it|this|you|I))\b", sentence, re.I,
            )
        ]

        self.detected_category = reply.detected_category
        self.stage = reply.stage
        if self.outcome != SessionOutcome.RESOLVED:
            reason = (reply.escalation_reason or "").strip()
            if reply.session_outcome == SessionOutcome.ESCALATE and reason:
                self.outcome = SessionOutcome.ESCALATE
                self.escalation_reason = reason
            elif self.outcome != SessionOutcome.ESCALATE and (
                reply.session_outcome is not None or reply.stage == Stage.RESOLVE
            ):
                self.mark_unresolved()
        if self.outcome != SessionOutcome.IN_PROGRESS:
            self.stage = Stage.RESOLVE
        for kind in FACT_LABELS:
            for fact in getattr(reply.new_facts, kind):
                reports = assertions if kind in ("symptoms", "reported_results") else user_reports
                quote = supported_excerpt(fact.quote, reports)
                if quote is None:
                    continue
                notes = self.facts.setdefault(kind, [])
                if fact.replaces is not None and fact.replaces in notes and fact.replaces != quote:
                    notes.remove(fact.replaces)
                if quote not in notes:
                    notes.append(quote)

        self.possible_causes = list(dict.fromkeys(
            cause.hypothesis.strip()
            for cause in reply.possible_causes
            if cause.hypothesis.strip() and supported_excerpt(cause.evidence, user_reports) is not None
        ))
        self.unresolved_questions = list(dict.fromkeys(
            question.strip() for question in reply.unresolved_questions if question.strip()
        ))


def supported_excerpt(value: str, reports: Sequence[str]) -> str | None:
    """Accept verbatim user text, allowing one matching pair of quotation marks around it."""
    quote = value.strip()
    if quote and any(quote in report for report in reports):
        return quote
    pairs = {'"': '"', "'": "'", "“": "”", "‘": "’"}
    if len(quote) >= 3 and pairs.get(quote[0]) == quote[-1]:
        inner = quote[1:-1]
        if inner.strip() and any(inner in report for report in reports):
            return inner
    return None
