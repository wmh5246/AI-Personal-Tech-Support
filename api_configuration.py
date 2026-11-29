"""Keep credentials entered through the interface in the active app session."""

from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256

import streamlit as st

from ai_service import AISettings


API_KEYS_URL = "https://platform.openai.com/api-keys"
_SOURCE = "_api_key_source"
_SESSION_KEY = "_session_api_key"
_DRAFT = "_api_key_draft"
_ERROR = "_api_key_input_error"
_AUTHENTICATED = "_authenticated_credential"


def get_session_ai_settings(default_settings: AISettings) -> AISettings:
    """Apply the current browser session's explicit choice over the .env key."""
    source = st.session_state.get(_SOURCE, "env")
    if source == "session":
        return replace(default_settings, api_key=st.session_state.get(_SESSION_KEY, ""))
    if source == "disconnected":
        return replace(default_settings, api_key="")
    return default_settings


def credential_identity(settings: AISettings) -> str | None:
    """Identify a live configuration without copying its key into UI metadata."""
    if not settings.api_key:
        return None
    value = f"{settings.api_key}\0{settings.model}".encode("utf-8", errors="surrogatepass")
    return sha256(value).hexdigest()


def mark_authentication(settings: AISettings, success: bool) -> None:
    """Update authentication status from a live request, without an extra API call."""
    identity = credential_identity(settings)
    if identity is not None:
        st.session_state[_AUTHENTICATED] = (identity, success)


def _change_configuration(source: str, on_change: Callable[[], None], key: str = "") -> None:
    if source == "session":
        st.session_state[_SESSION_KEY] = key
    else:
        st.session_state.pop(_SESSION_KEY, None)
    st.session_state[_SOURCE] = source
    st.session_state[_ERROR] = ""
    st.session_state.pop(_AUTHENTICATED, None)
    on_change()


def _submit_key(on_change: Callable[[], None]) -> None:
    key = st.session_state.get(_DRAFT, "").strip()
    st.session_state[_DRAFT] = ""
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        st.session_state[_ERROR] = "Enter a valid API key without spaces."
        return
    _change_configuration("session", on_change, key)


def render_api_configuration(
    default_settings: AISettings,
    effective_settings: AISettings,
    on_change: Callable[[], None],
) -> None:
    """Render the masked key form and the status of the current configuration."""
    source = st.session_state.get(_SOURCE, "env")
    with st.container(key="api-status"):
        if effective_settings.api_key:
            st.caption("Configured in this session" if source == "session" else "Configured from .env")
            authentication = st.session_state.get(_AUTHENTICATED)
            if authentication == (credential_identity(effective_settings), True):
                st.caption("Authenticated by a successful live request.")
            elif authentication == (credential_identity(effective_settings), False):
                st.caption("The latest live request did not verify access.")
            else:
                st.caption("Waiting for a successful live request to verify this key.")
        else:
            st.caption("API key not configured")

    with st.expander("API configuration", icon=":material/key:"):
        st.caption("Live AI requires an OpenAI API key and available API credits. Simulated preview is available without a key.")
        st.link_button("Create or manage OpenAI API keys", API_KEYS_URL)
        with st.form("api-key-form"):
            st.text_input("OpenAI API key", type="password", key=_DRAFT, max_chars=512, autocomplete="off")
            st.caption("Keys entered here are kept only in this application session.")
            st.form_submit_button(
                "Replace API key" if effective_settings.api_key else "Configure API key",
                key="configure-api-key",
                on_click=_submit_key,
                args=(on_change,),
            )

        if error := st.session_state.get(_ERROR):
            st.warning(error)
        if effective_settings.api_key:
            st.button(
                "Disconnect API key",
                key="disconnect-api-key",
                on_click=_change_configuration,
                args=("disconnected", on_change),
            )
        if default_settings.api_key and source != "env":
            st.button(
                "Use .env key",
                key="use-env-api-key",
                on_click=_change_configuration,
                args=("env", on_change),
            )
