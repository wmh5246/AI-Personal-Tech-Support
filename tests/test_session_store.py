"""Exercise opt-in SQLite storage and recovery with temporary, synthetic data."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from diagnostic_registry import DiagnosticRecord, DiagnosticResult
from diagnostic_state import DiagnosticMemory, GuidedStep, SessionOutcome, Stage, StepFeedback, StepOutcome
from diagnostic_tools import BYTES_PER_GIB
from knowledge_base import load_knowledge_base
from privacy import redact_secrets
from session_report import build_session_report
from session_store import SessionSnapshot, SessionStore, SessionStoreError, capture_session, default_db_path, title_from_problem


class SessionStoreTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = folder / "local" / "sessions.sqlite3"
        self.store = SessionStore(self.path)

    def _preview(self):
        text = "My laptop is slow"
        return capture_session(
            "preview", None, DiagnosticMemory(original_problem=text),
            [{"role": "user", "mode": "preview", "text": text}],
        )

    def test_reading_or_deleting_absent_history_leaves_storage_uninitialized(self):
        self.assertEqual(self.store.list(), [])
        self.assertIsNone(self.store.get("missing"))
        self.assertFalse(self.store.rename("missing", "Name"))
        self.assertFalse(self.store.delete("missing"))
        self.assertEqual(self.store.clear(), 0)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.parent.exists())

    def test_default_database_uses_per_user_application_data(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.path.parent)}):
            self.assertEqual(default_db_path(), self.path.parent / "AI Personal Tech Support" / "sessions.sqlite3")
        self.assertFalse(self.path.parent.exists())

    def test_long_titles_keep_whole_words_and_mark_omissions(self):
        problem = "Laptop shuts down while gaming during a Windows update."
        self.assertEqual(title_from_problem(problem, max_length=26), "Laptop shuts down while…")
        self.assertEqual(title_from_problem(problem, max_length=24), "Laptop shuts down while…")
        self.assertEqual(title_from_problem("performancecounter", max_length=8), "perform…")
        self.assertEqual(title_from_problem("  My   manually chosen title "), "My manually chosen title")

    def test_sessions_survive_new_store_instances_and_crud_keeps_distinct_rows(self):
        snapshot = self._preview()
        first = self.store.save("first", "Original title", snapshot)
        self.assertEqual(first.mode, "preview")
        reopened = SessionStore(self.path)
        self.assertEqual(reopened.get("first").snapshot, snapshot)
        self.assertEqual(reopened.save("first", "Unused default title", snapshot), first)

        title = "Name'); DROP TABLE sessions; --"
        self.assertTrue(reopened.rename("first", title))
        renamed = self.store.get("first").summary
        self.assertEqual(renamed.created_at, first.created_at)
        self.assertEqual(renamed.title, title)
        self.assertIsNone(reopened.get("first' OR '1'='1"))

        second = reopened.save("second", "Second title", snapshot)
        self.assertEqual([item.session_id for item in self.store.list()], ["second", "first"])
        self.assertTrue(reopened.delete("first"))
        self.assertIsNone(self.store.get("first"))
        self.assertEqual(self.store.get("second").summary, second)
        self.assertEqual(reopened.clear(), 1)
        self.assertEqual(self.store.list(), [])

    def test_round_trip_restores_sources_guided_steps_and_timestamped_measurements(self):
        source = load_knowledge_base().documents[0]
        retired = source.model_copy(update={"id": "removed-doc", "source_url": "https://outside.example/source"})
        action = GuidedStep(title="Check free space", instructions="Open Storage", expected="See free space", safety=None)
        feedback = StepFeedback(action.title, action.instructions, StepOutcome.SOLVED, "It works now.")
        collected = "2026-01-01T12:00:00+00:00"
        measurement = DiagnosticResult("success", collected, None, {
            "drive": "C:", "total_bytes": 16 * BYTES_PER_GIB, "used_bytes": 12 * BYTES_PER_GIB,
            "available_bytes": 4 * BYTES_PER_GIB, "used_percent": 75.0,
        })
        memory = DiagnosticMemory(
            original_problem="Updates are stuck", detected_category="storage", stage=Stage.RESOLVE,
            facts={"symptoms": ["Updates are stuck"]}, step_history=[feedback],
            diagnostic_results=[DiagnosticRecord("check_disk_space", measurement)],
            outcome=SessionOutcome.RESOLVED, resolution_note="It works now.",
        )
        messages = [
            {"role": "user", "mode": "live", "text": "Updates are stuck"},
            {"role": "assistant", "mode": "live", "text": "Check free space", "step": action,
             "feedback": feedback, "citations": (source, retired)},
            {"role": "diagnostic", "mode": "live", "text": "", "diagnostic_status": "finished",
             "diagnostic_tool": "check_disk_space", "diagnostic_result": measurement},
            {"role": "diagnostic", "mode": "live", "text": "", "diagnostic_status": "pending",
             "diagnostic_tool": "check_system_resources", "consent_id": "internal-approval-marker",
             "request": {"reasoning": "internal-replay-marker"}},
            {"role": "user", "mode": "preview", "text": "An unrelated preview message"},
        ]
        snapshot = capture_session("live", "storage", memory, messages)
        self.store.save("live", "Updates are stuck", snapshot)
        loaded = SessionStore(self.path).get("live")
        restored, notes = loaded.snapshot.restore()

        self.assertEqual(loaded.snapshot.manual_category, "storage")
        self.assertEqual(restored[1]["citations"], (source,))
        self.assertEqual(restored[1]["step"], action)
        self.assertEqual(restored[1]["feedback"], feedback)
        self.assertTrue(restored[2]["historical"])
        self.assertEqual(restored[2]["diagnostic_result"], measurement)
        self.assertEqual(notes.diagnostic_results, [DiagnosticRecord("check_disk_space", measurement, historical=True)])
        self.assertEqual(notes.step_history, [feedback])
        self.assertEqual(notes.outcome, SessionOutcome.RESOLVED)
        self.assertEqual(notes.resolution_note, "It works now.")
        self.assertEqual(restored[3]["diagnostic_status"], "cancelled")
        self.assertNotIn("diagnostic_result", restored[3])
        persisted = loaded.snapshot.model_dump_json()
        for excluded in ("internal-approval-marker", "internal-replay-marker", "An unrelated preview message",
                         "https://outside.example/source"):
            self.assertNotIn(excluded, persisted)

    def test_storage_redacts_known_keys_and_credential_patterns_from_visible_text(self):
        known = "synthetic-private-value-for-key-tests"
        patterned = "sk-" + "A" * 24
        text = f"Connection failed with {known} and {patterned}"
        memory = DiagnosticMemory(original_problem=text, possible_causes=[text])
        snapshot = capture_session("live", None, memory, [{"role": "user", "mode": "live", "text": text}], (known,))
        summary = self.store.save("redacted", text, snapshot, (known,))
        loaded = self.store.get("redacted").snapshot
        with closing(sqlite3.connect(self.path)) as database:
            title, payload = database.execute("SELECT title, snapshot FROM sessions").fetchone()
        for content in (title, payload, summary.title, title_from_problem(text, (known,))):
            self.assertNotIn(known, content)
            self.assertNotIn(patterned, content)
        messages, restored = loaded.restore()
        self.assertIn("[redacted credential]", messages[0]["text"])
        self.assertIn("[redacted credential]", restored.possible_causes[0])

    def test_escalation_marker_survives_storage_for_the_marked_assistant_reply(self):
        memory = DiagnosticMemory(outcome=SessionOutcome.ESCALATE, escalation_reason="Reported hardware risk.")
        messages = [
            {"role": "user", "mode": "live", "text": "There is a burning smell."},
            {"role": "assistant", "mode": "live", "text": "Stop using the laptop.", "escalation": True},
            {"role": "assistant", "mode": "live", "text": "Ask the repair shop for a written estimate."},
        ]
        snapshot = capture_session("live", None, memory, messages)
        self.store.save("escalation", "Laptop inspection", snapshot)
        saved = self.store.get("escalation").snapshot
        restored, _ = saved.restore()
        self.assertEqual(restored, messages)

        old_payload = saved.model_dump(mode="json")
        for message in old_payload["messages"]:
            del message["escalation"]
        legacy, _ = SessionSnapshot.model_validate(old_payload).restore()
        self.assertTrue(all("escalation" not in message for message in legacy))

    def test_network_payload_is_validated_and_failed_diagnostics_keep_only_safe_errors(self):
        collected = "2026-01-01T12:00:00+00:00"
        adapter = {"adapter_type": "Wi-Fi", "operational_status": "Up", "link_speed_mbps": 300}
        successful = DiagnosticResult("success", collected, None, {
            "active_adapters_detected": True, "external_connectivity": "not_tested", "adapters": (adapter,),
        })
        failed = DiagnosticResult("error", collected, "private exception context", {"internal": "private input"})
        messages = [
            {"role": "diagnostic", "mode": "live", "text": "", "diagnostic_status": "finished",
             "diagnostic_tool": "check_network_status", "diagnostic_result": result}
            for result in (successful, failed)
        ]
        snapshot = capture_session("live", "internet", DiagnosticMemory(original_problem="Wi-Fi drops"), messages)
        self.store.save("network", "Wi-Fi drops", snapshot)
        saved = self.store.get("network").snapshot
        restored, memory = saved.restore()
        self.assertEqual(restored[0]["diagnostic_result"], successful)
        self.assertEqual(restored[1]["diagnostic_result"].error, "This diagnostic could not complete.")
        self.assertEqual(restored[1]["diagnostic_result"].measurements, {})
        self.assertEqual(len(memory.diagnostic_results), 1)
        self.assertNotIn("private", saved.model_dump_json())

        edited = saved.model_dump(mode="json")
        edited["messages"][0]["diagnostic_result"]["measurements"]["adapters"][0]["adapter_type"] = "Private device name"
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute("UPDATE sessions SET snapshot = ?", (json.dumps(edited),))
        with self.assertRaises(SessionStoreError):
            self.store.get("network")

    def test_corrupt_incompatible_and_executable_state_is_rejected(self):
        snapshot = self._preview()
        self.store.save("preview", "Preview", snapshot)
        raw = snapshot.model_dump(mode="json")
        for damaged in (
            "broken JSON",
            json.dumps({**raw, "version": 99}),
            json.dumps({**raw, "pending_diagnostic": {"decision": True}}),
            json.dumps({**raw, "messages": [{"role": "diagnostic", "text": "", "diagnostic_status": "pending",
                                           "diagnostic_tool": "check_disk_space"}]}),
        ):
            with self.subTest(damaged=damaged):
                with closing(sqlite3.connect(self.path)) as database, database:
                    database.execute("UPDATE sessions SET snapshot = ?", (damaged,))
                with self.assertRaises(SessionStoreError):
                    self.store.get("preview")
        self.assertEqual(len(self.store.list()), 1)
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute("PRAGMA user_version = 88")
        with self.assertRaisesRegex(SessionStoreError, "unsupported"):
            self.store.list()

    def test_corrupt_database_errors_are_safe_and_keep_original_file(self):
        self.path.parent.mkdir()
        self.path.write_bytes(b"not sqlite")
        with self.assertRaises(SessionStoreError) as raised:
            self.store.list()
        self.assertNotIn(str(self.path), str(raised.exception))
        self.assertEqual(self.path.read_bytes(), b"not sqlite")

    def test_unwritable_location_and_busy_store_fail_safely_and_writes_can_retry(self):
        self.path.parent.write_text("Synthetic file blocking the directory", encoding="utf-8")
        with self.assertRaisesRegex(SessionStoreError, "unavailable"):
            self.store.save("first", "First", self._preview())
        self.path.parent.unlink()
        self.store.save("first", "First", self._preview())
        original = self.store.get("first")
        with closing(sqlite3.connect(self.path)) as other:
            other.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(SessionStoreError, "unavailable"):
                self.store.rename("first", "New title")
            self.assertEqual(self.store.get("first"), original)
            other.rollback()
        self.assertTrue(self.store.rename("first", "New title"))
        self.assertEqual(self.store.get("first").summary.title, "New title")

    def test_common_credential_assignments_are_redacted_in_history_and_reports(self):
        # Harmless sentinels test recognizable assignments without logging their values.
        marker = "synthetic-marker"
        examples = [
            json.dumps({"password": "example " + marker}),
            json.dumps({"access_token": 'dummy"quoted' + marker}),
            "API_KEY=example!" + marker,
        ]
        for index, text in enumerate(examples):
            with self.subTest(case=index):
                memory = DiagnosticMemory(original_problem=text)
                messages = [{"role": "user", "mode": "preview", "text": text}]
                snapshot = capture_session("preview", None, memory, messages)
                self.store.save("redaction", text, snapshot)
                saved = self.store.get("redaction")
                report = build_session_report(text, "preview", None, memory, messages)
                for label, value in (
                    ("history", saved.snapshot.model_dump_json()),
                    ("title", saved.summary.title),
                    ("report", report),
                ):
                    self.assertTrue(marker not in value, f"Synthetic marker remained in {label}.")
                masked = redact_secrets(text)
                self.assertEqual(masked, redact_secrets(masked))

    def test_legacy_snapshot_and_independent_rename_do_not_block_an_updated_chat(self):
        snapshot = self._preview()
        self.store.save("preview", "Initial title", snapshot)
        legacy = snapshot.model_dump(mode="json")
        for message in legacy["messages"]:
            del message["escalation"]
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute("UPDATE sessions SET snapshot = ?", (json.dumps(legacy, indent=2),))

        previous = self.store.get("preview").snapshot
        self.store.rename("preview", "New title from another tab")
        messages, memory = previous.restore()
        messages.append({"role": "user", "text": "Slow after startup.", "mode": "preview"})
        updated = capture_session("preview", None, memory, messages)
        saved = self.store.save(
            "preview", "Old title", updated, require_existing=True, expected_snapshot=previous.model_dump_json(),
        )
        self.assertEqual(saved.title, "New title from another tab")
        self.assertEqual(self.store.get("preview").snapshot, updated)
