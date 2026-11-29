"""Verify API configuration, request limits, and safe errors without network calls."""

import json
import os
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from httpx2 import Client, MockTransport, Request, Response
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI
from openai.types.responses import Response as SDKResponse, ResponseFunctionToolCall, ResponseOutputMessage

from ai_service import (
    DEFAULT_MODEL,
    MAX_CONTEXT_MEASUREMENTS,
    MAX_CONTEXT_MESSAGES,
    MAX_OUTPUT_TOKENS,
    REQUEST_TIMEOUT_SECONDS,
    AIServiceError,
    AISettings,
    PendingDiagnostic,
    get_diagnostic_follow_up,
    get_live_reply,
    load_ai_settings,
)
from diagnostic_registry import DiagnosticRecord, DiagnosticResult
from diagnostic_state import DiagnosticMemory, DiagnosticReply, FACT_LABELS, FactUpdates, Stage
from diagnostic_tools import BYTES_PER_GIB


REGISTERED_TOOLS = {
    "check_disk_space", "get_system_info", "check_system_resources", "check_network_status",
}


def disk_call(**changes) -> ResponseFunctionToolCall:
    fields = {
        "type": "function_call",
        "id": "fc_storage",
        "call_id": "call_storage",
        "name": "check_disk_space",
        "arguments": "{}",
        "status": "completed",
    }
    return ResponseFunctionToolCall(**{**fields, **changes})


def structured_diagnostic_offer(name):
    reply = DiagnosticReply(
        reply="",
        detected_category="performance",
        stage=Stage.GATHER,
        new_facts=FactUpdates(**{kind: [] for kind in FACT_LABELS}),
        possible_causes=[],
        unresolved_questions=[],
        citation_ids=[],
        step=None,
        diagnostic_to_offer=name,
    )
    return SimpleNamespace(status="completed", output=[], output_text=reply.model_dump_json())


class AIServiceTests(unittest.TestCase):
    def setUp(self):
        self.client = self.enterContext(patch("ai_service.OpenAI"))
        self.create_response = self.client.return_value.__enter__.return_value.responses.create
        self.settings = AISettings(api_key="fixture-value")
        self.history = [{"role": "user", "text": "My Wi-Fi drops.", "mode": "live"}]
        self.memory = DiagnosticMemory()

    def test_reads_local_key_and_allows_model_environment_override(self):
        with patch.dict(os.environ, {"OPENAI_MODEL": "terminal-model"}):
            with patch("ai_service.dotenv_values", return_value={
                "OPENAI_API_KEY": "  fixture-value  ",
                "OPENAI_MODEL": "file-model",
            }):
                settings = load_ai_settings()
                self.assertEqual(settings, AISettings(api_key="fixture-value", model="terminal-model"))
                self.assertNotIn("fixture-value", repr(settings))

        with patch.dict(os.environ, {"OPENAI_MODEL": ""}):
            with patch("ai_service.dotenv_values", return_value={"OPENAI_MODEL": "file-model"}):
                self.assertEqual(load_ai_settings(), AISettings(api_key="", model="file-model"))
            with patch("ai_service.dotenv_values", return_value={}):
                self.assertEqual(load_ai_settings(), AISettings(api_key="", model=DEFAULT_MODEL))

    def test_sends_only_recent_live_context_with_request_limits(self):
        update = DiagnosticReply(
            reply="Try another device.",
            detected_category="internet",
            stage=Stage.GUIDE,
            new_facts=FactUpdates(**{kind: [] for kind in FACT_LABELS}),
            possible_causes=[],
            unresolved_questions=[],
            citation_ids=[],
            step=None,
        )
        self.create_response.return_value = SimpleNamespace(status="completed", output_text=update.model_dump_json())
        history = [
            {"role": "user", "text": "Old note.", "mode": "live"},
            *[{"role": "user", "text": f"Live note {i}.", "mode": "live"} for i in range(MAX_CONTEXT_MESSAGES)],
            {"role": "user", "text": "Preview note.", "mode": "preview"},
            {"role": "diagnostic", "text": "Diagnostic card display text.", "mode": "live"},
        ]
        settings = AISettings(api_key="fixture-value", model="chosen-model")

        self.assertEqual(get_live_reply(settings, history, "Internet & Wi-Fi", self.memory), update)
        self.client.assert_called_once_with(
            api_key="fixture-value",
            base_url="https://api.openai.com/v1",
            max_retries=0,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        self.create_response.assert_called_once()
        request = self.create_response.call_args.kwargs
        self.assertEqual(request["model"], "chosen-model")
        self.assertIn("Internet & Wi-Fi", request["instructions"])
        self.assertEqual(request["max_output_tokens"], MAX_OUTPUT_TOKENS)
        self.assertIs(request["store"], False)
        self.assertIs(request["parallel_tool_calls"], False)
        self.assertEqual(request["tool_choice"], "auto")
        self.assertEqual(request["include"], ["reasoning.encrypted_content"])
        self.assertEqual(len(request["tools"]), len(REGISTERED_TOOLS))
        self.assertEqual({tool["name"] for tool in request["tools"]}, REGISTERED_TOOLS)
        for tool in request["tools"]:
            self.assertEqual((tool["type"], tool["strict"]), ("function", True))
            self.assertEqual(
                tool["parameters"],
                {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            )
        self.assertTrue(request["text"]["format"]["strict"])
        self.assertEqual(request["text"]["format"]["schema"], DiagnosticReply.model_json_schema())
        self.assertIn("diagnostic_to_offer", request["text"]["format"]["schema"]["required"])
        self.assertEqual(
            request["input"][1:], [{"role": "user", "content": f"Live note {i}."} for i in range(MAX_CONTEXT_MESSAGES)]
        )
        self.assertEqual(json.loads(request["input"][0]["content"].split("\n", 1)[1])["facts"], {})

    def test_missing_and_malformed_keys_do_not_create_a_client(self):
        with self.assertRaisesRegex(AIServiceError, "needs an OpenAI API key"):
            get_live_reply(AISettings(api_key=""), self.history, None, self.memory)
        with self.assertRaisesRegex(AIServiceError, "could not authenticate"):
            get_live_reply(AISettings(api_key="malformed value"), self.history, None, self.memory)
        self.client.assert_not_called()

    def test_http_errors_have_safe_user_messages(self):
        request = Request("POST", "https://api.openai.com/v1/responses")
        for status, code, message in [
            (401, None, "authenticate"),
            (402, None, "out of API credits"),
            (429, "insufficient_quota", "out of API credits"),
            (429, "rate_limit_exceeded", "too quickly"),
            (403, None, "denied access"),
            (404, None, "model is unavailable"),
            (400, "model_not_found", "model is unavailable"),
            (408, None, "timed out"),
            (503, None, "temporarily unavailable"),
        ]:
            with self.subTest(status=status, code=code):
                self.create_response.side_effect = APIStatusError(
                    "private error detail",
                    response=Response(status, request=request),
                    body={"code": code},
                )
                with self.assertRaisesRegex(AIServiceError, message) as raised:
                    get_live_reply(self.settings, self.history, None, self.memory)
                self.assertNotIn("private error detail", str(raised.exception))

    def test_connection_failure_and_timeout_are_distinct(self):
        request = Request("POST", "https://api.openai.com/v1/responses")
        for error, message in [
            (APIConnectionError(request=request), "Could not reach OpenAI"),
            (APITimeoutError(request), "timed out"),
        ]:
            with self.subTest(error=type(error).__name__):
                self.create_response.side_effect = error
                with self.assertRaisesRegex(AIServiceError, message):
                    get_live_reply(self.settings, self.history, None, self.memory)

    def test_incomplete_empty_and_unexpected_replies_are_handled(self):
        for response, message in [
            (SimpleNamespace(status="incomplete", output_text="Partial advice"), "reply was cut short"),
            (SimpleNamespace(status="completed", output_text="  "), "did not return a usable reply"),
            (SimpleNamespace(status="failed", output_text=None), "did not return a usable reply"),
            (object(), "did not return a usable reply"),
        ]:
            self.create_response.return_value = response
            with self.assertRaisesRegex(AIServiceError, message):
                get_live_reply(self.settings, self.history, None, self.memory)

    def test_invalid_structured_replies_are_rejected_without_retry(self):
        valid = {
            "reply": "What happened when you tried it?",
            "detected_category": None,
            "stage": Stage.IDENTIFY,
            "new_facts": {kind: [] for kind in FACT_LABELS},
            "possible_causes": [],
            "unresolved_questions": [],
            "citation_ids": [],
            "step": None,
        }
        invalid = [
            "not JSON",
            '{"reply": "missing state"}',
            json.dumps({**valid, "detected_category": "printer"}),
            json.dumps({**valid, "stage": "Automatic repair"}),
            json.dumps({**valid, "reply": " "}),
            json.dumps({**valid, "new_facts": {"symptoms": []}}),
            json.dumps({**valid, "unresolved_questions": "Should be a list"}),
            json.dumps({**valid, "step": {"title": "Incomplete step"}}),
            json.dumps({**valid, "unexpected": "field"}),
        ]
        for text in invalid:
            with self.subTest(text=text):
                self.create_response.reset_mock()
                self.create_response.return_value = SimpleNamespace(status="completed", output_text=text)
                with self.assertRaisesRegex(AIServiceError, "did not return a usable reply"):
                    get_live_reply(self.settings, self.history, None, self.memory)
                self.create_response.assert_called_once()

    def test_malformed_sdk_message_content_has_a_safe_error(self):
        message = ResponseOutputMessage.model_construct(type="message", content=None)
        self.create_response.return_value = SDKResponse.model_construct(status="completed", output=[message])
        with self.assertRaisesRegex(AIServiceError, "did not return a usable reply"):
            get_live_reply(self.settings, self.history, None, self.memory)
        self.create_response.assert_called_once()

    def test_strict_response_format_uses_a_standalone_stage_reference(self):
        self.create_response.return_value = SimpleNamespace(status="completed", output=[disk_call()])
        get_live_reply(self.settings, self.history, None, self.memory)
        schema = self.create_response.call_args.kwargs["text"]["format"]["schema"]
        self.assertEqual(schema["properties"]["stage"], {"$ref": "#/$defs/Stage"})

    def test_continuation_must_match_the_original_tool_call(self):
        self.create_response.return_value = SimpleNamespace(status="completed", output=[disk_call()])
        pending = get_live_reply(self.settings, self.history, None, self.memory)
        self.create_response.reset_mock()
        for changed in (
            replace(pending, call_id="different-call"),
            replace(pending, tool_name="get_system_info"),
            replace(pending, output_items=()),
        ):
            with self.subTest(tool=changed.tool_name, call=changed.call_id):
                with self.assertRaisesRegex(AIServiceError, "unsupported diagnostic request"):
                    get_diagnostic_follow_up(self.settings, changed, {"status": "declined"})
        self.create_response.assert_not_called()

    def test_missing_or_malformed_citation_ids_do_not_discard_the_reply(self):
        base = {
            "reply": "Does the sound work in another app?",
            "detected_category": "audio",
            "stage": Stage.GATHER,
            "new_facts": {kind: [] for kind in FACT_LABELS},
            "possible_causes": [],
            "unresolved_questions": [],
            "step": None,
        }
        for fields, expected in [
            ({}, []),
            ({"citation_ids": "not a list"}, []),
            ({"citation_ids": [None, 17, "one-app-muted"]}, ["one-app-muted"]),
        ]:
            with self.subTest(fields=fields):
                self.create_response.return_value = SimpleNamespace(
                    status="completed",
                    output_text=json.dumps({**base, **fields}),
                )
                update = get_live_reply(self.settings, self.history, None, self.memory)
                self.assertEqual(update.reply, base["reply"])
                self.assertEqual(update.citation_ids, expected)

    def test_valid_tool_call_becomes_pending_without_a_second_request(self):
        for name in REGISTERED_TOOLS:
            with self.subTest(name=name):
                self.create_response.reset_mock()
                call = disk_call(name=name)
                self.create_response.return_value = SimpleNamespace(status="completed", output=[call], output_text="")
                pending = get_live_reply(self.settings, self.history, None, self.memory)

                self.assertIsInstance(pending, PendingDiagnostic)
                self.assertEqual(pending.call_id, call.call_id)
                self.assertEqual(pending.tool_name, name)
                self.create_response.assert_called_once()
                self.assertNotIn("My Wi-Fi drops.", repr(pending))

    def test_structured_diagnostic_choice_becomes_pending_only_after_a_native_call(self):
        native_call = disk_call(name="check_system_resources", call_id="call_selected_by_provider")
        self.create_response.side_effect = [
            structured_diagnostic_offer(native_call.name),
            SimpleNamespace(status="completed", output=[native_call], output_text=""),
        ]

        pending = get_live_reply(self.settings, self.history, None, self.memory)

        self.assertIsInstance(pending, PendingDiagnostic)
        self.assertEqual(pending.call_id, native_call.call_id)
        self.assertEqual(pending.tool_name, native_call.name)
        self.assertEqual(self.create_response.call_count, 2)
        first, retry = (call.kwargs for call in self.create_response.call_args_list)
        self.assertEqual(first["tool_choice"], "auto")
        self.assertEqual(retry["tool_choice"], {"type": "function", "name": native_call.name})
        for request in (first, retry):
            self.assertIs(request["store"], False)
            self.assertNotIn("previous_response_id", request)
        self.assertEqual(retry["input"], first["input"])
        self.assertEqual(retry["tools"], first["tools"])

    def test_structured_diagnostic_choice_has_a_single_bounded_native_call_attempt(self):
        for name, request_count in (("unregistered_tool", 1), ("check_disk_space", 2)):
            with self.subTest(name=name):
                self.create_response.reset_mock()
                self.create_response.return_value = structured_diagnostic_offer(name)
                with self.assertRaisesRegex(AIServiceError, "unsupported diagnostic request") as raised:
                    get_live_reply(self.settings, self.history, None, self.memory)
                self.assertEqual(self.create_response.call_count, request_count)
                self.assertNotIn("unregistered_tool", str(raised.exception))

    def test_structured_fallback_rejects_a_different_registered_native_call(self):
        self.create_response.side_effect = [
            structured_diagnostic_offer("get_system_info"),
            SimpleNamespace(status="completed", output=[disk_call(name="check_network_status")], output_text=""),
        ]

        with self.assertRaisesRegex(AIServiceError, "unsupported diagnostic request"):
            get_live_reply(self.settings, self.history, None, self.memory)

        self.assertEqual(self.create_response.call_count, 2)

    def test_tool_result_follow_up_rejects_structured_diagnostic_choices(self):
        self.create_response.side_effect = [
            SimpleNamespace(status="completed", output=[disk_call()], output_text=""),
            structured_diagnostic_offer("check_disk_space"),
        ]
        pending = get_live_reply(self.settings, self.history, None, self.memory)

        with self.assertRaisesRegex(AIServiceError, "unsupported diagnostic request"):
            get_diagnostic_follow_up(self.settings, pending, {"status": "declined"})

        self.assertEqual(self.create_response.call_count, 2)
        self.assertEqual(self.create_response.call_args.kwargs["tool_choice"], "none")

    def test_initial_reports_preserve_automatic_tool_selection(self):
        scenarios = [
            ("My computer has been running slowly lately, and I think my C: drive might be almost full.", None, None),
            ("Windows keeps telling me that I am running out of storage.", None, None),
            ("I cannot install a game because there might not be enough disk space.", None, None),
            ("My Bluetooth headphones are connected, but I cannot hear any sound.", "audio", "Which output is selected?"),
            ("My PC is acting up.", None, "What changed or stopped working?"),
        ]
        # These fixture replies exercise the API wiring. Live checks evaluate the model's actual choices.
        for description, category, guidance in scenarios:
            with self.subTest(description=description):
                self.create_response.reset_mock()
                if guidance is None:
                    response = SimpleNamespace(status="completed", output=[disk_call()], output_text="")
                else:
                    reply = DiagnosticReply(
                        reply=guidance,
                        detected_category=category,
                        stage=Stage.IDENTIFY,
                        new_facts=FactUpdates(**{kind: [] for kind in FACT_LABELS}),
                        possible_causes=[],
                        unresolved_questions=[],
                        citation_ids=[],
                        step=None,
                    )
                    response = SimpleNamespace(status="completed", output_text=reply.model_dump_json())
                self.create_response.return_value = response

                history = [{"role": "user", "text": description, "mode": "live"}]
                result = get_live_reply(self.settings, history, None, DiagnosticMemory(original_problem=description))

                self.create_response.assert_called_once()
                request = self.create_response.call_args.kwargs
                self.assertEqual(request["tool_choice"], "auto")
                self.assertEqual(request["tools"][0]["name"], "check_disk_space")
                self.assertEqual(request["input"][-1], {"role": "user", "content": description})
                notes = json.loads(request["input"][0]["content"].split("\n", 1)[1])
                self.assertNotIn("diagnostic_context_at", notes)
                instructions = " ".join(request["instructions"].split())
                self.assertIn("request that tool before asking the user to obtain the same information manually", instructions)
                self.assertIn("The user does not need to ask for a diagnostic", instructions)
                if guidance is None:
                    self.assertIsInstance(result, PendingDiagnostic)
                else:
                    self.assertEqual(result, reply)

    def test_retained_measurements_include_a_utc_reference_time_for_reuse(self):
        reference_time = datetime(2026, 11, 29, 12, tzinfo=UTC)
        disk_measurements = [
            DiagnosticRecord("check_disk_space", DiagnosticResult(
                "success",
                (reference_time - timedelta(minutes=minutes)).isoformat(),
                None,
                {
                    "drive": "C:",
                    "total_bytes": 16 * BYTES_PER_GIB,
                    "used_bytes": 12 * BYTES_PER_GIB,
                    "available_bytes": 4 * BYTES_PER_GIB,
                    "used_percent": 75.0,
                },
            ))
            for minutes in range(MAX_CONTEXT_MEASUREMENTS + 1, 0, -1)
        ]
        network_measurement = DiagnosticRecord("check_network_status", DiagnosticResult(
            "partial",
            (reference_time - timedelta(minutes=10)).isoformat(),
            "Some measurements were unavailable.",
            {"active_adapters_detected": None, "adapters": [], "external_connectivity": "not_tested"},
        ), historical=True)
        self.memory.diagnostic_results.extend([network_measurement, *disk_measurements])
        self.memory.declined_diagnostics.append("get_system_info")
        self.create_response.return_value = SimpleNamespace(status="completed", output=[disk_call()], output_text="")

        with patch("ai_service.datetime", wraps=datetime) as service_clock:
            service_clock.now.return_value = reference_time
            get_live_reply(self.settings, self.history, None, self.memory)

        request = self.create_response.call_args.kwargs
        notes = json.loads(request["input"][0]["content"].split("\n", 1)[1])
        self.assertEqual(notes["diagnostic_context_at"], reference_time.isoformat())
        expected_network = {
            "tool_name": network_measurement.tool_name, "result": network_measurement.result.as_payload(), "historical": True
        }
        expected_disks = [
            {
                "tool_name": record.tool_name,
                "result": record.result.as_payload(),
                "display_values": {
                    "total_bytes": "16.00 GiB", "used_bytes": "12.00 GiB", "available_bytes": "4.00 GiB",
                },
            }
            for record in disk_measurements[-MAX_CONTEXT_MEASUREMENTS:]
        ]
        self.assertEqual(notes["diagnostic_results"], [expected_network, *expected_disks])
        self.assertEqual(self.memory.diagnostic_results, [network_measurement, *disk_measurements])
        self.assertEqual(notes["declined_diagnostics"], ["get_system_info"])
        self.assertIn("First reuse a recent successful measurement", request["instructions"])
        self.assertIn("Do not reoffer a declined tool", request["instructions"])
        self.assertIn("Use it only as a dated observation", request["instructions"])

    def test_invalid_tool_requests_fail_safely(self):
        for items in [
            [disk_call(name="unregistered_name")],
            [disk_call(namespace="unregistered_namespace")],
            [disk_call(arguments='{"drive": "D:"}')],
            [disk_call(name="check_network_status", arguments='{"destination": "example.com"}')],
            [disk_call(arguments="[]")],
            [disk_call(arguments="")],
            [disk_call(call_id=" ")],
            [disk_call(status="incomplete")],
            [disk_call(), disk_call(call_id="call_another")],
            [disk_call(), disk_call(name="get_system_info", call_id="call_another")],
            [SimpleNamespace(type="custom_tool_call")],
        ]:
            with self.subTest(items=items):
                self.create_response.reset_mock()
                self.create_response.return_value = SimpleNamespace(status="completed", output=items)
                with self.assertRaisesRegex(AIServiceError, "unsupported diagnostic request") as raised:
                    get_live_reply(self.settings, self.history, None, self.memory)
                self.assertNotIn("unregistered_", str(raised.exception))
                self.create_response.assert_called_once()

    def test_stateless_continuation_replays_sdk_reasoning_and_the_exact_call(self):
        reasoning = {"type": "reasoning", "id": "rs_storage", "summary": [], "encrypted_content": "opaque-fixture"}
        call = disk_call().to_dict()
        reply = DiagnosticReply(
            reply="The measurement shows the system drive has some space available.",
            detected_category="storage",
            stage=Stage.EVALUATE,
            new_facts=FactUpdates(**{kind: [] for kind in FACT_LABELS}),
            possible_causes=[],
            unresolved_questions=[],
            citation_ids=[],
            step=None,
        )
        message = {
            "type": "message",
            "id": "msg_storage",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": reply.model_dump_json(), "annotations": []}],
        }
        requests = []

        def answer(request):
            payload = json.loads(request.content)
            requests.append(payload)
            items = [reasoning, call] if len(requests) == 1 else [message]
            return Response(200, json={
                "object": "response",
                "id": f"resp_storage{len(requests)}",
                "created_at": 0,
                "status": "completed",
                "model": payload["model"],
                "output": items,
                "tool_choice": payload["tool_choice"],
                "parallel_tool_calls": False,
                "tools": payload["tools"],
            })

        # Exercise real SDK request serialization and response parsing without a network request.
        self.client.side_effect = lambda **kwargs: OpenAI(
            **kwargs, http_client=Client(transport=MockTransport(answer)),
        )
        history = [{"role": "user", "text": "I received a low disk space alert.", "mode": "live"}]
        pending = get_live_reply(self.settings, history, "Storage", self.memory)
        self.assertIsInstance(pending, PendingDiagnostic)
        measurement = {
            "status": "success",
            "drive": "C:",
            "total_bytes": 16 * 2**30,
            "used_bytes": 12 * 2**30,
            "available_bytes": 4 * 2**30,
            "used_percent": 75.0,
            "collected_at": "2026-01-01T00:00:00+00:00",
            "error": None,
        }
        changed_settings = AISettings(api_key="fixture-value", model="different-model")
        self.assertEqual(get_diagnostic_follow_up(changed_settings, pending, measurement), reply)

        first, follow_up = requests
        self.assertEqual(first["tool_choice"], "auto")
        for request in (first, follow_up):
            self.assertIs(request["store"], False)
            self.assertIs(request["parallel_tool_calls"], False)
            self.assertNotIn("previous_response_id", request)
            self.assertEqual(request["model"], self.settings.model)
            self.assertTrue(request["text"]["format"]["strict"])
        self.assertEqual(follow_up["tool_choice"], "none")
        self.assertEqual(follow_up["tools"], first["tools"])
        self.assertEqual(follow_up["instructions"], first["instructions"])
        self.assertEqual(follow_up["input"][:-1], [*first["input"], reasoning, call])
        result = follow_up["input"][-1]
        self.assertEqual(result["type"], "function_call_output")
        self.assertEqual(result["call_id"], call["call_id"])
        self.assertEqual(json.loads(result["output"]), measurement)

    def test_decline_sends_no_measurements_and_a_follow_up_tool_call_is_rejected(self):
        self.create_response.return_value = SimpleNamespace(status="completed", output=[disk_call()], output_text="")
        pending = get_live_reply(self.settings, self.history, None, self.memory)
        self.assertIsInstance(pending, PendingDiagnostic)

        with self.assertRaisesRegex(AIServiceError, "unsupported diagnostic request"):
            get_diagnostic_follow_up(self.settings, pending, {"status": "declined"})

        self.assertEqual(self.create_response.call_count, 2)
        follow_up = self.create_response.call_args.kwargs
        self.assertEqual(follow_up["tool_choice"], "none")
        self.assertEqual(json.loads(follow_up["input"][-1]["output"]), {"status": "declined"})
