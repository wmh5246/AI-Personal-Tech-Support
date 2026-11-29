"""Exercise diagnostic consent and result handling with mocked OpenAI and measurements."""

import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openai.types.responses import ResponseFunctionToolCall
from streamlit.testing.v1 import AppTest

from ai_service import AISettings
from diagnostic_state import DiagnosticReply, FACT_LABELS, FactUpdates, GuidedStep, ReportedFact, Stage
from diagnostic_tools import (
    BYTES_PER_GIB,
    DiskSpaceResult,
    NetworkAdapter,
    NetworkStatusResult,
    SystemInfoResult,
    SystemResourcesResult,
)


APP_PATH = Path(__file__).resolve().parents[1] / "app.py"


def setUpModule():
    directory = unittest.enterModuleContext(tempfile.TemporaryDirectory())
    unittest.enterModuleContext(patch("session_store.default_db_path", return_value=Path(directory) / "qa.sqlite3"))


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
    error="Windows could not read the system drive's capacity.",
)
SYSTEM_INFO = SystemInfoResult(
    status="success",
    windows_version="Windows 11",
    windows_build=26100,
    architecture="x64",
    cpu_model="Example CPU",
    logical_cpu_count=8,
    total_ram_bytes=16 * BYTES_PER_GIB,
    gpu_models=("Example GPU",),
    collected_at=MEASUREMENT_TIME,
    error=None,
)
SYSTEM_RESOURCES = SystemResourcesResult(
    status="success",
    cpu_percent=14.0,
    total_memory_bytes=16 * BYTES_PER_GIB,
    used_memory_bytes=6 * BYTES_PER_GIB,
    available_memory_bytes=10 * BYTES_PER_GIB,
    memory_percent=37.5,
    sampling_seconds=0.35,
    collected_at=MEASUREMENT_TIME,
    error=None,
)
NETWORK_STATUS = NetworkStatusResult(
    status="success",
    active_adapters_detected=True,
    adapters=(NetworkAdapter(adapter_type="Ethernet", operational_status="Up", link_speed_mbps=1000),),
    external_connectivity="not_tested",
    collected_at=MEASUREMENT_TIME,
    error=None,
)
MEASUREMENTS = {
    "check_disk_space": MEASUREMENT,
    "get_system_info": SYSTEM_INFO,
    "check_system_resources": SYSTEM_RESOURCES,
    "check_network_status": NETWORK_STATUS,
}
NEW_TOOL_SCENARIOS = (
    (
        "get_system_info", "Check system specifications", "Check my system specifications.",
        ("windows", "processor", "graphics"), ("Example CPU", "Example GPU"),
    ),
    (
        "check_system_resources", "Check current system resources", "My computer is lagging.",
        ("cpu", "memory"), ("14.0%", "37.5%"),
    ),
    (
        "check_network_status", "Check network adapter status", "My Ethernet connection keeps dropping.",
        ("adapters", "link speed"), ("Ethernet", "1000"),
    ),
)


def tool_request(call_id=FIRST_CALL_ID, name="check_disk_space", arguments="{}"):
    call = ResponseFunctionToolCall(
        arguments=arguments,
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
        self.collectors = {
            name: self.enterContext(patch(f"diagnostic_tools.{name}", return_value=result))
            for name, result in MEASUREMENTS.items()
        }
        self.collect = self.collectors["check_disk_space"]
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

    def assert_no_collection(self):
        for collector in self.collectors.values():
            collector.assert_not_called()

    def assert_function_output(self, expected, call_id=FIRST_CALL_ID):
        request = self.responses.call_args.kwargs
        self.assertIs(request["store"], False)
        self.assertNotIn("previous_response_id", request)
        call_output = request["input"][-1]
        self.assertEqual(call_output["type"], "function_call_output")
        self.assertEqual(call_output["call_id"], call_id)
        self.assertEqual(json.loads(call_output["output"]), json.loads(json.dumps(expected)))

    def assert_measurements(self, *names):
        recorded = [(item.tool_name, item.result.as_payload()) for item in self.live_memory.diagnostic_results]
        expected = [(name, asdict(MEASUREMENTS[name])) for name in names]
        self.assertEqual(json.loads(json.dumps(recorded)), json.loads(json.dumps(expected)))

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
        self.assert_measurements()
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
        self.assert_measurements("check_disk_space")
        self.assertEqual(self.live_memory.facts["symptoms"], ["low disk space warning"])
        self.assert_no_consent_buttons()
        self.assertIn("Review the storage categories next.", self.visible_text())
        self.assertIn(step.title, self.visible_text())
        self.assertTrue(any(message.get("link_button") for message in self.app.chat_message))
        metrics = {metric.value for metric in self.app.metric}
        for number in ("128", "96", "32"):
            with self.subTest(gib=number):
                self.assertTrue(any(value.startswith(number) and "GiB" in value for value in metrics))
        self.assertIn("Z:", self.visible_text())
        self.assertFalse(self.app.chat_input[0].proto.disabled)

        self.repeat_approval(consent_id)
        self.collect.assert_called_once_with()
        self.assertEqual(self.responses.call_count, 2)
        self.assert_measurements("check_disk_space")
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
        self.assert_measurements()
        self.assertEqual(self.live_memory.declined_diagnostics, ["check_disk_space"])
        self.assert_no_consent_buttons()

        self.submit_problem("Can the app check free space now?")
        self.assertEqual(self.responses.call_count, 3)
        notes = json.loads(self.responses.call_args.kwargs["input"][0]["content"].split("\n", 1)[1])
        self.assertEqual(notes["declined_diagnostics"], ["check_disk_space"])
        self.collect.assert_not_called()
        self.assertNotEqual(self.consent_button("Allow diagnostic").key, first_allow_key)
        self.repeat_approval(first_consent_id)
        self.collect.assert_not_called()
        self.assertEqual(self.responses.call_count, 3)
        self.consent_button("Allow diagnostic")

    def test_each_additional_tool_discloses_its_scope_and_runs_only_when_approved(self):
        for name, title, problem, fields, readings in NEW_TOOL_SCENARIOS:
            with self.subTest(tool=name):
                self.click("new-session")
                self.responses.reset_mock()
                for collector in self.collectors.values():
                    collector.reset_mock()
                self.responses.side_effect = [tool_request(name=name), assistant_reply("Readings received.")]

                self.submit_problem(problem)
                self.assert_no_collection()
                self.assert_measurements()
                self.assertEqual(self.app.session_state.pending_diagnostic.request.tool_name, name)
                pending = self.visible_text().lower()
                for phrase in (title.lower(), "read-only", "openai", *fields):
                    self.assertIn(phrase, pending)
                self.assertRegex(pending, r"no external|does not contact|without contacting")
                self.consent_button("Decline")

                self.click(self.consent_button("Allow diagnostic").key)
                self.collectors[name].assert_called_once_with()
                for other_name, collector in self.collectors.items():
                    if other_name != name:
                        collector.assert_not_called()
                self.assert_function_output(asdict(MEASUREMENTS[name]))
                self.assertEqual(self.responses.call_count, 2)
                self.assert_measurements(name)
                self.assert_no_consent_buttons()
                self.assertIn(title, self.visible_text())
                self.assertIn("Readings received.", self.visible_text())
                result_card = "\n".join([
                    self.visible_text(),
                    *(metric.value for metric in self.app.metric),
                    *(progress.proto.text for progress in self.app.get("progress")),
                ])
                for reading in readings:
                    self.assertIn(reading, result_card.replace(",", ""))

    def test_each_additional_tool_can_be_declined_without_any_collection(self):
        for name, _, problem, _, _ in NEW_TOOL_SCENARIOS:
            with self.subTest(tool=name):
                self.click("new-session")
                self.responses.reset_mock()
                self.responses.side_effect = [tool_request(name=name), assistant_reply("Continue with a manual check.")]

                self.submit_problem(problem)
                consent_id = self.app.session_state.pending_diagnostic.consent_id
                self.click(self.consent_button("Decline").key)
                self.repeat_approval(consent_id)

                self.assert_no_collection()
                self.assert_measurements()
                self.assertEqual(self.live_memory.declined_diagnostics, [name])
                self.assertEqual(self.responses.call_count, 2)
                self.assert_function_output({"status": "declined"})
                self.assertIn("Continue with a manual check.", self.visible_text())
                self.assert_no_consent_buttons()

    def test_different_tools_require_separate_permission_and_keep_prior_measurements(self):
        first = "check_system_resources"
        second = "check_network_status"
        self.responses.side_effect = [
            tool_request(name=first),
            assistant_reply("The resource reading is a snapshot."),
            tool_request(SECOND_CALL_ID, name=second),
            assistant_reply("Adapter state and internet connectivity are separate."),
            assistant_reply("I can use readings from both checks."),
        ]
        self.submit_problem("The computer lags during video calls.")
        first_consent_id = self.app.session_state.pending_diagnostic.consent_id
        self.click(self.consent_button("Allow diagnostic").key)
        self.submit_problem("The connection also dropped during a call.")

        self.repeat_approval(first_consent_id)
        self.collectors[first].assert_called_once_with()
        self.collectors[second].assert_not_called()
        self.assert_measurements(first)

        self.click(self.consent_button("Allow diagnostic").key)
        self.assert_function_output(asdict(NETWORK_STATUS), SECOND_CALL_ID)
        self.assert_measurements(first, second)
        self.assertIn("Check current system resources", self.visible_text())
        self.assertIn("Check network adapter status", self.visible_text())
        self.submit_problem("What did the two diagnostics find?")

        notes = json.loads(self.responses.call_args.kwargs["input"][0]["content"].split("\n", 1)[1])
        expected = [{"tool_name": name, "result": asdict(MEASUREMENTS[name])} for name in (first, second)]
        expected[0]["display_values"] = {
            "total_memory_bytes": "16.00 GiB", "used_memory_bytes": "6.00 GiB",
            "available_memory_bytes": "10.00 GiB",
        }
        self.assertEqual(notes["diagnostic_results"], json.loads(json.dumps(expected)))
        self.assertEqual(self.responses.call_count, 5)
        self.collectors[first].assert_called_once_with()
        self.collectors[second].assert_called_once_with()
        self.click("new-session")
        self.assert_measurements()
        self.assertFalse(self.app.chat_message)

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
        self.assertEqual({tool["name"] for tool in first["tools"]}, set(MEASUREMENTS))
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
        self.assert_measurements()

    def test_collection_failure_is_visible_without_recording_a_measurement(self):
        self.collect.return_value = FAILED_MEASUREMENT
        self.responses.side_effect = [tool_request(), assistant_reply("Let's keep troubleshooting manually.")]
        self.submit_problem()
        self.click(self.consent_button("Allow diagnostic").key)

        self.collect.assert_called_once_with()
        self.assert_function_output(asdict(FAILED_MEASUREMENT))
        self.assertIn(FAILED_MEASUREMENT.error, self.visible_text())
        self.assertIn("Let's keep troubleshooting manually.", self.visible_text())
        self.assert_measurements()
        self.assertFalse(self.app.metric)

    def test_unconfirmed_call_pairing_cancels_before_collection(self):
        self.responses.return_value = tool_request()
        self.submit_problem()
        with patch("ai_service.PendingDiagnostic.matches_native_call", return_value=False):
            self.click(self.consent_button("Allow diagnostic").key)
        self.assert_no_collection()
        self.assert_measurements()
        self.assert_no_consent_buttons()
        self.assertEqual(self.responses.call_count, 1)
        self.assertTrue(self.app.error)

    def test_malformed_collector_result_does_not_reach_the_model_or_diagnostic_history(self):
        name = "get_system_info"
        self.collectors[name].return_value = {"private_field": "unexpected collector detail"}
        self.responses.side_effect = [tool_request(name=name), assistant_reply("Continue with a manual check.")]
        self.submit_problem("Check my system specifications.")
        self.click(self.consent_button("Allow diagnostic").key)

        self.collectors[name].assert_called_once_with()
        output = self.responses.call_args.kwargs["input"][-1]["output"]
        self.assertEqual(json.loads(output)["status"], "error")
        self.assertNotIn("private_field", output)
        self.assertNotIn("unexpected collector detail", self.visible_text())
        self.assert_measurements()
        self.assert_no_consent_buttons()

    def test_partial_diagnostic_displays_and_keeps_the_available_measurements(self):
        name = "get_system_info"
        partial = replace(
            SYSTEM_INFO,
            status="partial",
            gpu_models=None,
            error="Some measurements were unavailable.",
        )
        self.collectors[name].return_value = partial
        self.responses.side_effect = [tool_request(name=name), assistant_reply("Graphics details were unavailable.")]

        self.submit_problem("Check my system specifications.")
        self.click(self.consent_button("Allow diagnostic").key)

        self.assert_function_output(asdict(partial))
        self.assertIn("Partial result", self.visible_text())
        self.assertIn("Example CPU", self.visible_text())
        self.assertIn("Graphics models · Unavailable", self.visible_text())
        record, = self.live_memory.diagnostic_results
        self.assertEqual(record.tool_name, name)
        self.assertEqual(record.result.as_payload(), asdict(partial))

    def test_api_failure_keeps_measurement_and_later_reply_receives_it_as_context(self):
        self.responses.side_effect = [
            tool_request(),
            RuntimeError("internal client error"),
            assistant_reply("The approved measurement showed 32 GiB available."),
        ]
        self.submit_problem()
        self.click(self.consent_button("Allow diagnostic").key)
        self.assert_measurements("check_disk_space")
        self.assertTrue(self.app.metric)
        self.assertTrue(self.app.error)
        self.assertNotIn("internal client error", self.visible_text())
        self.assert_no_consent_buttons()

        self.app.run()
        self.collect.assert_called_once_with()
        self.assertEqual(self.responses.call_count, 2)
        self.submit_problem("Can you explain what that diagnostic measured?")
        notes = json.loads(self.responses.call_args.kwargs["input"][0]["content"].split("\n", 1)[1])
        self.assertEqual(notes["diagnostic_results"], [{
            "tool_name": "check_disk_space",
            "result": asdict(MEASUREMENT),
            "display_values": {
                "total_bytes": "128.00 GiB", "used_bytes": "96.00 GiB", "available_bytes": "32.00 GiB",
            },
        }])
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
        self.assert_measurements("check_disk_space")
        self.consent_button("Allow diagnostic")
        consent_id = self.app.session_state.pending_diagnostic.consent_id

        self.click("new-session")
        self.assert_measurements()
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
        self.assert_no_collection()
        self.assertEqual(self.responses.call_count, 1)
        self.assert_measurements()

    def test_unsupported_ai_request_never_offers_consent_or_executes(self):
        self.responses.side_effect = [
            tool_request(name="read_files"),
            tool_request(name="check_network_status", arguments='{"destination":"example.invalid"}'),
        ]
        for request_count in (1, 2):
            with self.subTest(request_count=request_count):
                self.submit_problem()
                self.assertTrue(self.app.error)
                self.assert_no_consent_buttons()
                self.assert_no_collection()
                self.assertEqual(self.responses.call_count, request_count)
                self.assert_measurements()
