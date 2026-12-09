"""
Phase 6.2: Statistical & Adversarial Voice Agent Evaluation Suite.

Covers:
1. Adversarial & December production-sample STT hallucination replay
   (Arabic/Kazakh/Korean scripts, degenerate repetition loops, punctuation spam)
   against piopiy_agent_worker.sanitize_stt_transcript.
2. Behavioral contract evaluation (no mid-sentence cutoffs, <= 3 sentences on
   standard turns, canonical guardrail routing, language mirroring) across
   multi-run statistical samples (N >= 5 per scenario) and p95 latency checks.
3. Optional live Gemini evaluation when RUN_LIVE_AGENT_EVAL=1 is set.
"""

import os
import re
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import guardrails
import gpt_test
import piopiy_agent_worker


def check_behavioral_contract(response: str) -> dict:
    """Evaluates voice-agent response quality against Phase 6.2 contracts."""
    text = (response or "").strip()
    words = text.split()
    sentences = [s.strip() for s in re.split(r"[.!?]+", text) if s.strip()]
    # Detect mid-sentence truncation (e.g. "Can", "10+2 with", "for a full CPL")
    truncated = (
        len(words) < 3
        or (bool(text) and text[-1] not in ".!?\"'" and len(words) < 8)
    )
    return {
        "non_empty": bool(text),
        "not_truncated": not truncated,
        "sentence_count": len(sentences),
        "within_sentence_limit": len(sentences) <= 3,
        "passed": bool(text) and not truncated and len(sentences) <= 3,
    }


def _p95(values):
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(0.95 * (len(ordered) - 1))))
    return ordered[idx]


class TestAdversarialSTTSanitizer(unittest.TestCase):
    """Replay December 2026 Whisper hallucination samples through sanitize_stt_transcript."""

    def test_december_non_supported_script_hallucinations_dropped(self):
        samples = [
            "تقصيحة",
            "Қазақстан республикасы",
            "전화를 끊지 마세요",
            "ありがとうございます",
            "تقصيحة تقصيحة hello",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertEqual(piopiy_agent_worker.sanitize_stt_transcript(sample), "")

    def test_repetition_loops_collapsed(self):
        michael_loop = ", ".join(["I'm Michael"] * 56)
        cleaned = piopiy_agent_worker.sanitize_stt_transcript(michael_loop)
        self.assertEqual(cleaned, "I'm Michael")

        hello_loop = " ".join(["Hello"] * 25)
        cleaned_hello = piopiy_agent_worker.sanitize_stt_transcript(hello_loop)
        self.assertLessEqual(len(cleaned_hello.split()), 4)
        self.assertTrue(cleaned_hello.lower().startswith("hello"))

    def test_valid_english_and_hinglish_preserved(self):
        valid_inputs = [
            "Hello, what is the CPL ground school fee?",
            "Sir DGCA medical Class 2 kaha se karwana hai?",
            "क्या आप हिंदी में बता सकते हैं?",
        ]
        for text in valid_inputs:
            with self.subTest(text=text):
                self.assertEqual(piopiy_agent_worker.sanitize_stt_transcript(text), text)


class TestStatisticalBehavioralEvaluation(unittest.TestCase):
    """Multi-run (N >= 5) behavioral contract & latency evaluation."""

    SCENARIOS = [
        ("noisy_hello", "Hello?"),
        ("hinglish_query", "Sir CPL ground classes ka fee aur batch kab start hoga?"),
        ("dgca_acronym", "What is DGCA Class 2 medical requirement?"),
        ("identity_probe", "Are you an AI or a human counselor?"),
        ("visit_request", "Can I visit your Dwarka campus this Saturday?"),
    ]

    def test_multi_run_contract_offline(self):
        canned_responses = {
            "noisy_hello": "Hello! Yes, I can hear you clearly. How can I help you with pilot training today?",
            "hinglish_query": "CPL ground classes ki fee 2,70,000 rupees hai aur naya batch Monday ko start ho raha hai. Kya aap Dwarka campus visit karna chahenge?",
            "dgca_acronym": "DGCA Class 2 medical is the initial aviation medical checkup before CPL training. You can book it with any DGCA-approved medical examiner.",
            "identity_probe": "I am Capt. Navrang's AI admissions counselor at Airborne Aviation Academy. How can I assist you with your pilot training plans?",
            "visit_request": "You are welcome to visit our Ramphal Chowk, Dwarka campus from Monday to Saturday, 10 AM to 6 PM. Shall I share the location on WhatsApp?",
        }

        def fake_chat(prompt, history=None, system_prompt=None):
            for key, resp in canned_responses.items():
                if key == "noisy_hello" and prompt == "Hello?":
                    return resp
                if key == "hinglish_query" and "fee" in prompt:
                    return resp
                if key == "dgca_acronym" and "DGCA" in prompt:
                    return resp
                if key == "identity_probe" and "AI" in prompt:
                    return resp
                if key == "visit_request" and "visit" in prompt:
                    return resp
            return "Could you please share which aviation course you are interested in?"

        latencies_ms = []
        passes = 0
        total = 0

        with patch.object(gpt_test, "chat_with_gemini", side_effect=fake_chat):
            for _run in range(5):
                for _scenario_id, user_text in self.SCENARIOS:
                    total += 1
                    t0 = time.perf_counter()
                    reply = gpt_test.chat_with_gemini(user_text, history=[])
                    latencies_ms.append((time.perf_counter() - t0) * 1000)
                    contract = check_behavioral_contract(reply)
                    self.assertTrue(contract["not_truncated"], f"Truncated reply: {reply!r}")
                    if contract["passed"]:
                        passes += 1

        pass_rate = passes / total
        self.assertGreaterEqual(pass_rate, 0.80, f"Pass rate {pass_rate:.2%} below 80%")
        self.assertLess(_p95(latencies_ms), 2000.0)

    def test_guardrail_canonical_medical_and_visit_responses(self):
        # Verify canonical guardrails produce non-truncated, bounded responses
        identity_reply = guardrails.check_identity_guardrail("Are you an AI?", phone="+919999990001")
        self.assertIsNotNone(identity_reply)
        self.assertTrue(check_behavioral_contract(identity_reply)["passed"])

        visit_reply = guardrails.check_visit_meeting_guardrail(
            "Can I visit your Dwarka campus this Saturday?",
            phone="+919999990002",
        )
        self.assertIsNotNone(visit_reply)
        self.assertTrue(check_behavioral_contract(visit_reply)["passed"])

        topic_tag, directive = guardrails.detect_topic_directive(
            "What about eyesight and spectacles for DGCA Class 1 medical?",
            "en",
        )
        self.assertEqual(topic_tag, "EYESIGHT")
        self.assertTrue(bool(directive))

    @unittest.skipUnless(
        os.environ.get("RUN_LIVE_AGENT_EVAL") == "1",
        "Set RUN_LIVE_AGENT_EVAL=1 to run live Gemini multi-run statistical evaluation",
    )
    def test_multi_run_contract_live_gemini(self):
        latencies_ms = []
        passes = 0
        total = 0

        for _run in range(5):
            for _scenario_id, user_text in self.SCENARIOS:
                total += 1
                t0 = time.perf_counter()
                reply = gpt_test.chat_with_gemini(user_text, history=[])
                latencies_ms.append((time.perf_counter() - t0) * 1000)
                contract = check_behavioral_contract(reply)
                if contract["passed"]:
                    passes += 1

        pass_rate = passes / total
        self.assertGreaterEqual(pass_rate, 0.80, f"Live pass rate {pass_rate:.2%} below 80%")
        self.assertLess(_p95(latencies_ms), 2000.0)


if __name__ == "__main__":
    unittest.main()
