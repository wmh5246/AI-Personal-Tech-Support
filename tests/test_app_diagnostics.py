"""Exercise diagnostic consent and result handling with mocked OpenAI and disk measurements."""

import json
import unittest
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openai.types.responses import ResponseFunctionToolCall
from streamlit.testing.v1 import AppTest

from ai_service import AISettings
from diagnostic_state import DiagnosticReply, FACT_LABELS, FactUpdates, GuidedStep, ReportedFact, Stage
from diagnostic_tools import BYTES_PER_GIB, DiskSpaceResult


APP_PATH = Path(__file__).resolve().parents[1] / "app.py"
STORAGE_PROBLEM = "My C drive is almost full and Windows shows a low disk space warning."
FIRST_CALL_ID = "call_disk_first"
SECOND_CALL_ID = "call_disk_second"
MEASUREMENT_TIME = "2026-11-29T14:30:00+00:00"
MEASUREMENT = DiskSpaceResult(
    status="success",
    drive="Z:",
    total_bytes=128 * BYTES_PER_GIB,
    used_bytes=96 * BYTES_PER_GIB,
    available_bytes=32 * BYTES_PER_GIB,
    used_percent=75.0,
    collected_at=MEASUREMENT_TIME,
    error=None,
)
FAILED_MEASUREMENT = DiskSpaceResult(
    status="error",
    drive=None,
    total_bytes=None,
    used_bytes=None,
    available_bytes=None,
    used_percent=None,
    collected_at=MEASUREMENT_TIME,
    error="The Windows system drive measurement was unavailable.",
)


def tool_request(call_id=FIRST_CALL_ID, name="check_disk_space"):
    call = ResponseFunctionToolCall(
        arguments="{}",
        call_id=call_id,
        id=f"fc_{call_id}",
        name=name,
        type="function_call",
        status="completed",
    )
    return SimpleNamespace(status="completed", output=[call], output_text="")


def assistant_reply(text, *, step=None, citations=(), category="storage", stage=None):
    reply = DiagnosticReply(
        reply=text,
        detected_category=category,
        stage=stage or (Stage.GUIDE if step else Stage.EVALUATE),
        new_facts=FactUpdates(**{
            kind: [ReportedFact(quote="low disk space warning", replaces=None)] if kind == "symptoms" else []
            for kind in FACT_LABELS
        }),
        possible_causes=[],
        unresolved_questions=[],
        citation_ids=list(citations),
        step=step,
    )
    return SimpleNamespace(status="completed", output=[], output_text=reply.model_dump_json())


class DiagnosticConsentTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("ai_service.load_ai_settings", return_value=AISettings(api_key="mock-key")))
        client = self.enterContext(patch("ai_service.OpenAI"))
        self.responses = client.return_value.__enter__.return_value.responses.create
        self.collect = self.enterContext(patch("diagnostic_tools.check_disk_space", return_value=MEASUREMENT))
        self.app = AppTest.from_file(str(APP_PATH)).run()
        self.assertFalse(self.app.exception)

    @property
    def live_memory(self):
        return self.app.session_state.diagnostics["live"]

    def submit_problem(self, problem=STORAGE_PROBLEM):
        self.app.chat_input[0].set_value(problem).run()
        self.assertFalse(self.app.exception)

    def click(self, key):
        self.app.button(key=key).click().run()
        self.assertFalse(self.app.exception)

    def consent_button(self, label):
        matching = [button for button in self.app.button if button.label == label]
        self.assertEqual(len(matching), 1)
        return matching[0]

    def visible_text(self):
        elements = (
            *self.app.caption,
            *self.app.markdown,
            *self.app.text,
            *self.app.info,
            *self.app.warning,
            *self.app.error,
            *self.app.subheader,
        )
        return "\n".join(element.value for element in elements)

    def assert_no_consent_buttons(self):
        labels = {button.label for button in self.app.button}
        self.assertTrue({"Allow diagnostic", "Decline"}.isdisjoint(labels))

    def assert_function_output(self, expected, call_id=FIRST_CALL_ID):
        request = self.responses.call_args.kwargs
        self.assertIs(request["store"], False)
        self.assertNotIn("previous_response_id", request)
        call_output = request["input"][-1]
        self.assertEqual(call_output["type"], "function_call_output")
        self.assertEqual(call_output["call_id"], call_id)
        self.assertEqual(json.loads(call_output["output"]), expected)

    def repeat_approval(self, consent_id):
        from app import submit_diagnostic_decision

        # AppTest removes old widgets, so replay their callback directly against the current state.
        with patch("app.st.session_state", self.app.session_state):
            submit_diagnostic_decision(consent_id, approved=True)
        self.app.run()
        self.assertFalse(self.app.exception)

    def test_approval_shows_only_validated_measurement_and_follows_up_once(self):
        step = GuidedStep(
            title="Review your storage categories",
            instructions="Open Settings, select System, and go to Storage.",
            expected="Windows lists what is using disk space.",
            safety=None,
        )
        self.responses.side_effect = [
            tool_request(),
            assistant_reply("Review the storage categories next.", step=step, citations=["c-drive-low"]),
        ]

        self.submit_problem()
        self.assertEqual(self.responses.call_count, 1)
        self.collect.assert_not_called()
        self.assertEqual(self.live_memory.disk_measurements, [])
        self.consent_button("Allow diagnostic")
        self.consent_button("Decline")
        self.assertTrue(self.app.chat_input[0].proto.disabled)
        disclosure = self.visible_text().lower()
        for phrase in ("disk space", "system drive", "read-only", "approval applies to this check only", "openai"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, disclosure)
        self.app.run()
        self.collect.assert_not_called()
        self.assertEqual(self.responses.call_count, 1)

        consent_id = self.app.session_state.pending_diagnostic.consent_id
        self.click(self.consent_button("Allow diagnostic").key)
        self.collect.assert_called_once_with()
        self.assertEqual(self.responses.call_count, 2)
        self.assert_function_output(asdict(MEASUREMENT))
        self.assertEqual(self.live_memory.disk_measurements, [MEASUREMENT])
        self.assertEqual(self.live_memory.facts["symptoms"], ["low disk space warning"])
        self.assert_no_consent_buttons()
        self.assertIn("Review the storage categories next.", self.visible_text())
        self.assertIn(step.title, self.visible_text())
        self.assertTrue(self.app.get("link_button"))
        metrics = {metric.value for metric in self.app.metric}
        for number in ("128", "96", "32"):
            with self.subTest(gib=number):
                self.assertTrue(any(value.startswith(number) and "GiB" in value for value in metrics))
        self.assertIn("Z:", self.visible_text())
        self.assertFalse(self.app.chat_input[0].proto.disabled)

        self.repeat_approval(consent_id)
        self.collect.assert_called_once_with()
        self.assertEqual(self.responses.call_count, 2)
        self.assertEqual(self.live_memory.disk_measurements, [MEASUREMENT])
        self.assertEqual({metric.value for metric in self.app.metric}, metrics)

    def test_decline_continues_without_access_and_later_request_needs_approval(self):
        self.responses.side_effect = [
            tool_request(),
            assistant_reply("Open Storage settings to inspect free space manually."),
            tool_request(),
        ]
        self.submit_problem()
        first_consent_id = self.app.session_state.pending_diagnostic.consent_id
        first_allow_key = self.consent_button("Allow diagnostic").key
        self.click(self.consent_button("Decline").key)
        self.collect.assert_not_called()
        self.assertEqual(self.responses.call_count, 2)
        self.assert_function_output({"status": "declined"})
        self.assertIn("Open Storage settings to inspect free space manually.", self.visible_text())
        self.assertEqual(self.live_memory.disk_measurements, [])
        self.assert_no_consent_buttons()

        self.submit_problem("Can the app check free space now?")
        self.assertEqual(self.responses.call_count, 3)
        self.collect.assert_not_called()
        self.assertNotEqual(self.consent_button("Allow diagnostic").key, first_allow_key)
        self.repeat_approval(first_consent_id)
        self.collect.assert_not_called()
        self.assertEqual(self.responses.call_count, 3)
        self.consent_button("Allow diagnostic")

    def test_clarification_turn_can_request_a_diagnostic_before_manual_guidance(self):
        initial = "My computer has been running slowly lately."
        question = "Is your computer slow all the time or only during specific activities?"
        clarification = "Slow all the time."
        manual_step = GuidedStep(
            title="Check available space manually",
            instructions="Open Settings, select System, and go to Storage.",
            expected="Windows shows the available space on the system drive.",
            safety=None,
        )
        self.responses.side_effect = [
            assistant_reply(question, category="performance", stage=Stage.GATHER),
            tool_request(),
            assistant_reply("You can check the available space yourself.", step=manual_step, category="performance"),
        ]

        self.submit_problem(initial)
        self.assertIn(question, self.visible_text())
        self.assert_no_consent_buttons()
        self.submit_problem(clarification)
        self.assertEqual(self.responses.call_count, 2)
        first, second = (call.kwargs for call in self.responses.call_args_list)
        self.assertEqual([tool["name"] for tool in first["tools"]], ["check_disk_space"])
        self.assertEqual(second["tools"], first["tools"])
        for request in (first, second):
            self.assertEqual(request["tool_choice"], "auto")
            self.assertIs(request["store"], False)
        self.assertEqual(second["input"][-3:], [
            {"role": "user", "content": initial},
            {"role": "assistant", "content": question},
            {"role": "user", "content": clarification},
        ])
        self.consent_button("Allow diagnostic")
        self.collect.assert_not_called()
        self.assertNotIn(manual_step.instructions, self.visible_text())

        self.click(self.consent_button("Decline").key)
        self.assertEqual(self.responses.call_count, 3)
        self.assertEqual(self.responses.call_args.kwargs["tool_choice"], "none")
        self.assert_function_output({"status": "declined"})
        self.assertIn(manual_step.instructions, self.visible_text())
        self.assert_no_consent_buttons()
        self.collect.assert_not_called()
        self.assertEqual(self.live_memory.disk_measurements, [])

    def test_collection_failure_is_visible_without_recording_a_measurement(self):
        self.collect.return_value = FAILED_MEASUREMENT
        self.responses.side_effect = [tool_request(), assistant_reply("Let's keep troubleshooting manually.")]
        self.submit_problem()
        self.click(self.consent_button("Allow diagnostic").key)

        self.collect.assert_called_once_with()
        self.assert_function_output(asdict(FAILED_MEASUREMENT))
        self.assertIn(FAILED_MEASUREMENT.error, self.visible_text())
        self.assertIn("Let's keep troubleshooting manually.", self.visible_text())
        self.assertEqual(self.live_memory.disk_measurements, [])
        self.assertFalse(self.app.metric)

    def test_api_failure_keeps_measurement_and_later_reply_receives_it_as_context(self):
        self.responses.side_effect = [
            tool_request(),
            RuntimeError("internal client error"),
            assistant_reply("The approved measurement showed 32 GiB available."),
        ]
        self.submit_problem()
        self.click(self.consent_button("Allow diagnostic").key)
        self.assertEqual(self.live_memory.disk_measurements, [MEASUREMENT])
        self.assertTrue(self.app.metric)
        self.assertTrue(self.app.error)
        self.assertNotIn("internal client error", self.visible_text())
        self.assert_no_consent_buttons()

        self.app.run()
        self.collect.assert_called_once_with()
        self.assertEqual(self.responses.call_count, 2)
        self.submit_problem("Can you explain what that diagnostic measured?")
        notes = json.loads(self.responses.call_args.kwargs["input"][0]["content"].split("\n", 1)[1])
        self.assertEqual(notes["disk_measurements"], [asdict(MEASUREMENT)])
        self.assertTrue(self.app.metric)
        self.collect.assert_called_once_with()
        self.assertEqual(self.responses.call_count, 3)

    def test_new_session_clears_a_pending_request_and_previous_measurement(self):
        self.responses.side_effect = [
            tool_request(),
            assistant_reply("The tool measured the drive."),
            tool_request(SECOND_CALL_ID),
        ]
        self.submit_problem()
        self.click(self.consent_button("Allow diagnostic").key)
        self.submit_problem("Can you check again?")
        self.assertEqual(self.live_memory.disk_measurements, [MEASUREMENT])
        self.consent_button("Allow diagnostic")
        consent_id = self.app.session_state.pending_diagnostic.consent_id

        self.click("new-session")
        self.assertEqual(self.live_memory.disk_measurements, [])
        self.assertFalse(self.app.chat_message)
        self.assertFalse(self.app.metric)
        self.assert_no_consent_buttons()
        self.repeat_approval(consent_id)
        self.collect.assert_called_once_with()
        self.assertEqual(self.responses.call_count, 3)

    def test_preview_cannot_act_on_a_pending_live_request(self):
        self.responses.side_effect = [tool_request()]
        self.submit_problem()
        consent_id = self.app.session_state.pending_diagnostic.consent_id
        self.app.toggle(key="preview_mode").set_value(True).run()
        self.assertFalse(self.app.exception)
        self.assert_no_consent_buttons()
        self.repeat_approval(consent_id)

        self.submit_problem("My storage is full.")
        self.assertIn("Simulated response", self.visible_text())
        self.collect.assert_not_called()
        self.assertEqual(self.responses.call_count, 1)
        self.assertEqual(self.live_memory.disk_measurements, [])

    def test_unsupported_ai_request_never_offers_consent_or_executes(self):
        self.responses.side_effect = [tool_request(name="read_files")]
        self.submit_problem()
        self.assertTrue(self.app.error)
        self.assert_no_consent_buttons()
        self.collect.assert_not_called()
        self.assertEqual(self.responses.call_count, 1)
        self.assertEqual(self.live_memory.disk_measurements, [])
