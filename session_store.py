"""Validate troubleshooting snapshots and store them locally in SQLite."""

import os
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, ValidationError, model_validator

from diagnostic_registry import DIAGNOSTIC_TOOLS, SAFE_ERRORS, DiagnosticRecord, DiagnosticResult
from diagnostic_state import Category, DiagnosticMemory, FactKind, GuidedStep, SessionOutcome, Stage, StepFeedback, StepOutcome
from knowledge_base import KnowledgeBaseError, load_knowledge_base
from privacy import redact_secrets


SCHEMA_VERSION = 1
MAX_TITLE_LENGTH = 80
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
SessionMode = Literal["live", "preview"]
SavedText = Annotated[StrictStr, Field(max_length=24_000)]
CitationId = Annotated[StrictStr, Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")]
DiagnosticStatus = Literal["finished", "declined", "cancelled"]


class SessionStoreError(Exception):
    """A safe message for a local history error."""


class SessionConflictError(SessionStoreError):
    """The saved conversation changed since the active tab last read it."""


class _StoredData(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _StoredFeedback(_StoredData):
    title: SavedText
    instructions: SavedText
    outcome: StepOutcome
    details: SavedText

    def restore(self) -> StepFeedback:
        return StepFeedback(self.title, self.instructions, self.outcome, self.details)


class _StoredResult(_StoredData):
    status: Literal["success", "partial", "error"]
    collected_at: StrictStr
    error: SavedText | None
    measurements: dict[str, object]

    @model_validator(mode="after")
    def keep_safe_error(self):
        if self.status == "success":
            self.error = None
        elif self.error not in SAFE_ERRORS:
            self.error = (
                "This diagnostic could not complete."
                if self.status == "error"
                else "Some measurements were unavailable."
            )
        return self

    def restore(self, tool_name: str) -> DiagnosticResult:
        tool = DIAGNOSTIC_TOOLS.get(tool_name)
        if tool is None or not _is_utc_timestamp(self.collected_at):
            raise ValueError("Invalid stored measurement.")
        if self.status == "error":
            if self.measurements:
                raise ValueError("A failed measurement has no stored readings.")
            return DiagnosticResult("error", self.collected_at, self.error, {})

        expected_fields = {field.key for field in tool.display_fields}
        if self.measurements.keys() != expected_fields:
            raise ValueError("Invalid stored measurement fields.")
        measurements = {
            key: tuple(value) if isinstance(value, list) else value for key, value in self.measurements.items()
        }
        if not tool.validate_measurements(measurements, self.status):
            raise ValueError("Invalid stored measurement values.")
        return DiagnosticResult(self.status, self.collected_at, self.error, measurements)


class _StoredMessage(_StoredData):
    role: Literal["user", "assistant", "diagnostic", "safety"]
    text: SavedText
    citation_ids: list[CitationId] = Field(default_factory=list)
    step: GuidedStep | None = None
    feedback: _StoredFeedback | None = None
    escalation: StrictBool = False
    diagnostic_status: DiagnosticStatus | None = None
    diagnostic_tool: StrictStr | None = None
    diagnostic_result: _StoredResult | None = None

    @model_validator(mode="after")
    def validate_shape(self):
        if self.escalation and self.role != "assistant":
            raise ValueError("Escalation guidance must be an assistant reply.")
        if self.role == "diagnostic":
            if (
                self.text or self.citation_ids or self.step is not None or self.feedback is not None
                or self.diagnostic_tool not in DIAGNOSTIC_TOOLS or self.diagnostic_status is None
                or (self.diagnostic_status == "finished") != (self.diagnostic_result is not None)
            ):
                raise ValueError("Invalid diagnostic card.")
            if self.diagnostic_result is not None:
                self.diagnostic_result.restore(self.diagnostic_tool)
        elif (
            self.diagnostic_status is not None or self.diagnostic_tool is not None or self.diagnostic_result is not None
            or (self.role in ("user", "safety") and (self.citation_ids or self.step is not None))
            or (self.role == "safety" and self.feedback is not None)
            or (self.role == "assistant" and self.feedback is not None and self.step is None)
        ):
            raise ValueError("Invalid conversation message.")
        return self


class _StoredMemory(_StoredData):
    original_problem: SavedText | None
    detected_category: Category | None
    stage: Stage
    facts: dict[FactKind, list[SavedText]]
    possible_causes: list[SavedText]
    unresolved_questions: list[SavedText]
    step_history: list[_StoredFeedback]
    declined_diagnostics: list[StrictStr]
    outcome: SessionOutcome
    resolution_note: SavedText | None
    escalation_reason: SavedText | None


class SessionSnapshot(_StoredData):
    version: Literal[1] = SCHEMA_VERSION
    mode: SessionMode
    manual_category: Category | None
    messages: list[_StoredMessage]
    notes: _StoredMemory

    def restore(self, secrets: Iterable[str] = ()) -> tuple[list[dict], DiagnosticMemory]:
        """Build a conversation with historical cards and no executable session state."""
        try:
            clean = self.model_validate(_redact_data(self.model_dump(mode="json"), tuple(secrets)))
        except (ValidationError, ValueError, TypeError, OverflowError):
            raise SessionStoreError("This saved session contains invalid data.") from None
        try:
            references = {doc.id: doc for doc in load_knowledge_base().documents}
        except KnowledgeBaseError:
            references = {}

        messages = []
        results = []
        for entry in clean.messages:
            message = {"role": entry.role, "mode": clean.mode, "text": entry.text}
            if entry.citation_ids:
                message["citations"] = tuple(
                    references[entry_id] for entry_id in dict.fromkeys(entry.citation_ids) if entry_id in references
                )
            if entry.step is not None:
                message["step"] = entry.step
            if entry.feedback is not None:
                message["feedback"] = entry.feedback.restore()
            if entry.escalation:
                message["escalation"] = True
            if entry.role == "diagnostic":
                message["diagnostic_status"] = entry.diagnostic_status
                message["diagnostic_tool"] = entry.diagnostic_tool
                if entry.diagnostic_result is not None:
                    result = entry.diagnostic_result.restore(entry.diagnostic_tool)
                    message["diagnostic_result"] = result
                    message["historical"] = True
                    if result.status in ("success", "partial"):
                        results.append(DiagnosticRecord(entry.diagnostic_tool, result, historical=True))
            messages.append(message)

        notes = clean.notes
        memory = DiagnosticMemory(
            original_problem=notes.original_problem,
            detected_category=notes.detected_category,
            stage=notes.stage,
            facts=notes.facts,
            possible_causes=notes.possible_causes,
            unresolved_questions=notes.unresolved_questions,
            step_history=[item.restore() for item in notes.step_history],
            diagnostic_results=results,
            declined_diagnostics=[name for name in notes.declined_diagnostics if name in DIAGNOSTIC_TOOLS],
            outcome=notes.outcome,
            resolution_note=notes.resolution_note,
            escalation_reason=notes.escalation_reason,
        )
        return messages, memory

    @model_validator(mode="after")
    def validate_preview(self):
        if self.mode == "preview" and any(
            message.role == "diagnostic" or message.citation_ids or message.escalation for message in self.messages
        ):
            raise ValueError("Preview sessions have no live measurements, sources, or escalation advice.")
        return self


def _is_utc_timestamp(value: str) -> bool:
    try:
        return datetime.fromisoformat(value).utcoffset() == timedelta(0)
    except (ValueError, TypeError):
        return False


def _redact_data(value, secrets: tuple[str, ...]):
    if isinstance(value, str):
        return redact_secrets(value, secrets)
    if isinstance(value, dict):
        return {key: _redact_data(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_data(item, secrets) for item in value]
    return value


def _capture_message(message: Mapping[str, object]) -> dict:
    role = message["role"]
    data = {"role": role, "text": message["text"]}
    if role == "diagnostic":
        status = message["diagnostic_status"]
        data["diagnostic_status"] = "cancelled" if status == "pending" else status
        data["diagnostic_tool"] = message["diagnostic_tool"]
        if status == "finished":
            result = message["diagnostic_result"]
            data["diagnostic_result"] = {
                "status": result.status,
                "collected_at": result.collected_at,
                "error": result.error,
                "measurements": result.measurements if result.status != "error" else {},
            }
    else:
        data["citation_ids"] = [doc.id for doc in message.get("citations", ())]
        if "step" in message:
            data["step"] = message["step"].model_dump()
        if "feedback" in message:
            data["feedback"] = asdict(message["feedback"])
        if role == "assistant" and message.get("escalation") is True:
            data["escalation"] = True
    return data


def capture_session(
    mode: SessionMode,
    manual_category: Category | None,
    memory: DiagnosticMemory,
    messages: Sequence[Mapping[str, object]],
    secrets: Iterable[str] = (),
) -> SessionSnapshot:
    """Copy only user-facing state for the chosen mode into a versioned snapshot."""
    try:
        data = {
            "mode": mode,
            "manual_category": manual_category,
            "messages": [_capture_message(message) for message in messages if message["mode"] == mode],
            "notes": {
                "original_problem": memory.original_problem,
                "detected_category": memory.detected_category,
                "stage": memory.stage,
                "facts": memory.facts,
                "possible_causes": memory.possible_causes,
                "unresolved_questions": memory.unresolved_questions,
                "step_history": [asdict(item) for item in memory.step_history],
                "declined_diagnostics": memory.declined_diagnostics,
                "outcome": memory.outcome,
                "resolution_note": memory.resolution_note,
                "escalation_reason": memory.escalation_reason,
            },
        }
        return SessionSnapshot.model_validate(_redact_data(data, tuple(secrets)))
    except (KeyError, AttributeError, ValidationError, ValueError, TypeError, OverflowError):
        raise SessionStoreError("This session could not be prepared for local history.") from None


def title_from_problem(
    problem: str | None, secrets: Iterable[str] = (), *, max_length: int = MAX_TITLE_LENGTH,
) -> str:
    """Use a readable first line for an automatic title or compact history label."""
    redacted = redact_secrets(problem or "", secrets)
    first_line = next((line for line in redacted.splitlines() if line.strip()), "")
    title = " ".join(first_line.split()) or "Troubleshooting session"
    if len(title) <= max_length:
        return title
    prefix = title[:max_length - 1]
    if title[max_length - 1] != " ":
        prefix = prefix.rpartition(" ")[0] or prefix
    return f"{prefix.rstrip()}…"


def default_db_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    base = Path(local_app_data)
    if not local_app_data or not base.is_absolute():
        base = Path.home() / "AppData" / "Local"
    return base / "AI Personal Tech Support" / "sessions.sqlite3"


@dataclass(frozen=True)
class SessionSummary:
    session_id: str
    title: str
    mode: SessionMode
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class SavedSession:
    summary: SessionSummary
    snapshot: SessionSnapshot


class SessionStore:
    """Open a short-lived SQLite connection for each local history operation."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else default_db_path()

    @contextmanager
    def _connection(self, *, write: bool = False, create: bool = False):
        connection = None
        try:
            exists = self.path.exists()
            if not exists and not create:
                yield None
                return
            if create:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            mode = "rwc" if create else "rw" if write else "ro"
            connection = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode={mode}", uri=True, timeout=2)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA trusted_schema = OFF")
            with connection:
                if write:
                    connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                empty_schema = version == 0 and create and not connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
                if empty_schema:
                    connection.execute("""
                        CREATE TABLE IF NOT EXISTS sessions (
                            session_id TEXT PRIMARY KEY,
                            title TEXT NOT NULL,
                            mode TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL,
                            snapshot TEXT NOT NULL
                        )
                    """)
                    connection.execute("PRAGMA user_version = 1")
                elif version != SCHEMA_VERSION:
                    raise SessionStoreError("The local history database uses an unsupported format.")
                yield connection
        except (OSError, sqlite3.Error, ValueError):
            raise SessionStoreError("Local history is unavailable. Your current chat is still available.") from None
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _summary(row: sqlite3.Row) -> SessionSummary:
        session_id, title, mode, created_at, updated_at = (
            row["session_id"], row["title"], row["mode"], row["created_at"], row["updated_at"]
        )
        if (
            not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id)
            or type(title) is not str or mode not in ("preview", "live")
            or not _is_utc_timestamp(created_at) or not _is_utc_timestamp(updated_at)
        ):
            raise SessionStoreError("The saved session information is invalid.")
        return SessionSummary(session_id, title_from_problem(title), mode, created_at, updated_at)

    def list(self) -> list[SessionSummary]:
        with self._connection() as database:
            if database is None:
                return []
            rows = database.execute("""
                SELECT session_id, title, mode, created_at, updated_at FROM sessions
                ORDER BY updated_at DESC, session_id
            """)
            return [self._summary(row) for row in rows]

    def get(self, session_id: str) -> SavedSession | None:
        with self._connection() as database:
            if database is None:
                return None
            row = database.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            return None
        summary = self._summary(row)
        data = row["snapshot"]
        if type(data) is not str or len(data) > MAX_SNAPSHOT_BYTES:
            raise SessionStoreError("This saved session contains invalid data.")
        try:
            snapshot = SessionSnapshot.model_validate_json(data)
        except (ValidationError, TypeError, ValueError, OverflowError):
            raise SessionStoreError("This saved session is damaged or incompatible.") from None
        if snapshot.mode != summary.mode:
            raise SessionStoreError("This saved session contains invalid data.")
        return SavedSession(summary, snapshot)

    def save(
        self, session_id: str, title: str, snapshot: SessionSnapshot, secrets: Iterable[str] = (),
        *, require_existing: bool = False, expected_snapshot: str | None = None,
    ) -> SessionSummary | None:
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id):
            raise SessionStoreError("This session has an invalid identifier.")
        known_secrets = tuple(secrets)
        try:
            safe_snapshot = SessionSnapshot.model_validate(
                _redact_data(snapshot.model_dump(mode="json"), known_secrets)
            )
            data = safe_snapshot.model_dump_json()
            if len(data.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
                raise SessionStoreError("This session is too large to save.")
        except (ValidationError, ValueError, TypeError, OverflowError):
            raise SessionStoreError("This session could not be prepared for local history.") from None
        timestamp = datetime.now(UTC).isoformat()
        title = title_from_problem(title, known_secrets)
        with self._connection(write=True, create=not require_existing) as database:
            if database is None:
                return None
            if require_existing:
                # An open browser tab must not recreate a record deleted in another tab.
                previous = database.execute(
                    "SELECT snapshot FROM sessions WHERE session_id = ?", (session_id,),
                ).fetchone()
                if previous is None:
                    return None
                if expected_snapshot is not None and previous["snapshot"] not in (expected_snapshot, data):
                    # Older snapshots can omit fields that now have defaults. Compare
                    # their normalized content before treating a formatting change as a conflict.
                    try:
                        previous_snapshot = SessionSnapshot.model_validate_json(previous["snapshot"])
                    except (ValidationError, TypeError, ValueError, OverflowError):
                        raise SessionStoreError("This saved session is damaged or incompatible.") from None
                    if previous_snapshot.model_dump_json() != expected_snapshot:
                        raise SessionConflictError("Another window changed this saved conversation.")
                database.execute("""
                    UPDATE sessions SET updated_at = ?, snapshot = ?
                    WHERE session_id = ? AND mode = ? AND snapshot != ?
                """, (timestamp, data, session_id, safe_snapshot.mode, data))
            else:
                database.execute("""
                    INSERT INTO sessions (session_id, title, mode, created_at, updated_at, snapshot)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        updated_at = excluded.updated_at, snapshot = excluded.snapshot
                    WHERE sessions.mode = excluded.mode AND sessions.snapshot != excluded.snapshot
                """, (session_id, title, safe_snapshot.mode, timestamp, timestamp, data))
            row = database.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row is None:
                return None
            if row["mode"] != safe_snapshot.mode:
                raise SessionStoreError("The saved session uses a different reply mode.")
            return self._summary(row)

    def rename(self, session_id: str, title: str, secrets: Iterable[str] = ()) -> bool:
        with self._connection(write=True) as database:
            if database is None:
                return False
            result = database.execute(
                "UPDATE sessions SET title = ?, updated_at = ? WHERE session_id = ?",
                (title_from_problem(title, secrets), datetime.now(UTC).isoformat(), session_id),
            )
            return result.rowcount == 1

    def delete(self, session_id: str) -> bool:
        with self._connection(write=True) as database:
            if database is None:
                return False
            database.execute("PRAGMA secure_delete = ON")
            return database.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,)).rowcount == 1

    def clear(self) -> int:
        with self._connection(write=True) as database:
            if database is None:
                return 0
            database.execute("PRAGMA secure_delete = ON")
            return database.execute("DELETE FROM sessions").rowcount
