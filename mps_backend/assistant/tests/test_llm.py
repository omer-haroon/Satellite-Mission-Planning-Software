import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import requests
from django.test import SimpleTestCase, TestCase, override_settings

from assistant import facts as F, llm
from telemetry.models import Satellite

from .helpers import load_demo

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)


def reply(text):
    r = MagicMock()
    r.raise_for_status.return_value = None
    r.json.return_value = {"message": {"role": "assistant", "content": text}}
    return r


class GroundingTests(SimpleTestCase):
    FACTS = json.dumps({"battery": {"min": 6.57, "max": 8.55}, "packets": 5400, "t": "18:13:50 UTC", "sat": "SAT-01"})

    def test_numbers_from_the_facts_pass_even_when_rounded(self):
        text = "SAT-01 sent 5400 packets; battery 6.6 to 8.55 V; low at 18:13:50 UTC."
        self.assertEqual(llm.ungrounded_numbers(text, self.FACTS), [])

    def test_invented_numbers_are_caught(self):
        bad = llm.ungrounded_numbers("Battery fell to 5.1 V and 77 packets were lost.", self.FACTS)
        self.assertEqual(set(bad), {"5.1", "77"})


class ViewTests(TestCase):
    def setUp(self):
        p = patch("django.utils.timezone.now", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)
        load_demo(seconds=900, seed=21, end=NOW, forced=[("high_temp", 300)])
        self.facts = F.build_facts(F.parse_question("today", NOW), NOW)

    def test_llm_view_is_compact_and_readable(self):
        view = llm.llm_view(self.facts)
        text = json.dumps(view)
        self.assertNotIn("T11:", text)                  # no raw ISO timestamps
        self.assertIn("UTC", text)
        self.assertNotIn("generated_at", view)
        self.assertEqual(len(view["window"]), 2)

    def test_template_summary_mentions_the_key_facts(self):
        text = llm.template_summary(self.facts)
        self.assertIn("SAT-01", text)
        self.assertIn("TEMP_HIGH", text)
        self.assertIn("AI detection found", text)
        self.assertEqual(llm.ungrounded_numbers(text, json.dumps(llm.llm_view(self.facts))), [])


class SummarizeTests(TestCase):
    def setUp(self):
        p = patch("django.utils.timezone.now", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)
        load_demo(seconds=900, seed=21, end=NOW)
        self.facts = F.build_facts(F.parse_question("today", NOW), NOW)
        self.packets = self.facts["satellites"][0]["packets_in_window"]

    @patch("assistant.llm.requests.post")
    def test_a_grounded_llm_answer_is_used(self, post):
        post.return_value = reply(f"SAT-01 is nominal and sent {self.packets} packets today.")
        out = llm.summarize("What happened today?", self.facts)
        self.assertEqual((out["source"], out["grounded"]), ("llm", True))
        self.assertIn(str(self.packets), out["summary"])
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["stream"], False)
        self.assertEqual(sent["messages"][0]["role"], "system")
        self.assertIn("READ-ONLY", sent["messages"][0]["content"])
        self.assertIn("What happened today?", sent["messages"][1]["content"])

    @patch("assistant.llm.requests.post")
    def test_an_answer_with_invented_numbers_is_replaced_by_the_template(self, post):
        post.return_value = reply("SAT-01 lost 4242 packets and hit 99.9 C.")
        out = llm.summarize("What happened today?", self.facts)
        self.assertEqual((out["source"], out["grounded"]), ("template", False))
        self.assertIn("4242", out["note"])
        self.assertNotIn("4242", out["summary"])

    @patch("assistant.llm.requests.post", side_effect=requests.ConnectionError("refused"))
    def test_unreachable_ollama_falls_back(self, post):
        out = llm.summarize("What happened today?", self.facts)
        self.assertEqual(out["source"], "template")
        self.assertTrue(out["summary"])
        self.assertIn("unavailable", out["note"])

    @patch("assistant.llm.requests.post")
    def test_empty_answer_falls_back(self, post):
        post.return_value = reply("   ")
        self.assertEqual(llm.summarize("x", self.facts)["source"], "template")

    @override_settings(ASSISTANT_LLM_ENABLED=False)
    @patch("assistant.llm.requests.post")
    def test_llm_can_be_switched_off(self, post):
        out = llm.summarize("x", self.facts)
        self.assertEqual(out["source"], "template")
        post.assert_not_called()


class StatusTests(SimpleTestCase):
    @patch("assistant.llm.requests.get")
    def test_reachable_with_model(self, get):
        get.return_value.json.return_value = {"models": [{"name": "llama3.2:3b"}]}
        s = llm.ollama_status()
        self.assertEqual((s["reachable"], s["model_available"]), (True, True))

    @patch("assistant.llm.requests.get")
    def test_reachable_but_model_not_pulled(self, get):
        get.return_value.json.return_value = {"models": [{"name": "mistral:7b"}]}
        s = llm.ollama_status()
        self.assertEqual((s["reachable"], s["model_available"]), (True, False))

    @patch("assistant.llm.requests.get", side_effect=requests.ConnectionError("refused"))
    def test_not_running(self, get):
        s = llm.ollama_status()
        self.assertEqual((s["reachable"], s["model_available"]), (False, False))
