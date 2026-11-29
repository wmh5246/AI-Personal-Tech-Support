"""Use synthetic credentials to exercise the per-session API configuration."""

import unittest

from streamlit.testing.v1 import AppTest

from ai_service import AISettings
from api_configuration import credential_identity
from privacy import redact_secrets


ENV_KEY = "example-env-credential"
SESSION_KEY = "example-session-credential"
REPLACEMENT_KEY = "example-replacement-credential"


def configuration_app(default_key: str = "") -> AppTest:
    script = f"""
import streamlit as st
from ai_service import AISettings
from api_configuration import credential_identity, get_session_ai_settings, mark_authentication, render_api_configuration

def cancel_pending():
    st.session_state.pending = False

st.session_state.setdefault("pending", True)
defaults = AISettings({default_key!r})
effective = get_session_ai_settings(defaults)
st.session_state.effective_identity = credential_identity(effective)
st.sidebar.button("Mock successful reply", key="mock-auth-success", on_click=mark_authentication, args=(effective, True))
st.sidebar.button("Mock unsuccessful reply", key="mock-auth-failure", on_click=mark_authentication, args=(effective, False))
with st.sidebar:
    render_api_configuration(defaults, effective, cancel_pending)
"""
    return AppTest.from_string(script).run()


class ApiConfigurationTests(unittest.TestCase):
    def submit(self, app, key):
        app.text_input(key="_api_key_draft").set_value(key)
        app.button(key="configure-api-key").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.text_input(key="_api_key_draft").value, "")

    def status(self, app):
        return "\n".join(element.value for element in [*app.text, *app.caption, *app.warning])

    def test_missing_key_can_be_configured_and_is_masked_and_unverified(self):
        app = configuration_app()
        self.assertIn("API key not configured", self.status(app))
        field = app.text_input(key="_api_key_draft").proto
        self.assertEqual(field.type, field.PASSWORD)
        self.assertIsNone(app.session_state.effective_identity)

        self.submit(app, SESSION_KEY)

        self.assertIn("Configured in this session", self.status(app))
        self.assertIn("Waiting for a successful live request", self.status(app))
        self.assertNotIn(SESSION_KEY, self.status(app))
        self.assertEqual(app.session_state.effective_identity, credential_identity(AISettings(SESSION_KEY)))
        self.assertFalse(app.session_state.pending)
        self.assertIn("API key not configured", self.status(configuration_app()))

    def test_replace_clears_previous_authentication_and_cancels_pending(self):
        app = configuration_app(ENV_KEY)
        self.assertIn("Configured from .env", self.status(app))
        app.button(key="mock-auth-success").click().run()
        self.assertIn("Authenticated by a successful live request", self.status(app))
        old_identity = app.session_state.effective_identity

        self.submit(app, REPLACEMENT_KEY)

        self.assertNotEqual(app.session_state.effective_identity, old_identity)
        self.assertNotIn(REPLACEMENT_KEY, self.status(app))
        self.assertIn("Waiting for a successful live request", self.status(app))
        self.assertFalse(app.session_state.pending)

        app.button(key="mock-auth-failure").click().run()
        self.assertIn("latest live request did not verify access", self.status(app))
        app.button(key="mock-auth-success").click().run()
        self.assertIn("Authenticated by a successful live request", self.status(app))

    def test_disconnection_drops_key_until_user_explicitly_selects_env(self):
        app = configuration_app(ENV_KEY)
        self.submit(app, SESSION_KEY)
        app.session_state.pending = True

        app.button(key="disconnect-api-key").click().run()

        self.assertIn("API key not configured", self.status(app))
        self.assertIsNone(app.session_state.effective_identity)
        self.assertNotIn("_session_api_key", app.session_state)
        self.assertFalse(app.session_state.pending)
        app.run()
        self.assertIsNone(app.session_state.effective_identity)

        app.button(key="use-env-api-key").click().run()
        self.assertEqual(app.session_state.effective_identity, credential_identity(AISettings(ENV_KEY)))
        self.assertIn("Configured from .env", self.status(app))

    def test_invalid_key_format_does_not_replace_working_configuration(self):
        app = configuration_app(ENV_KEY)
        self.submit(app, "incorrect key syntax")
        self.assertIn("Enter a valid API key", self.status(app))
        self.assertNotIn("incorrect key syntax", self.status(app))
        self.assertEqual(app.session_state.effective_identity, credential_identity(AISettings(ENV_KEY)))
        self.assertTrue(app.session_state.pending)


class CredentialRedactionTests(unittest.TestCase):
    def test_masks_known_values_and_common_credential_patterns(self):
        shaped_key = "sk-" + "synthetic123" * 3
        report = f"Boot failed. {shaped_key}\nAuthorization: Bearer badge-token\nPassword=demo-password"
        report += f"\nPrevious {SESSION_KEY}\nhttps://user:demo-credential@example.invalid"

        cleaned = redact_secrets(report, (SESSION_KEY,))

        for credential in (shaped_key, "badge-token", "demo-password", SESSION_KEY, "demo-credential"):
            self.assertNotIn(credential, cleaned)
        self.assertEqual(cleaned.count("[redacted credential]"), 5)
        self.assertIn("Boot failed.", cleaned)
        self.assertEqual(redact_secrets(cleaned, (SESSION_KEY,)), cleaned)
