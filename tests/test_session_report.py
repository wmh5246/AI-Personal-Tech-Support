"""Verify report provenance, redaction, and outcome tracking without API calls."""

import unittest
from datetime import UTC, datetime

from pydantic import ValidationError

from diagnostic_registry import DiagnosticRecord, DiagnosticResult
from diagnostic_state import (
    FACT_LABELS,
    DiagnosticMemory,
    DiagnosticReply,
    FactUpdates,
    SessionOutcome,
    Stage,
    StepFeedback,
    StepOutcome,
)
from diagnostic_tools import BYTES_PER_GIB
from knowledge_base import load_knowledge_base
from session_report import build_session_report


COLLECTED_AT = "2026-01-01T09:00:00+00:00"
GENERATED_AT = datetime(2026, 1, 2, 12, tzinfo=UTC)


class SessionOutcomeTests(unittest.TestCase):
    @staticmethod
    def reply(**changes) -> DiagnosticReply:
        return DiagnosticReply(**({
            "reply": "We can still ask a technician to inspect the laptop.",
            "detected_category": "general",
            "stage": Stage.RESOLVE,
            "new_facts": FactUpdates(**{kind: [] for kind in FACT_LABELS}),
            "possible_causes": [],
            "unresolved_questions": [],
            "citation_ids": [],
            "step": None,
        } | changes))

    def test_resolution_stage_alone_is_unresolved(self):
        memory = DiagnosticMemory()
        memory.apply(self.reply(), [])
        self.assertEqual(memory.outcome, SessionOutcome.UNRESOLVED)
        self.assertIsNone(memory.resolution_note)

    def test_escalation_requires_a_reason_and_cannot_replace_confirmed_resolution(self):
        memory = DiagnosticMemory(original_problem="My laptop shuts down.")
        memory.apply(self.reply(session_outcome=SessionOutcome.ESCALATE), [])
        self.assertEqual(memory.outcome, SessionOutcome.UNRESOLVED)

        guidance = self.reply(
            session_outcome=SessionOutcome.ESCALATE,
            escalation_reason="Persistent power loss warrants a hardware inspection.",
        )
        memory.apply(guidance, [])
        self.assertEqual(memory.outcome, SessionOutcome.ESCALATE)
        self.assertEqual(memory.escalation_reason, guidance.escalation_reason)

        memory.confirm_resolution("I confirmed the laptop stays on.")
        memory.apply(guidance, [])
        self.assertEqual(memory.outcome, SessionOutcome.RESOLVED)
        self.assertEqual(memory.resolution_note, "I confirmed the laptop stays on.")
        self.assertIsNone(memory.escalation_reason)

        memory.reopen()
        self.assertEqual(memory.outcome, SessionOutcome.IN_PROGRESS)
        self.assertEqual(memory.stage, Stage.GATHER)
        self.assertIsNone(memory.resolution_note)

    def test_model_cannot_set_confirmed_resolution(self):
        with self.assertRaises(ValidationError):
            self.reply(session_outcome=SessionOutcome.RESOLVED)


class SessionReportTests(unittest.TestCase):
    @staticmethod
    def disk_record(historical: bool = False) -> DiagnosticRecord:
        return DiagnosticRecord("check_disk_space", DiagnosticResult("success", COLLECTED_AT, None, {
            "drive": "C:",
            "total_bytes": 8 * BYTES_PER_GIB,
            "used_bytes": 6 * BYTES_PER_GIB,
            "available_bytes": 2 * BYTES_PER_GIB,
            "used_percent": 75.0,
        }), historical=historical)

    def test_report_distinguishes_evidence_and_keeps_original_citation_urls(self):
        memory = DiagnosticMemory(
            original_problem="A game freezes after startup.",
            detected_category="gaming",
            stage=Stage.RESOLVE,
            facts={
                "symptoms": ["The screen freezes for five seconds."],
                "system_information": ["I have Windows 11."],
                "attempted_steps": ["I restarted Windows."],
                "reported_results": ["It froze again after restart."],
            },
            possible_causes=["Low free space could be contributing."],
            unresolved_questions=["Does a second game also freeze?"],
            step_history=[
                StepFeedback("Close the game", "Quit and relaunch it.", StepOutcome.STILL_A_PROBLEM, "It froze again."),
                StepFeedback("Check updates", "Open updates.", StepOutcome.UNABLE, "The page did not open."),
            ],
            diagnostic_results=[self.disk_record(historical=True)],
            outcome=SessionOutcome.ESCALATE,
            escalation_reason="Repeated freezes after safe troubleshooting may need a technician.",
        )
        original_source = load_knowledge_base().documents[0]
        fake_source = original_source.model_copy(update={"source_url": "https://untrusted.invalid/data"})
        report = build_session_report(
            "Game freezes", "live", None, memory,
            [{"role": "assistant", "mode": "live", "citations": (fake_source, fake_source)}],
            generated_at=GENERATED_AT,
        )
        for expected in (
            "Generated · 2026-01-02T12:00:00+00:00",
            "The screen freezes for five seconds.",
            "I have Windows 11.",
            "Measured diagnostic results",
            f"Historical measurement · {COLLECTED_AT}",
            "Available storage · 2.00 GiB",
            "Troubleshooting steps reported as attempted",
            "I restarted Windows.",
            "Close the game · Quit and relaunch it.",
            "Unable to complete this step · The page did not open.",
            "Possible causes (AI hypotheses)",
            "Low free space could be contributing.",
            "Does a second game also freeze?",
            "Escalation guidance (AI recommendation)",
            "Repeated freezes after safe troubleshooting may need a technician.",
            "If you contact a technician",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, report)
        self.assertNotIn("Check updates · Open updates.", report)
        self.assertNotIn("untrusted.invalid", report)
        self.assertEqual(report.count(original_source.source_url), 1)
        self.assertNotIn("Resolution confirmed by the user", report)

    def test_preview_report_omits_measurements_and_scrubs_private_text(self):
        key = "ui-entered-test-credential"
        recognized_pattern = "sk-proj-" + "A" * 25
        memory = DiagnosticMemory(
            original_problem=f"Update fails for person@example.com at 192.0.2.10. {recognized_pattern}",
            diagnostic_results=[self.disk_record()],
        )
        memory.confirm_resolution("User confirmed the problem was fixed.")
        report = build_session_report(
            f"Windows update {key}", "preview", None, memory, [], secrets=(key,),
        )
        self.assertIn("Simulated preview · Example guidance", report)
        self.assertIn("Measured diagnostic results\n- None recorded.", report)
        self.assertIn("Resolution confirmed by the user", report)
        self.assertIn("User confirmed the problem was fixed.", report)
        self.assertIn("[redacted credential]", report)
        self.assertNotIn(key, report)
        self.assertNotIn(recognized_pattern, report)
        self.assertNotIn("person@example.com", report)
        self.assertNotIn("192.0.2.10", report)
