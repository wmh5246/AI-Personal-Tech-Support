"""Streamlit entry point for the local Windows troubleshooting interface."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NotRequired, TypedDict
from uuid import uuid4

import streamlit as st

try:
    from ai_service import (
        AIServiceError,
        AISettings,
        MISSING_KEY,
        PendingDiagnostic,
        get_diagnostic_follow_up,
        get_live_reply,
        load_ai_settings,
    )
except ModuleNotFoundError:
    st.error("A Python package is missing. Install the packages in requirements.txt, then restart the app.")
    st.stop()

from diagnostic_state import (
    Category,
    DiagnosticMemory,
    DiagnosticReply,
    FACT_LABELS,
    GuidedStep,
    SessionOutcome,
    Stage,
    StepFeedback,
    StepOutcome,
)
from diagnostic_registry import DIAGNOSTIC_TOOLS, DiagnosticRecord, DiagnosticResult, DiagnosticTool, format_diagnostic_value
from knowledge_base import KnowledgeDocument, RetrievalResult, resolve_citations, retrieve_references
from api_configuration import credential_identity, get_session_ai_settings, mark_authentication, render_api_configuration
from privacy import redact_secrets
from physical_safety import SafetyReply, physical_safety_reply
from session_report import build_session_report, get_escalation_advice
from session_store import SessionConflictError, SessionStore, SessionStoreError, capture_session, title_from_problem
from troubleshooting import CATEGORY_LABELS, QUICK_STARTS, detect_preview_category, placeholder_reply


MAX_PROBLEM_LENGTH = 2000


class ChatMessage(TypedDict):
    role: str
    text: str
    mode: str
    citations: NotRequired[tuple[KnowledgeDocument, ...]]
    step: NotRequired[GuidedStep]
    feedback: NotRequired[StepFeedback]
    diagnostic_status: NotRequired[Literal["pending", "finished", "declined", "cancelled"]]
    diagnostic_tool: NotRequired[str]
    diagnostic_result: NotRequired[DiagnosticResult]
    historical: NotRequired[bool]
    escalation: NotRequired[bool]


@dataclass
class DiagnosticConsent:
    request: PendingDiagnostic
    message_index: int
    references: tuple[KnowledgeDocument, ...]
    credential: str | None
    decision: bool | None = None
    consent_id: str = field(default_factory=lambda: uuid4().hex)


def reset_session() -> None:
    """Clear troubleshooting state while keeping the selected reply mode."""
    st.session_state.category = None
    st.session_state.messages = []
    st.session_state.problem_input = ""
    st.session_state.input_error = None
    st.session_state.reply_error = None
    st.session_state.reply_pending = False
    st.session_state.last_retrieval = None
    st.session_state.active_step = None
    st.session_state.pending_diagnostic = None
    st.session_state.diagnostics = {"live": DiagnosticMemory(), "preview": DiagnosticMemory()}
    st.session_state.session_ids = new_session_ids()
    st.session_state.session_titles = {}
    st.session_state.saved_content = {}
    st.session_state.suppressed_saves = set()


def new_session_ids() -> dict[str, str]:
    return {"live": uuid4().hex, "preview": uuid4().hex}


def select_category(category: Category | None) -> None:
    detected = current_memory().detected_category
    if not st.session_state.preview_mode and (st.session_state.category or detected) != (category or detected):
        st.session_state.active_step = None
        cancel_pending_diagnostic()
    st.session_state.category = category


def current_mode() -> Literal["preview", "live"]:
    return "preview" if st.session_state.preview_mode else "live"


def current_memory() -> DiagnosticMemory:
    return st.session_state.diagnostics[current_mode()]


def session_secrets(defaults: AISettings | None = None) -> tuple[str, ...]:
    defaults = defaults if defaults is not None else load_ai_settings()
    effective = get_session_ai_settings(defaults)
    return tuple(dict.fromkeys(key for key in (defaults.api_key, effective.api_key) if key))


def queue_message(text: str, feedback: StepFeedback | None = None) -> None:
    st.session_state.input_error = None
    st.session_state.reply_error = None
    mode = current_mode()
    text = redact_secrets(text, session_secrets())
    memory = current_memory()
    if memory.original_problem is None:
        memory.original_problem = text
    message: ChatMessage = {"role": "user", "text": text, "mode": mode}
    if feedback is not None:
        message["feedback"] = feedback
    st.session_state.messages.append(message)
    st.session_state.reply_pending = True


def submit_problem() -> None:
    """Record a submitted message and queue exactly one reply."""
    if st.session_state.reply_pending or st.session_state.pending_diagnostic is not None:
        return
    problem = (st.session_state.problem_input or "").strip()
    if not any(character.isprintable() and not character.isspace() for character in problem):
        st.session_state.input_error = "Enter a description of the problem before sending."
        return
    queue_message(problem)


def submit_step_feedback(index: int, outcome: StepOutcome) -> None:
    if (
        st.session_state.preview_mode
        or st.session_state.reply_pending
        or st.session_state.pending_diagnostic is not None
        or st.session_state.active_step != index
    ):
        return
    message = st.session_state.messages[index]
    step = message["step"]
    details = redact_secrets(st.session_state.get(f"step-details-{index}", "").strip(), session_secrets())
    feedback = StepFeedback(step.title, step.instructions, outcome, details)

    # Consume the active step before queueing a reply. A second widget event cannot submit it again.
    st.session_state.active_step = None
    message["feedback"] = feedback
    memory = current_memory()
    memory.step_history.append(feedback)
    if outcome == StepOutcome.SOLVED:
        memory.confirm_resolution(details or f"The user marked the problem solved after: {step.title}.")
    elif memory.outcome == SessionOutcome.RESOLVED:
        memory.reopen()
    report = f"Result for “{step.title}”: {outcome.value}."
    queue_message(f"{report}\n{details}" if details else report, feedback)


def cancel_pending_diagnostic() -> None:
    consent = st.session_state.pending_diagnostic
    if consent is not None:
        st.session_state.messages[consent.message_index]["diagnostic_status"] = "cancelled"
        st.session_state.pending_diagnostic = None


def change_preview_mode() -> None:
    if st.session_state.preview_mode:
        cancel_pending_diagnostic()


def change_api_configuration() -> None:
    cancel_pending_diagnostic()
    st.session_state.reply_error = None
    st.session_state.reply_pending = False
    st.session_state.preview_mode = not bool(get_session_ai_settings(load_ai_settings()).api_key)


def submit_diagnostic_decision(consent_id: str, approved: bool) -> None:
    consent = st.session_state.pending_diagnostic
    if (
        type(approved) is bool
        and not st.session_state.preview_mode
        and consent is not None
        and consent.consent_id == consent_id
        and consent.decision is None
    ):
        consent.decision = approved


def session_title(mode: str, memory: DiagnosticMemory, secrets: tuple[str, ...]) -> str:
    session_id = st.session_state.session_ids[mode]
    return st.session_state.session_titles.get(session_id) or title_from_problem(memory.original_problem, secrets)


def persist_current_session(store: SessionStore, secrets: tuple[str, ...]) -> None:
    if not st.session_state.history_enabled:
        return
    mode = current_mode()
    memory = current_memory()
    session_id = st.session_state.session_ids[mode]
    if memory.original_problem is None or session_id in st.session_state.suppressed_saves:
        return
    try:
        snapshot = capture_session(mode, st.session_state.category, memory, st.session_state.messages, secrets)
        content = snapshot.model_dump_json()
        previous = st.session_state.saved_content.get(session_id)
        if previous == content:
            return
        saved = store.save(
            session_id, session_title(mode, memory, secrets), snapshot, secrets=secrets,
            require_existing=previous is not None, expected_snapshot=previous,
        )
    except SessionConflictError:
        st.session_state.suppressed_saves.add(session_id)
        st.session_state.history_error = (
            "Another window saved newer messages. Your changes are still open here. "
            "Resume the saved session to use its latest version."
        )
        return
    except SessionStoreError:
        st.session_state.history_error = "The current session could not be saved. You can continue troubleshooting."
        return
    if saved is None:
        st.session_state.suppressed_saves.add(session_id)
        st.session_state.history_error = "This saved session was deleted. Start a new session to save future chats."
        return
    st.session_state.saved_content[session_id] = content
    st.session_state.history_error = None


def resume_saved_session(store: SessionStore, session_id: str) -> None:
    try:
        saved = store.get(session_id)
        if saved is None:
            st.session_state.history_error = "This saved session is no longer available."
            return
        messages, memory = saved.snapshot.restore(session_secrets())
    except SessionStoreError:
        st.session_state.history_error = "This saved session could not be restored."
        return

    # Restore content only. Pending replies, tool authorizations and widget state start fresh.
    reset_session()
    mode = saved.summary.mode
    st.session_state.preview_mode = mode == "preview"
    st.session_state.category = saved.snapshot.manual_category
    st.session_state.messages = messages
    st.session_state.diagnostics[mode] = memory
    st.session_state.session_ids[mode] = session_id
    st.session_state.session_titles[session_id] = title_from_problem(saved.summary.title, session_secrets())
    st.session_state.saved_content[session_id] = saved.snapshot.model_dump_json()
    st.session_state.history_error = None


def rename_saved_session(store: SessionStore, session_id: str, title_key: str) -> None:
    secrets = session_secrets()
    proposed = st.session_state.get(title_key, "").strip()
    if not proposed:
        st.session_state.history_error = "Enter a title to rename this session."
        return
    title = title_from_problem(proposed, secrets)
    try:
        if not store.rename(session_id, title, secrets=secrets):
            st.session_state.history_error = "This saved session is no longer available."
            return
    except SessionStoreError:
        st.session_state.history_error = "The session title could not be updated."
        return
    st.session_state.session_titles[session_id] = title
    st.session_state.history_error = None


def delete_saved_session(store: SessionStore, session_id: str) -> None:
    if not st.session_state.get(f"confirm-delete-session-{session_id}"):
        return
    try:
        store.delete(session_id)
    except SessionStoreError:
        st.session_state.history_error = "The saved session could not be deleted."
        return
    # Keep the current chat in memory without recreating a deleted row on the next rerun.
    st.session_state.suppressed_saves.add(session_id)
    st.session_state.history_error = None


def clear_saved_sessions(store: SessionStore) -> None:
    if not st.session_state.get("confirm-clear-history"):
        return
    try:
        store.clear()
    except SessionStoreError:
        st.session_state.history_error = "The saved sessions could not be cleared."
        return
    st.session_state.suppressed_saves.update(st.session_state.session_ids.values())
    st.session_state["confirm-clear-history"] = False
    st.session_state.history_error = None


def render_session_history(store: SessionStore, secrets: tuple[str, ...]) -> None:
    with st.container(key="saved-sessions"):
        st.markdown("**Saved sessions**")
        if st.session_state.history_error:
            st.warning(st.session_state.history_error)
        try:
            sessions = {item.session_id: item for item in store.list()}
        except SessionStoreError:
            st.warning("Saved sessions are unavailable. You can still troubleshoot in this session.")
            sessions = None
        current_id = st.session_state.session_ids[current_mode()]
        if current_id in st.session_state.suppressed_saves:
            st.caption("This conversation stays open. Start a new session to save a new record.")
        if sessions == {}:
            st.caption("No saved sessions yet.")
        if sessions:
            option_labels = {}
            label_counts = {}
            for session_id, item in sessions.items():
                title = title_from_problem(item.title, secrets, max_length=27)
                mode = "Preview" if item.mode == "preview" else "Live"
                label = f"{title} · {mode}"
                count = label_counts.get(label, 0) + 1
                label_counts[label] = count
                option_labels[session_id] = label if count == 1 else f"{label} ({count})"

            options = list(sessions)
            previous_selection = st.session_state.get("selected_history_session")
            selected_index = options.index(previous_selection) if previous_selection in sessions else 0
            # Keep the record selected by ID while Streamlit refreshes changed labels.
            selected = st.selectbox(
                "Previous sessions", options, index=selected_index, format_func=option_labels.__getitem__,
                label_visibility="collapsed",
            )
            st.session_state.selected_history_session = selected
            if selected == current_id:
                st.caption("Open in this workspace")
            st.button(
                "Resume saved session", key="resume-saved-session", width="stretch",
                on_click=resume_saved_session, args=(store, selected),
            )
            with st.expander("Manage selected session", icon=":material/edit_note:"):
                st.text(title_from_problem(sessions[selected].title, secrets))
                st.caption(f"Updated {sessions[selected].updated_at[:10]}")
                title_key = f"saved-title-{selected}"
                with st.form("rename-saved-session", border=False, clear_on_submit=True):
                    st.text_input("New session title", key=title_key, max_chars=80)
                    st.form_submit_button("Rename session", on_click=rename_saved_session, args=(store, selected, title_key))
                confirmed = st.checkbox("Confirm deleting this session", key=f"confirm-delete-session-{selected}")
                st.button(
                    "Delete selected session", key="delete-saved-session", disabled=not confirmed,
                    on_click=delete_saved_session, args=(store, selected),
                )


def render_history_settings(store: SessionStore) -> None:
    with st.expander("History & privacy", icon=":material/shield:"):
        st.toggle("Save session history locally", key="history_enabled")
        st.caption(
            "Saved chat and approved measurements may contain personal information. The local database is unencrypted. "
            "Turning saving off keeps existing records until you delete them."
        )
        confirmed = st.checkbox("Confirm deleting all saved sessions", key="confirm-clear-history")
        st.button("Clear saved history", key="clear-saved-history", disabled=not confirmed, on_click=clear_saved_sessions, args=(store,))


def render_sidebar():
    with st.sidebar:
        with st.container(key="sidebar-brand"):
            st.markdown(":material/support_agent: **AI Personal Tech Support**")
        st.button(
            "New troubleshooting session",
            key="new-session",
            icon=":material/add:",
            width="stretch",
            on_click=reset_session,
        )
        history = st.container()
        st.divider()
        st.toggle(
            "Simulated preview", key="preview_mode", on_change=change_preview_mode,
            help="Use scripted replies on this computer. Turn off to use Live AI with a configured key.",
        )
        api_configuration = st.container()
        history_settings = st.container()
    return history, api_configuration, history_settings


def render_session_status(memory: DiagnosticMemory) -> None:
    color = "blue"
    if st.session_state.pending_diagnostic is not None:
        status = "Waiting for diagnostic permission"
        color = "orange"
    elif memory.outcome != SessionOutcome.IN_PROGRESS:
        status = memory.outcome.value
        if memory.outcome == SessionOutcome.RESOLVED:
            color = "green"
        elif memory.outcome == SessionOutcome.ESCALATE:
            color = "orange"
    elif memory.original_problem is not None:
        status = "In progress"
    elif st.session_state.category is not None:
        status = "Waiting for details"
    else:
        status = "Ready to start"
    st.markdown(f":{color}-badge[{status}]")


def render_session_details(memory: DiagnosticMemory, report: str | None) -> None:
    manual_category = st.session_state.category
    detected_category = memory.detected_category
    category = manual_category or detected_category
    st.subheader("Session details", anchor=False)
    render_session_status(memory)
    st.caption("Troubleshooting category")
    st.markdown(CATEGORY_LABELS[category] if category else "None selected")
    if manual_category:
        st.caption("Manual selection")
        if detected_category and detected_category != manual_category:
            st.caption(f"Auto-detected: {CATEGORY_LABELS[detected_category]}")
    elif detected_category:
        st.caption("Auto-detected")
    with st.popover("Change category", icon=":material/tune:", width="stretch"):
        for option, topic in QUICK_STARTS.items():
            st.button(
                topic["label"], key=f"category-{option}", icon=f":material/{topic['icon']}:", width="stretch",
                type="primary" if manual_category == option else "secondary", on_click=select_category, args=(option,),
            )
        if category != "general" or manual_category is None:
            st.button("Use General Troubleshooting", key="general-category", width="stretch", on_click=select_category, args=("general",))
        if manual_category:
            st.button("Use automatic category", key="auto-category", width="stretch", on_click=select_category, args=(None,))

    st.caption("Diagnostic stage")
    st.markdown(f"**{memory.stage.value}**")
    steps = list(Stage)
    stage_number = steps.index(memory.stage) + 1
    st.progress(stage_number / len(steps), text=f"Stage {stage_number} of {len(steps)}")

    if report is not None:
        with st.container(key="panel-report"):
            render_report_download(report)
    if memory.original_problem is None:
        return
    with st.expander("Diagnostic notes", icon=":material/assignment:"):
        st.caption("Original problem")
        st.text(memory.original_problem)
        notes = [(label, memory.facts.get(kind, [])) for kind, label in FACT_LABELS.items()]
        notes.extend([
            ("Possible causes", memory.possible_causes),
            ("Unresolved questions", memory.unresolved_questions),
        ])
        for label, items in notes:
            if items:
                st.caption(label)
                st.text("\n".join(f"• {item}" for item in items))
    with st.expander("Troubleshooting activity", icon=":material/checklist:"):
        render_step_status()
        if memory.step_history:
            st.caption("Guided step outcomes")
            for feedback in memory.step_history:
                st.text(f"{feedback.title} · {feedback.outcome.value}")
                if feedback.details:
                    st.text(feedback.details)
        elif not st.session_state.active_step:
            st.caption("No guided step outcomes recorded.")
    if memory.diagnostic_results:
        summary_keys = {"available_bytes", "cpu_percent", "memory_percent", "windows_version", "total_ram_bytes",
                        "active_adapters_detected", "external_connectivity"}
        with st.expander(f"Measurements ({len(memory.diagnostic_results)})", icon=":material/monitor_heart:"):
            for record in reversed(memory.diagnostic_results):
                tool = DIAGNOSTIC_TOOLS[record.tool_name]
                st.text(tool.title)
                origin = "Historical" if record.historical else "Collected in this session"
                result_status = "Partial result" if record.result.status == "partial" else "Completed"
                st.caption(f"{origin} · {result_status} · {record.result.collected_at}")
                summary = [
                    f"{field.label}: {format_diagnostic_value(record.result.measurements[field.key], field.unit)}"
                    for field in tool.display_fields
                    if field.key in summary_keys and record.result.measurements.get(field.key) is not None
                ]
                if summary:
                    st.text("\n".join(summary))
    render_knowledge_status()


def set_session_outcome(outcome: SessionOutcome) -> None:
    memory = current_memory()
    if outcome == SessionOutcome.IN_PROGRESS:
        memory.reopen()
        return
    cancel_pending_diagnostic()
    st.session_state.active_step = None
    if outcome == SessionOutcome.RESOLVED:
        memory.confirm_resolution("The user confirmed that the problem was resolved.")
    else:
        memory.mark_unresolved()


def render_report_download(report: str, *, escalation: bool = False) -> None:
    st.caption("Review the report for personal details before sharing it.")
    st.download_button(
        "Download report for technician" if escalation else "Download diagnostic report",
        key="download-escalation-report" if escalation else "download-diagnostic-report", data=report,
        file_name="diagnostic-report-session.txt", mime="text/plain; charset=utf-8", on_click="ignore",
        icon=":material/download:", width="stretch",
    )


def render_outcome(memory: DiagnosticMemory, report: str) -> None:
    if memory.outcome == SessionOutcome.ESCALATE:
        with st.container(key="escalation-card", border=True):
            st.warning("Professional assistance recommended", icon=":material/warning:")
            if memory.escalation_reason:
                st.text(memory.escalation_reason)
            advice = get_escalation_advice(st.session_state.messages, current_mode())
            if advice:
                st.caption("Advice given in this conversation")
                for recommendation in advice:
                    st.text(recommendation)
            st.caption("A technician can use the reported symptoms, measured results and steps already tried.")
            render_report_download(report, escalation=True)
    elif memory.outcome == SessionOutcome.RESOLVED:
        st.success("Problem resolved · Confirmed by you", icon=":material/check_circle:")
        if memory.resolution_note:
            st.text(memory.resolution_note)
    elif memory.outcome == SessionOutcome.UNRESOLVED:
        st.info("Problem unresolved", icon=":material/info:")

    with st.container(key="outcome-actions", horizontal=True, gap="small"):
        if memory.outcome != SessionOutcome.RESOLVED:
            st.button("Mark problem resolved", key="confirm-resolved", on_click=set_session_outcome, args=(SessionOutcome.RESOLVED,))
        if memory.outcome == SessionOutcome.IN_PROGRESS:
            st.button("Mark problem unresolved", key="mark-unresolved", on_click=set_session_outcome, args=(SessionOutcome.UNRESOLVED,))
        else:
            st.button("Reopen troubleshooting", key="reopen-troubleshooting", on_click=set_session_outcome, args=(SessionOutcome.IN_PROGRESS,))


def render_step_status() -> None:
    if st.session_state.preview_mode:
        return
    for message in reversed(st.session_state.messages):
        step = message.get("step")
        if message.get("mode") == "live" and step is not None:
            st.caption("Current step" if st.session_state.active_step is not None else "Latest step")
            st.text(step.title)
            feedback = message.get("feedback")
            st.caption(feedback.outcome.value if feedback else "No outcome reported")
            return


def render_knowledge_status() -> None:
    result: RetrievalResult | None = st.session_state.last_retrieval
    label = f"Retrieved references ({len(result.documents)})" if result and result.documents else "Retrieved references"
    with st.expander(label, icon=":material/book_2:"):
        if st.session_state.preview_mode:
            st.caption("Not performed in simulated preview.")
        elif result is None:
            cited = {
                document.id: document for message in st.session_state.messages if message.get("mode") == "live"
                for document in message.get("citations", ())
            }
            if cited:
                st.caption("Sources cited in this saved conversation")
                st.text("\n".join(f"• {document.source_title}" for document in cited.values()))
            else:
                st.caption("Not performed yet.")
        elif not result.available:
            st.caption("Local knowledge base unavailable. Live chat can continue with general guidance.")
        elif not result.documents:
            st.caption("Search completed. No relevant entries found.")
        else:
            st.text("\n".join(f"• {document.title}" for document in result.documents))
            st.caption("Sources cited for a recommendation appear under its reply in the conversation.")


def render_quick_starts() -> None:
    st.subheader("Quick starts", anchor=False)
    with st.container(key="quick-starts"):
        columns = st.columns(len(QUICK_STARTS), gap="small")
        for column, (category, topic) in zip(columns, QUICK_STARTS.items(), strict=True):
            column.button(
                topic["label"],
                key=f"category-{category}",
                icon=f":material/{topic['icon']}:",
                width="stretch",
                type="primary" if st.session_state.category == category else "secondary",
                on_click=select_category,
                args=(category,),
            )


def render_message(message: ChatMessage) -> None:
    if message["role"] == "safety":
        with st.chat_message("assistant", avatar=":material/support_agent:"):
            st.caption("Built-in safety guidance")
            st.text(message["text"])
        return
    if message["role"] == "diagnostic":
        render_diagnostic_card(message)
        return
    is_assistant = message["role"] == "assistant"
    avatar = ":material/support_agent:" if is_assistant else ":material/person:"
    with st.chat_message(message["role"], avatar=avatar):
        if is_assistant:
            label = "Simulated response · Placeholder" if message["mode"] == "preview" else "Live AI · OpenAI"
            st.caption(label)
        else:
            st.caption("You")
        st.text(message["text"])
        step = message.get("step")
        if step is not None:
            render_step(step, message.get("feedback"))
        if is_assistant and message["mode"] == "live":
            citations = message.get("citations", ())
            if citations:
                with st.container(gap="xsmall"):
                    st.caption("Sources cited for this reply")
                    for number, document in enumerate(citations, start=1):
                        st.link_button(
                            f"[{number}] {document.source_title} · {document.source_organization}",
                            document.source_url, icon=":material/open_in_new:",
                        )
            else:
                st.caption("General AI guidance · No knowledge base sources cited for this reply.")


def render_diagnostic_result(tool: DiagnosticTool, result: DiagnosticResult, historical: bool = False) -> None:
    if historical:
        st.caption(":material/history: Historical diagnostic · From a saved session")
    if result.status == "error":
        st.warning(f"Diagnostic could not complete. {result.error}")
        st.caption(f"Attempted {result.collected_at}")
        return

    status = "Completed" if result.status == "success" else "Partial result"
    st.caption(f"{status} · Collected {result.collected_at}")
    if result.error:
        st.warning(result.error)

    fields = {field.key: field for field in tool.display_fields}
    groups = {
        "check_disk_space": (
            (None, ("drive",)),
            (None, ("available_bytes", "used_bytes", "total_bytes", "used_percent")),
        ),
        "get_system_info": (
            ("Windows", ("windows_version", "windows_build", "architecture")),
            ("Hardware", ("cpu_model", "logical_cpu_count", "gpu_models", "total_ram_bytes")),
        ),
        "check_system_resources": (
            ("Processor", ("cpu_percent", "sampling_seconds")),
            ("Physical memory", ("available_memory_bytes", "used_memory_bytes", "total_memory_bytes", "memory_percent")),
        ),
        "check_network_status": ((None, ("active_adapters_detected", "external_connectivity", "adapters")),),
    }
    for heading, keys in groups.get(tool.name, ((None, tuple(fields)),)):
        with st.container(gap="xsmall"):
            if heading:
                st.markdown(f"**{heading}**")
            metrics = [fields[key] for key in keys if fields[key].unit == "gib"]
            if metrics:
                with st.container(horizontal=True, gap="small"):
                    for metric in metrics:
                        st.metric(metric.label, format_diagnostic_value(result.measurements.get(metric.key), metric.unit), width=148)

            for key in keys:
                field = fields[key]
                value = result.measurements.get(key)
                if field.unit == "gib":
                    continue
                if field.unit == "percent" and value is not None:
                    st.progress(value / 100, text=f"{field.label} · {format_diagnostic_value(value, field.unit)}")
                elif field.unit == "adapters":
                    st.caption(f"{field.label} · Type, status, and link speed")
                    if not value:
                        st.text("No adapter details reported")
                    for adapter in value or ():
                        speed = adapter["link_speed_mbps"]
                        speed_text = f"{speed:,} Mbps" if speed is not None else "Link speed unavailable"
                        st.text(f'{adapter["adapter_type"]} · {adapter["operational_status"].capitalize()} · {speed_text}')
                else:
                    st.text(f"{field.label} · {format_diagnostic_value(value, field.unit)}")

    limits = {
        "check_disk_space": "This check covers the Windows system drive only.",
        "get_system_info": "These specifications describe the device. This check does not measure current system load.",
        "check_system_resources": "CPU and memory figures are a short snapshot and can miss intermittent load.",
        "check_network_status": "An active adapter alone cannot confirm internet access.",
    }
    if tool.name in limits:
        st.caption(limits[tool.name])


def render_diagnostic_card(message: ChatMessage) -> None:
    status = message["diagnostic_status"]
    tool = DIAGNOSTIC_TOOLS.get(message.get("diagnostic_tool", ""))
    with st.chat_message("diagnostic", avatar=":material/monitor_heart:"):
        with st.container(border=True, gap="xsmall"):
            if tool is None:
                st.caption("Diagnostic unavailable")
                return
            st.markdown(f"**{tool.title}**")
            if status == "pending":
                render_diagnostic_permission(tool)
            elif status == "declined":
                st.caption("Declined · No diagnostic information collected")
            elif status == "cancelled":
                st.caption("Cancelled · No diagnostic information collected")
            else:
                render_diagnostic_result(tool, message["diagnostic_result"], message.get("historical", False))


def render_diagnostic_permission(tool: DiagnosticTool) -> None:
    consent = st.session_state.pending_diagnostic
    if consent is None or consent.request.tool_name != tool.name:
        return
    st.caption(":material/lock: Requested by AI · Awaiting permission")
    st.markdown(tool.purpose)
    st.markdown("**What this read-only check collects**")
    st.markdown(f"{tool.collected_information} The result includes its status and collection time.")
    st.markdown(tool.privacy)
    st.markdown(
        "Approval applies to this check only. The app sends the result to **OpenAI** for interpretation "
        "and may include it in later live replies during this session."
    )
    allow, decline = st.columns(2, gap="small")
    allow.button(
        "Allow diagnostic",
        key=f"allow-diagnostic-{consent.consent_id}",
        width="stretch",
        on_click=submit_diagnostic_decision,
        args=(consent.consent_id, True),
    )
    decline.button(
        "Decline",
        key=f"decline-diagnostic-{consent.consent_id}",
        width="stretch",
        on_click=submit_diagnostic_decision,
        args=(consent.consent_id, False),
    )


def render_step(step: GuidedStep, feedback: StepFeedback | None) -> None:
    with st.container(border=True, gap="xsmall"):
        st.markdown("**:material/checklist: Troubleshooting step**")
        st.text(step.title)
        st.text(step.instructions)
        st.markdown("**What to look for**")
        st.text(step.expected)
        if step.safety:
            st.caption(":material/warning: Before you start")
            st.text(step.safety)
        if feedback is not None:
            st.caption(f"Reported outcome · {feedback.outcome.value}")


def render_feedback_controls() -> None:
    index = st.session_state.active_step
    if st.session_state.preview_mode or st.session_state.pending_diagnostic is not None or index is None:
        return
    step = st.session_state.messages[index]["step"]
    # Submit the note and outcome together. Enter alone must not choose an outcome.
    with st.form(key=f"feedback-form-{index}", enter_to_submit=False):
        st.markdown("**How did the current step go?**")
        st.text(step.title)
        st.text_input("Describe what happened (optional)", key=f"step-details-{index}", max_chars=MAX_PROBLEM_LENGTH)
        for column, outcome in zip(st.columns(3, gap="small"), StepOutcome, strict=True):
            column.form_submit_button(
                outcome.value,
                key=f"step-feedback-{index}-{outcome.name}",
                width="stretch",
                on_click=submit_step_feedback,
                args=(index, outcome),
            )


def reported_text(message: ChatMessage) -> str:
    feedback = message.get("feedback")
    return feedback.details if feedback is not None else message["text"]


def live_user_reports() -> list[str]:
    return [
        reported_text(turn)
        for turn in st.session_state.messages
        if turn["mode"] == "live" and turn["role"] == "user"
    ]


def redact_reply(update: DiagnosticReply) -> DiagnosticReply:
    secrets = session_secrets()

    def clean(value):
        if isinstance(value, str):
            return redact_secrets(value, secrets)
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        return value

    return DiagnosticReply.model_validate(clean(update.model_dump(mode="json")))


def record_safety_notice(notice: SafetyReply) -> None:
    memory = current_memory()
    # A newly reported hazard takes priority even if step feedback marked the
    # original performance problem solved.
    memory.reopen()
    memory.apply(notice, [reported_text(st.session_state.messages[-1])])
    st.session_state.active_step = None
    st.session_state.last_retrieval = None
    message: ChatMessage = {"role": "safety", "mode": current_mode(), "text": notice.reply}
    st.session_state.messages.append(message)
    render_message(message)


def record_live_reply(
    update: DiagnosticReply,
    references: tuple[KnowledgeDocument, ...],
    user_reports: list[str],
    feedback: StepFeedback | None = None,
) -> None:
    memory = st.session_state.diagnostics["live"]
    messages = st.session_state.messages
    previous_category = memory.detected_category
    update = redact_reply(update)
    memory.apply(update, user_reports)
    message: ChatMessage = {
        "role": "assistant",
        "text": update.reply.strip(),
        "mode": "live",
        "citations": resolve_citations(update.citation_ids, references),
    }
    confirmed_solved = feedback is not None and feedback.outcome == StepOutcome.SOLVED
    if confirmed_solved:
        memory.confirm_resolution(memory.resolution_note or "The user marked the problem solved.")
    if (
        memory.outcome == SessionOutcome.ESCALATE
        and update.session_outcome == SessionOutcome.ESCALATE
        and (update.escalation_reason or "").strip()
    ):
        message["escalation"] = True
    if memory.stage == Stage.RESOLVE or (
        st.session_state.category is None and memory.detected_category != previous_category
    ):
        st.session_state.active_step = None
    step = update.step
    if not confirmed_solved and step is not None and step.title and step.instructions and step.expected:
        message["step"] = step
        st.session_state.active_step = len(messages)
    messages.append(message)
    render_message(message)


def collect_pending_diagnostic(settings: AISettings) -> tuple[DiagnosticConsent, dict] | None:
    """Consume permission before measuring, then retain the outcome for the conversation."""
    consent = st.session_state.pending_diagnostic
    if consent is None:
        return None
    if st.session_state.preview_mode or not settings.api_key or consent.credential != credential_identity(settings):
        cancel_pending_diagnostic()
        return None
    if type(consent.decision) is not bool:
        return None

    st.session_state.pending_diagnostic = None
    card = st.session_state.messages[consent.message_index]
    tool = DIAGNOSTIC_TOOLS.get(consent.request.tool_name)
    if (
        tool is None
        or card.get("diagnostic_tool") != tool.name
        or card.get("diagnostic_status") != "pending"
        or not consent.request.matches_native_call()
    ):
        card["diagnostic_status"] = "cancelled"
        st.session_state.reply_error = "The requested diagnostic is unavailable. Continue troubleshooting in chat."
        return None

    memory = st.session_state.diagnostics["live"]
    if not consent.decision:
        card["diagnostic_status"] = "declined"
        if tool.name not in memory.declined_diagnostics:
            memory.declined_diagnostics.append(tool.name)
        return consent, {"status": "declined"}

    # The decision applies only to this card. Handlers take no model-provided arguments.
    result = tool.run()
    card["diagnostic_result"] = result
    card["diagnostic_status"] = "finished"
    if tool.name in memory.declined_diagnostics:
        memory.declined_diagnostics.remove(tool.name)
    if result.status in ("success", "partial"):
        memory.diagnostic_results.append(DiagnosticRecord(tool.name, result))
    return consent, result.as_payload()


def interpret_diagnostic(settings: AISettings, consent: DiagnosticConsent, outcome: dict) -> None:
    try:
        with st.spinner("Waiting for OpenAI to continue…", show_time=True):
            update = get_diagnostic_follow_up(settings, consent.request, outcome)
    except AIServiceError as error:
        mark_authentication(settings, False)
        st.session_state.reply_error = str(error)
        return
    mark_authentication(settings, True)
    record_live_reply(update, consent.references, live_user_reports())


def reply_to_pending_message(settings: AISettings) -> None:
    if not st.session_state.reply_pending:
        return

    # Consume the submission before calling the API so widget reruns cannot resend it.
    st.session_state.reply_pending = False
    messages = st.session_state.messages
    mode = messages[-1]["mode"]
    memory = st.session_state.diagnostics[mode]
    category = st.session_state.category
    # Display the notice immediately in either mode, before retrieval or a live request.
    notice = physical_safety_reply(messages, mode, memory.detected_category)
    if notice is not None:
        record_safety_notice(notice)
        return
    if mode == "preview":
        first_message = not any(message["mode"] == "preview" for message in messages[:-1])
        previous_category = memory.detected_category
        memory.detected_category = detect_preview_category(messages[-1]["text"], previous_category)
        category = category or memory.detected_category
        asking_for_details = first_message or memory.detected_category != previous_category or memory.stage == Stage.IDENTIFY
        reply = placeholder_reply(category, first_message=asking_for_details)
        if asking_for_details:
            memory.stage = Stage.GATHER if category else Stage.IDENTIFY
            memory.unresolved_questions = [reply]
        message: ChatMessage = {"role": "assistant", "text": reply, "mode": mode}
        messages.append(message)
        render_message(message)
    else:
        category_label = CATEGORY_LABELS[category] if category else None
        feedback = messages[-1].get("feedback")
        latest = reported_text(messages[-1]) or (feedback.outcome.value if feedback else "")
        user_reports = live_user_reports()
        retrieval = retrieve_references(
            latest,
            original=memory.original_problem or "",
            category=category,
            session_context=tuple(memory.facts.get("symptoms", [])[-4:]),
            findings=(*user_reports[-4:-1], *memory.facts.get("reported_results", [])[-4:]),
        )
        st.session_state.last_retrieval = retrieval
        try:
            with st.spinner("Waiting for OpenAI…", show_time=True):
                update = get_live_reply(settings, messages, category_label, memory, retrieval.documents)
        except AIServiceError as error:
            mark_authentication(settings, False)
            st.session_state.reply_error = str(error)
            return
        if isinstance(update, SafetyReply):
            record_safety_notice(update)
            return
        mark_authentication(settings, True)
        if isinstance(update, PendingDiagnostic):
            if memory.outcome == SessionOutcome.RESOLVED:
                st.session_state.reply_error = "Reopen troubleshooting before running another diagnostic."
                return
            st.session_state.pending_diagnostic = DiagnosticConsent(
                update, len(messages), retrieval.documents, credential_identity(settings),
            )
            card: ChatMessage = {
                "role": "diagnostic", "text": "", "mode": "live",
                "diagnostic_status": "pending", "diagnostic_tool": update.tool_name,
            }
            messages.append(card)
            render_message(card)
        else:
            record_live_reply(update, retrieval.documents, user_reports, feedback)


def render_reply_mode() -> None:
    if st.session_state.preview_mode:
        st.caption("Simulated preview · Scripted replies stay on this computer.")
    else:
        st.caption("Live AI · Messages and approved readings are sent to OpenAI.")
        with st.popover("What is shared with OpenAI?", type="tertiary", icon=":material/info:"):
            st.caption(
                "Searching the knowledge base runs on this computer. Sending a message shares your recent live "
                "conversation, diagnostic notes, step feedback, selected category, and any retrieved reference summaries with OpenAI. "
                "If you approve a local diagnostic, its result is also shared with OpenAI and may be used in later live replies "
                "in this session. Leave out passwords and other sensitive details."
            )


def render_conversation(settings: AISettings) -> None:
    preview_mode = st.session_state.preview_mode
    live_key_missing = not preview_mode and not settings.api_key
    with st.container(key="conversation"):
        if live_key_missing:
            st.warning(f"{MISSING_KEY} Open API configuration or turn on Simulated preview.")

        follow_up = collect_pending_diagnostic(settings)
        for message in st.session_state.messages:
            render_message(message)

        if follow_up is not None:
            interpret_diagnostic(settings, *follow_up)
        reply_to_pending_message(settings)
        if not live_key_missing:
            render_feedback_controls()
        if st.session_state.input_error:
            st.warning(st.session_state.input_error)
        if not preview_mode and st.session_state.reply_error:
            st.error(st.session_state.reply_error)


def render_chat_input(settings: AISettings) -> None:
    live_key_missing = not st.session_state.preview_mode and not settings.api_key
    st.chat_input(
        "Describe your Windows PC problem",
        key="problem_input",
        max_chars=MAX_PROBLEM_LENGTH,
        disabled=live_key_missing or st.session_state.pending_diagnostic is not None,
        on_submit=submit_problem,
    )


def render_application_header() -> None:
    st.title("AI Personal Tech Support", anchor=False)
    st.caption("Guided Windows troubleshooting with local diagnostics, trusted references, and session history.")


def render_home(settings: AISettings) -> None:
    with st.container(key="welcome-screen"):
        with st.container(key="support-intro"):
            render_application_header()
            render_reply_mode()
        if category := st.session_state.category:
            st.markdown(f"**{CATEGORY_LABELS[category]}**")
            render_session_status(current_memory())
        render_conversation(settings)
        render_chat_input(settings)
        render_quick_starts()


def render_workspace(settings: AISettings, secrets: tuple[str, ...]) -> None:
    with st.container(key="workspace"):
        conversation, details = st.columns([2.45, 1], gap="medium")
        with conversation:
            heading = st.container(key="session-heading")
            with heading:
                mode = current_mode()
                render_application_header()
                render_reply_mode()
                status = st.container()

            # Let the reply update the state before rendering the status and report.
            render_conversation(settings)
            memory = current_memory()
            with status:
                render_session_status(memory)
            report = None
            if memory.original_problem is not None:
                report = build_session_report(
                    session_title(mode, memory, secrets), mode, st.session_state.category or memory.detected_category,
                    memory, st.session_state.messages, secrets=secrets,
                )
                render_outcome(memory, report)
        with details:
            with st.container(key="diagnostic-panel", border=True):
                render_session_details(memory, report)


def main() -> None:
    st.set_page_config(
        page_title="AI Personal Tech Support",
        page_icon=":material/support_agent:",
        layout="wide",
    )
    st.html(Path(__file__).with_name("styles.css"))
    st.session_state.setdefault("category", None)
    st.session_state.setdefault("messages", [])
    st.session_state.setdefault("input_error", None)
    st.session_state.setdefault("reply_error", None)
    st.session_state.setdefault("reply_pending", False)
    st.session_state.setdefault("last_retrieval", None)
    st.session_state.setdefault("active_step", None)
    st.session_state.setdefault("pending_diagnostic", None)
    st.session_state.setdefault("diagnostics", {"live": DiagnosticMemory(), "preview": DiagnosticMemory()})
    st.session_state.setdefault("session_ids", new_session_ids())
    st.session_state.setdefault("session_titles", {})
    st.session_state.setdefault("history_enabled", False)
    st.session_state.setdefault("history_error", None)
    st.session_state.setdefault("saved_content", {})
    st.session_state.setdefault("suppressed_saves", set())

    default_settings = load_ai_settings()
    settings = get_session_ai_settings(default_settings)
    st.session_state.setdefault("preview_mode", not settings.api_key)
    secrets = session_secrets(default_settings)
    store = SessionStore()
    history, api_configuration, history_settings = render_sidebar()
    if st.session_state.messages:
        render_workspace(settings, secrets)
        # Keep the native pinned composer available through long transcripts.
        render_chat_input(settings)
    else:
        render_home(settings)
    with api_configuration:
        render_api_configuration(default_settings, settings, change_api_configuration)
    persist_current_session(store, secrets)
    with history:
        render_session_history(store, secrets)
    with history_settings:
        render_history_settings(store)


if __name__ == "__main__":
    main()
