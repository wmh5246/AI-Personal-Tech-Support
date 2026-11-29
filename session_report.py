"""Build a plain-text report from the evidence already collected in a session."""

import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal

from diagnostic_registry import DIAGNOSTIC_TOOLS, DiagnosticRecord, format_diagnostic_value
from diagnostic_state import Category, DiagnosticMemory, FACT_LABELS, GuidedStep, SessionOutcome, StepOutcome
from knowledge_base import KnowledgeBaseError, KnowledgeDocument, load_knowledge_base, resolve_citations
from privacy import redact_secrets
from troubleshooting import CATEGORY_LABELS


PERSONAL_IDENTIFIERS = re.compile(
    r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"
    r"|\b[A-Z]:[\\/]Users[\\/][^\\/\r\n]+"
    r"|\b(?:[0-9A-F]{2}[:-]){5}[0-9A-F]{2}\b|\b(?:\d{1,3}\.){3}\d{1,3}\b",
    re.IGNORECASE,
)


def _one_line(value: str) -> str:
    """Keep untrusted text within the report section that labels it."""
    return " ".join("".join(character if character.isprintable() else " " for character in value).split())


def _cited_documents(messages: Sequence[Mapping[str, object]], mode: str) -> tuple[KnowledgeDocument, ...]:
    ids = [
        document.id
        for message in messages
        if message.get("role") == "assistant" and message.get("mode") == mode
        for document in message.get("citations", ())
        if isinstance(document, KnowledgeDocument)
    ]
    if not ids:
        return ()
    try:
        return resolve_citations(ids, load_knowledge_base().documents)
    except KnowledgeBaseError:
        return ()


def get_escalation_advice(messages: Sequence[Mapping[str, object]], mode: str) -> tuple[str, ...]:
    """Return the recorded guidance from the turn that recommended professional help."""
    for message in reversed(messages):
        if message.get("mode") != mode:
            continue
        if message.get("role") == "safety":
            return (str(message["text"]),)
        if mode != "live" or message.get("role") != "assistant" or message.get("escalation") is not True:
            continue
        advice = []
        text = message.get("text")
        if isinstance(text, str) and text.strip():
            advice.append(text.strip())
        step = message.get("step")
        if isinstance(step, GuidedStep):
            advice.extend(part for part in (step.instructions, step.safety) if part and part.strip())
        return tuple(dict.fromkeys(advice))
    return ()


def _add_measurement(lines: list[str], record: DiagnosticRecord) -> None:
    tool = DIAGNOSTIC_TOOLS.get(record.tool_name)
    result = record.result
    if tool is None or result.status not in ("success", "partial"):
        return
    measurements = result.measurements
    if set(measurements) != {field.key for field in tool.display_fields}:
        return
    if not tool.validate_measurements(measurements, result.status):
        return
    origin = "Historical measurement" if record.historical else "Collected measurement"
    status = "Partial result" if result.status == "partial" else "Complete"
    lines.append(f"- {tool.title} · {origin} · {_one_line(result.collected_at)} · {status}")
    for field in tool.display_fields:
        value = measurements[field.key]
        if field.unit == "adapters":
            lines.append(f"  - {field.label} · {len(value)} reported")
            for adapter in value:
                speed = adapter["link_speed_mbps"]
                speed_text = f"{speed:,} Mbps" if speed is not None else "Link speed unavailable"
                lines.append(f'    - {adapter["adapter_type"]} · {adapter["operational_status"]} · {speed_text}')
        else:
            lines.append(f"  - {field.label} · {format_diagnostic_value(value, field.unit)}")


def build_session_report(
    title: str,
    mode: Literal["live", "preview"],
    category: Category | None,
    memory: DiagnosticMemory,
    messages: Sequence[Mapping[str, object]],
    *,
    secrets: Iterable[str] = (),
    generated_at: datetime | None = None,
) -> str:
    """Export the current session's facts and observations without replaying its transcript."""
    report_time = (generated_at or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds")
    category = category or memory.detected_category
    mode_label = "Simulated preview · Example guidance" if mode == "preview" else "Live troubleshooting"
    heading = "AI Personal Tech Support · Diagnostic session report"
    lines = [
        heading,
        "=" * len(heading),
        "",
        f"Session · {_one_line(title)}",
        f"Generated · {report_time}",
        f"Mode · {mode_label}",
        f"Category · {CATEGORY_LABELS.get(category, 'None selected')}",
        f"Status · {memory.outcome.value}",
        f"Diagnostic stage · {memory.stage.value}",
    ]

    def section(heading: str, values: Iterable[str]) -> None:
        items = [clean for value in values if (clean := _one_line(value))]
        lines.extend(("", heading))
        lines.extend([f"- {item}" for item in items] or ["- None recorded."])

    section("Original problem (user report)", (memory.original_problem or "",))
    if memory.outcome == SessionOutcome.RESOLVED and memory.resolution_note:
        section("Resolution confirmed by the user", (memory.resolution_note,))
    if memory.outcome == SessionOutcome.ESCALATE and memory.escalation_reason:
        origin = "built-in safety guidance" if any(
            m.get("role") == "safety" and m.get("mode") == mode for m in messages
        ) else "AI recommendation"
        section(f"Escalation guidance ({origin})", (memory.escalation_reason,))
        advice = get_escalation_advice(messages, mode)
        if advice:
            section(f"Advice from the escalation reply ({origin})", advice)
        lines.extend(("", "If you contact a technician, share the relevant symptoms, dated readings, steps tried, and outcomes below."))

    for key in ("symptoms", "system_information", "recent_changes"):
        section(f"User reports · {FACT_LABELS[key]}", memory.facts.get(key, ()))
    lines.extend(("", "Measured diagnostic results"))
    before = len(lines)
    if mode == "live":
        for record in memory.diagnostic_results:
            _add_measurement(lines, record)
    if len(lines) == before:
        lines.append("- None recorded.")

    attempts = list(memory.facts.get("attempted_steps", ()))
    attempts.extend(
        f"{feedback.title} · {feedback.instructions}"
        for feedback in memory.step_history
        if feedback.outcome in (StepOutcome.SOLVED, StepOutcome.STILL_A_PROBLEM)
    )
    section("Troubleshooting steps reported as attempted", dict.fromkeys(attempts))
    outcomes = list(memory.facts.get("reported_results", ()))
    for feedback in memory.step_history:
        details = f" · {feedback.details}" if feedback.details else ""
        outcomes.append(f"{feedback.title} · {feedback.outcome.value}{details}")
    section("User-reported outcomes", dict.fromkeys(outcomes))
    section("Possible causes (AI hypotheses)", memory.possible_causes)
    section("Unresolved questions", memory.unresolved_questions)

    lines.extend(("", "Cited documentation"))
    citations = _cited_documents(messages, mode)
    if citations:
        for number, document in enumerate(citations, start=1):
            lines.append(f"{number}. {document.source_title} · {document.source_organization}")
            lines.append(f"   {document.source_url}")
    else:
        lines.append("- None recorded.")
    lines.extend(("", "Review this report for personal information before sharing it."))

    report = redact_secrets("\n".join(lines) + "\n", secrets)
    # The source URLs above come from the bundled knowledge base. Personal matches
    # apply to report text, so avoid replacing version-like numbers in those links.
    return "\n".join(
        line if line.startswith("   https://") else PERSONAL_IDENTIFIERS.sub("[redacted personal information]", line)
        for line in report.split("\n")
    )
