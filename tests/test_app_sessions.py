"""Exercise the integrated session controls with a temporary database and mock API."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from ai_service import AISettings
from diagnostic_state import SessionOutcome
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

    def test_deleting_a_saved_session_prevents_another_open_tab_from_recreating_it(self):
        first = self.start()
        first.toggle(key="history_enabled").set_value(True).run()
        first.chat_input[0].set_value("My display flickers.").run()
        second = self.start()
        second.button(key="resume-saved-session").click().run()
        second.toggle(key="history_enabled").set_value(True).run()

        next(button for button in first.button if button.label == "Delete selected session").click().run()
        self.assertEqual(self.store.list(), [])

        second.chat_input[0].set_value("It flickers after startup.").run()
        self.assertFalse(second.exception)
        self.assertIn("It flickers after startup.", [item.value for item in second.text])
        self.assertEqual(self.store.list(), [])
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
