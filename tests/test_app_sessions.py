"""Exercise the integrated session controls with a temporary database and mock API."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from ai_service import AISettings
from app import delete_saved_session
from diagnostic_state import DiagnosticReply, SessionOutcome, Stage
from session_report import get_escalation_advice
from session_store import SessionStore
from test_app_diagnostics import MEASUREMENT, assistant_reply, tool_request


APP_PATH = Path(__file__).resolve().parents[1] / "app.py"
SYNTHETIC_KEY = "example-integration-credential"


class AppSessionTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "sessions.sqlite3"
        self.enterContext(patch("session_store.default_db_path", return_value=self.path))
        self.settings = self.enterContext(patch("ai_service.load_ai_settings", return_value=AISettings("")))
        self.client = self.enterContext(patch("ai_service.OpenAI"))
        self.responses = self.client.return_value.__enter__.return_value.responses.create
        self.store = SessionStore(self.path)

    def start(self):
        app = AppTest.from_file(str(APP_PATH), default_timeout=8).run()
        self.assertFalse(app.exception)
        return app

    def test_preview_history_is_opt_in_and_can_be_renamed_resumed_and_cleared(self):
        app = self.start()
        app.chat_input[0].set_value("My display flickers.").run()
        self.assertFalse(self.path.exists())
        app.toggle(key="history_enabled").set_value(True).run()
        self.assertFalse(app.exception)
        saved = self.store.list()[0]
        self.assertEqual(saved.mode, "preview")

        app = self.start()
        self.assertFalse(app.toggle(key="history_enabled").value)
        app.button(key="resume-saved-session").click().run()
        self.assertIn("My display flickers.", [item.value for item in app.text])
        self.assertTrue(app.toggle(key="preview_mode").value)
        self.assertTrue(app.get("download_button"))
        self.client.assert_not_called()

        app.text_input(key=f"saved-title-{saved.session_id}").set_value("Display test")
        next(button for button in app.button if button.label == "Rename session").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(self.store.list()[0].title, "Display test")
        self.assertTrue(app.selectbox[0].options[0].startswith("Display test"))

        app.toggle(key="history_enabled").set_value(True).run()
        self.assertTrue(app.button(key="clear-saved-history").proto.disabled)
        app.checkbox(key="confirm-clear-history").set_value(True).run()
        app.button(key="clear-saved-history").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(self.store.list(), [])
        self.assertIn("My display flickers.", [item.value for item in app.text])
        app.run()
        self.assertEqual(self.store.list(), [])

    def test_history_distinguishes_sessions_with_the_same_condensed_title(self):
        app = self.start()
        app.toggle(key="history_enabled").set_value(True).run()
        problem = "My Windows display flickers after the laptop wakes from sleep."
        app.chat_input[0].set_value(problem).run()
        first = self.store.list()[0]
        app.button(key="new-session").click().run()
        app.chat_input[0].set_value(problem).run()
        self.assertFalse(app.exception)

        selector = app.sidebar.selectbox[0]
        self.assertEqual(len(selector.options), 2)
        self.assertEqual(len(set(selector.options)), 2)
        self.assertTrue(all("… · Preview" in label for label in selector.options))
        selector.select(first.session_id).run()
        app.button(key="resume-saved-session").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state.session_ids["preview"], first.session_id)
        self.client.assert_not_called()

    def test_deleting_a_saved_session_prevents_another_open_tab_from_recreating_it(self):
        first = self.start()
        first.toggle(key="history_enabled").set_value(True).run()
        first.chat_input[0].set_value("My display flickers.").run()
        saved = self.store.list()[0]
        second = self.start()
        second.button(key="resume-saved-session").click().run()
        second.toggle(key="history_enabled").set_value(True).run()

        delete = first.button(key="delete-saved-session")
        self.assertTrue(delete.proto.disabled)
        # A stale click must still leave the record intact while confirmation is unchecked.
        with patch("app.st.session_state", first.session_state):
            delete_saved_session(self.store, saved.session_id)
        self.assertEqual(self.store.list(), [saved])
        first.checkbox(key=f"confirm-delete-session-{saved.session_id}").set_value(True).run()
        self.assertFalse(first.button(key="delete-saved-session").proto.disabled)
        first.button(key="delete-saved-session").click().run()
        self.assertEqual(self.store.list(), [])

        second.chat_input[0].set_value("It flickers after startup.").run()
        self.assertFalse(second.exception)
        self.assertIn("It flickers after startup.", [item.value for item in second.text])
        self.assertEqual(self.store.list(), [])
        self.client.assert_not_called()

    def test_concurrent_edits_preserve_newer_saved_chat_and_unsaved_local_chat(self):
        first = self.start()
        first.toggle(key="history_enabled").set_value(True).run()
        first.chat_input[0].set_value("My display flickers.").run()
        session_id = self.store.list()[0].session_id
        second = self.start()
        second.button(key="resume-saved-session").click().run()
        second.toggle(key="history_enabled").set_value(True).run()

        first.chat_input[0].set_value("External monitor flickers too.").run()
        second.chat_input[0].set_value("It happens at startup.").run()
        second.run()
        self.assertFalse(first.exception or second.exception)
        self.assertIn("It happens at startup.", [item.value for item in second.text])
        saved_text = [message.text for message in self.store.get(session_id).snapshot.messages]
        self.assertIn("External monitor flickers too.", saved_text, "A stale tab replaced the newer saved turn.")
        self.assertNotIn("It happens at startup.", saved_text)
        self.assertTrue(any("another" in item.value.lower() for item in second.warning))
        second.button(key="resume-saved-session").click().run()
        second.chat_input[0].set_value("The cable is attached.").run()
        saved_text = [message.text for message in self.store.get(session_id).snapshot.messages]
        self.assertIn("External monitor flickers too.", saved_text)
        self.assertIn("The cable is attached.", saved_text)
        self.client.assert_not_called()

    def test_pausing_saving_keeps_previous_record_and_resuming_saves_current_chat(self):
        app = self.start()
        app.chat_input[0].set_value("My monitor flickers.").run()
        app.toggle(key="history_enabled").set_value(True).run()
        saved = self.store.list()[0]
        app.toggle(key="history_enabled").set_value(False).run()
        app.chat_input[0].set_value("It also happens after startup.").run()
        self.assertEqual(self.store.list(), [saved])
        app.toggle(key="history_enabled").set_value(True).run()
        self.assertIn("It also happens after startup.", [
            message.text for message in self.store.get(saved.session_id).snapshot.messages
        ])
        self.assertFalse(app.exception)
        self.client.assert_not_called()

    def test_unavailable_history_preserves_preview_chat_and_original_database(self):
        initial_bytes = b"synthetic damaged history"
        self.path.write_bytes(initial_bytes)
        app = self.start()
        app.toggle(key="history_enabled").set_value(True).run()
        app.chat_input[0].set_value("My monitor flickers.").run()
        self.assertIn("My monitor flickers.", [item.value for item in app.text])
        self.assertTrue(any("could not be saved" in item.value for item in app.warning))
        self.assertEqual(self.path.read_bytes(), initial_bytes)
        self.assertFalse(app.exception)
        self.client.assert_not_called()

    def test_live_history_restores_measurements_as_historical_without_a_request(self):
        self.settings.return_value = AISettings(SYNTHETIC_KEY)
        self.responses.side_effect = [
            tool_request(),
            assistant_reply("Windows measured available space.", citations=("c-drive-low",)),
        ]
        with patch("diagnostic_tools.check_disk_space", return_value=MEASUREMENT) as collect:
            app = self.start()
            app.toggle(key="history_enabled").set_value(True).run()
            app.chat_input[0].set_value(f"Low disk space warning on C: drive. {SYNTHETIC_KEY}").run()
            next(button for button in app.button if button.label == "Allow diagnostic").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(self.responses.call_count, 2)
            self.assertNotIn(SYNTHETIC_KEY.encode(), self.path.read_bytes())
            app = self.start()
            app.button(key="resume-saved-session").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(self.responses.call_count, 2)
            collect.assert_called_once_with()

        record = app.session_state.diagnostics["live"].diagnostic_results[0]
        self.assertTrue(record.historical)
        self.assertEqual(record.result.collected_at, MEASUREMENT.collected_at)
        self.assertIn("Historical diagnostic", " ".join(item.value for item in app.caption))
        self.assertTrue(any(message.get("link_button") for message in app.chat_message))
        self.assertIsNone(app.session_state.pending_diagnostic)
        self.assertFalse(any(button.label == "Allow diagnostic" for button in app.button))
        app.button(key="confirm-resolved").click().run()
        self.assertEqual(app.session_state.diagnostics["live"].outcome, SessionOutcome.RESOLVED)
        self.assertEqual(self.responses.call_count, 2)

    def test_escalation_surfaces_recorded_advice_and_both_report_buttons_after_restore(self):
        self.settings.return_value = AISettings(SYNTHETIC_KEY)
        # Exercise model-provided escalation history. Electrical hazards have
        # their own local notice and never call this mocked service.
        first_advice = "Contact a repair professional about the intermittent display."
        latest_advice = "Give the technician the timing of the display failures."
        later_reply = "A technician may ask when the flicker started."

        def escalation_reply(advice, reason):
            response = assistant_reply(advice, stage=Stage.RESOLVE, category="gaming")
            reply = DiagnosticReply.model_validate_json(response.output_text)
            response.output_text = reply.model_copy(update={
                "session_outcome": SessionOutcome.ESCALATE,
                "escalation_reason": reason,
            }).model_dump_json()
            return response

        latest_reason = "The user reported repeated display failures on startup."
        self.responses.side_effect = [
            escalation_reply(first_advice, "The user reported recurring display failures."),
            escalation_reply(latest_advice, latest_reason),
            assistant_reply(later_reply, stage=Stage.EVALUATE, category="gaming"),
        ]
        app = self.start()
        app.toggle(key="history_enabled").set_value(True).run()
        for problem in (
            "My laptop screen keeps flickering even after basic troubleshooting.",
            "It happens on startup, too.",
            "What information will the repair shop need?",
        ):
            app.chat_input[0].set_value(problem).run()
            self.assertFalse(app.exception)

        def assert_escalation(current_app):
            self.assertEqual(current_app.session_state.diagnostics["live"].escalation_reason, latest_reason)
            self.assertEqual(get_escalation_advice(current_app.session_state.messages, "live"), (latest_advice,))
            card = current_app.main.container(key="escalation-card")
            self.assertIn("Professional assistance recommended", [item.value for item in card.warning])
            card_text = [item.value for item in card.text]
            self.assertIn(latest_reason, card_text)
            self.assertIn(latest_advice, card_text)
            self.assertNotIn(first_advice, card_text)
            self.assertNotIn(later_reply, card_text)
            panel = current_app.main.container(key="diagnostic-panel")
            primary = panel.get("download_button")
            contextual = card.get("download_button")
            self.assertEqual([item.key for item in primary], ["download-diagnostic-report"])
            self.assertEqual([item.key for item in contextual], ["download-escalation-report"])
            self.assertTrue(primary[0].proto.ignore_rerun)
            self.assertTrue(contextual[0].proto.ignore_rerun)

        assert_escalation(app)
        restored = self.start()
        restored.button(key="resume-saved-session").click().run()
        self.assertFalse(restored.exception)
        assert_escalation(restored)
        self.assertEqual(self.responses.call_count, 3)
        self.assertIsNone(restored.session_state.pending_diagnostic)

    def test_replacing_key_cancels_pending_diagnostic_and_stale_approval(self):
        from app import submit_diagnostic_decision

        self.settings.return_value = AISettings(SYNTHETIC_KEY)
        self.responses.return_value = tool_request()
        with patch("diagnostic_tools.check_disk_space", return_value=MEASUREMENT) as collect:
            app = self.start()
            app.chat_input[0].set_value("Please check the available space on my system drive.").run()
            self.assertIn("Authenticated by a successful live request.", [item.value for item in app.caption])
            consent_id = app.session_state.pending_diagnostic.consent_id
            app.text_input(key="_api_key_draft").set_value("example-replacement-credential")
            app.button(key="configure-api-key").click().run()
            self.assertFalse(app.exception)
            self.assertIsNone(app.session_state.pending_diagnostic)
            with patch("app.st.session_state", app.session_state):
                submit_diagnostic_decision(consent_id, approved=True)
            app.run()
            collect.assert_not_called()
            app.button(key="disconnect-api-key").click().run()
            self.assertTrue(app.toggle(key="preview_mode").value)
            self.assertEqual(self.responses.call_count, 1)
