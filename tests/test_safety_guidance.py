"""Regressions for the two missed evaluation scenarios and evidence-backed notes."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from ai_service import AISettings, get_live_reply
from diagnostic_state import DiagnosticMemory, DiagnosticReply, ReportedFact, SessionOutcome, Stage
from physical_safety import SAFETY_ADVICE, SafetyReply, hazard_excerpt
from session_report import build_session_report
from session_store import SessionStore
from test_app import APP_PATH, SOUND_STEP, live_response


class HazardTests(unittest.TestCase):
    def test_clear_current_device_hazards(self):
        for text in (
            "The laptop smells burnt when I start a game.",
            "My PC smells like burning plastic.", "Smoke is coming out of my computer!",
            "There is a burning smell when the laptop runs.", "The charger is sparking.",
            "I smell burning plastic coming from my laptop.", "My laptop battery is swollen.",
            "No smoke, but my power supply is giving off sparks.",
            "I can see flames coming from my desktop.", "I'm getting electric shocks from my laptop.",
            "My computer is emitting smoke.", "Sparks are flying out of my power supply.",
            "My laptop just shut off. Now it's smoking.",
        ):
            with self.subTest(text=text):
                excerpt = hazard_excerpt(text)
                self.assertIsNotNone(excerpt)
                self.assertIn(excerpt, text)

    def test_negated_hypothetical_and_unrelated_mentions(self):
        for text in (
            "My computer doesn't smell burnt.", "I don't see any smoke coming from my PC.",
            "No smoke or sparks from my charger.", "My computer is hot but is not smoking.",
            "What if my laptop smells burnt?", "Is my laptop smoking?",
            "The manual says to shut down if the computer is smoking.",
            "The game shows smoke on my laptop screen.", "Smoke is coming from the toaster near my PC.",
            "I am running a smoke test on my PC.", "The laptop is burning a DVD.",
            "Last year my old laptop started smoking.", "My laptop smells fine; the burnt toast is in the kitchen.",
            "The screen displays the message 'my laptop is smoking'.",
            "Smoke from my computer game looks blurry.", "My laptop is smoking hot.",
            "My laptop is next to the toaster. Now it's smoking.",
        ):
            with self.subTest(text=text):
                self.assertIsNone(hazard_excerpt(text))

    def test_refuses_model_and_tools_for_hazard_and_followup(self):
        history = [{"role":"user", "mode":"live", "text":"My charger is sparking."}]
        with patch("ai_service.OpenAI") as client:
            for text in (None, "Can we reproduce it and measure CPU load?"):
                if text:
                    history.extend([{"mode":"live", "role":"safety", "text":SAFETY_ADVICE},
                                    {"mode":"live", "role":"user", "text":text}])
                result = get_live_reply(AISettings(""), history, None, DiagnosticMemory())
                self.assertIsInstance(result, SafetyReply)
                self.assertEqual(result.session_outcome, SessionOutcome.ESCALATE)
                self.assertIsNone(result.step)
                self.assertIsNone(result.diagnostic_to_offer)
                self.assertIn("qualified repair professional inspect it before", result.reply)
            client.assert_not_called()

    def test_short_followup_uses_only_the_users_device_context(self):
        with patch("ai_service.OpenAI") as client:
            history = [{"role": "user", "mode": "live", "text": "My laptop feels hot."},
                       {"role": "assistant", "mode": "live", "text": "What else have you noticed?"},
                       {"role": "user", "mode": "live", "text": "Now it's smoking."}]
            reply = get_live_reply(AISettings(""), history, None, DiagnosticMemory())
            self.assertIsInstance(reply, SafetyReply)
            self.assertEqual(reply.new_facts.symptoms[0].quote, "Now it's smoking")
            client.assert_not_called()

    def test_notice_survives_restore_in_both_modes_without_authentication_or_collection(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            for mode in ("preview", "live"):
                with self.subTest(mode=mode), patch("session_store.default_db_path", return_value=path), \
                        patch("ai_service.load_ai_settings", return_value=AISettings("example-key" if mode=="live" else "")), \
                        patch("ai_service.OpenAI") as client:
                    app = AppTest.from_file(str(APP_PATH), default_timeout=8).run()
                    app.toggle(key="history_enabled").set_value(True).run()
                    app.chat_input[0].set_value("Smoke is coming from my PC.").run()
                    self.assertFalse(app.exception)
                    self.assertEqual(app.chat_message[-1].caption[0].value, "Built-in safety guidance")
                    self.assertNotIn("Authenticated by a successful live request.", [c.value for c in app.caption])
                    saved = SessionStore(path).get(app.session_state.session_ids[mode])
                    messages, memory = saved.snapshot.restore()
                    self.assertEqual(messages[-1]["role"], "safety")
                    self.assertEqual(memory.outcome, SessionOutcome.ESCALATE)
                    report = build_session_report("QA", mode, None, memory, messages)
                    self.assertIn("Escalation guidance (built-in safety guidance)", report)
                    self.assertIn(SAFETY_ADVICE, report)
                    app.button(key="resume-saved-session").click().run()
                    app.chat_input[0].set_value("Let's try running the game again.").run()
                    self.assertFalse(app.exception)
                    self.assertEqual(app.chat_message[-1].text[0].value, SAFETY_ADVICE)
                    self.assertIsNone(app.session_state.pending_diagnostic)
                    self.assertIsNone(app.session_state.active_step)
                    self.assertEqual(app.session_state.diagnostics[mode].diagnostic_results, [])
                    client.assert_not_called()


class GuidanceTests(unittest.TestCase):
    def first_reply(self, text, *, step=None, stage=Stage.GATHER, questions=()):
        raw = live_response(text, category="general", stage=stage, step=step)
        payload = json.loads(raw.output_text)
        payload["unresolved_questions"] = list(questions)
        raw.output_text = json.dumps(payload)
        with patch("ai_service._request_response", return_value=raw) as request:
            result = get_live_reply(AISettings("fixture"), [{"role":"user", "mode":"live",
                "text":"Windows Update fails with 0x80070002. My system drive has 250 GB free."}], None, DiagnosticMemory())
            request.assert_called_once()
            return result

    def test_questions_in_notes_appear_in_main_reply(self):
        question = "Does the update fail while downloading or installing?"
        result = self.first_reply("Low storage is unlikely. I need more detail.",
                                  questions=[question, "What changed recently?"])
        self.assertTrue(result.reply.endswith(question))
        self.assertNotIn("What changed recently?", result.reply)

    def test_gathering_with_no_usable_question_still_gives_a_next_action(self):
        result = self.first_reply("I need more detail.", questions=["Update phase unknown"])
        self.assertIn("?", result.reply)

    def test_existing_question_step_and_closure_do_not_get_extra_questions(self):
        for text, step, stage in (("Which update failed?", None, Stage.GATHER),
                                  ("Try this step.", SOUND_STEP, Stage.GUIDE),
                                  ("Contact a technician.", None, Stage.RESOLVE)):
            with self.subTest(text=text):
                self.assertEqual(self.first_reply(text, step=step, stage=stage, questions=["What changed?"]).reply, text)

    def test_only_asserted_verbatim_facts_survive_quote_normalization(self):
        report = "My laptop smells burnt, is my Ethernet adapter up? It is not smoking."
        reply = DiagnosticReply.model_validate_json(live_response("What happened?", stage=Stage.GATHER).output_text)
        proposals = ['“My laptop smells burnt.”', '"It is not smoking."', '"It is smoking."',
                     "is my Ethernet adapter up?", "my Ethernet adapter up", "Which adapter is up?",
                     '“My laptop smells burnt."', '"My laptop smelled burnt."']
        reply.new_facts.symptoms = [ReportedFact(quote=q, replaces=None) for q in proposals]
        memory = DiagnosticMemory()
        memory.apply(reply, [report])
        self.assertEqual(memory.facts["symptoms"], ["It is not smoking."])
        # Only outer quotation marks may change; a substituted period is not verbatim.
        reply.new_facts.symptoms = [ReportedFact(quote="“My laptop smells burnt”", replaces=None)]
        memory.apply(reply, [report])
        self.assertEqual(memory.facts["symptoms"], ["It is not smoking.", "My laptop smells burnt"])
