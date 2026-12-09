import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import piopiy_agent_worker as w

try:
    import piopiy  # noqa: F401
    HAVE_PIOPIY = True
except ImportError:
    HAVE_PIOPIY = False


class SanitizerTests(unittest.TestCase):
    def test_non_supported_scripts_are_dropped(self):
        for junk in ("تقصيحة تقصيحة", "전화를 해주세요", "Қазақстан Республикасы"):
            self.assertEqual(w.sanitize_stt_transcript(junk), "")

    def test_repetition_loop_is_collapsed(self):
        out = w.sanitize_stt_transcript("I'm Michael, " * 30)
        self.assertLess(len(out), 40)

    def test_normal_english_and_hindi_pass(self):
        self.assertEqual(w.sanitize_stt_transcript("What is the CPL fee?"), "What is the CPL fee?")
        self.assertTrue(w.sanitize_stt_transcript("मुझे फीस बताइए"))


class CircuitBreakerTests(unittest.TestCase):
    def tearDown(self):
        w._elevenlabs_open_until = 0.0

    def test_breaker_opens_on_401_and_expires(self):
        from unittest.mock import patch
        with patch("alerts.notify_auth_failure") as n:
            w._trip_elevenlabs_breaker(401)
            w._trip_elevenlabs_breaker(401)
        self.assertTrue(w._elevenlabs_breaker_open())
        n.assert_called_once()
        w._elevenlabs_open_until = 0.0
        self.assertFalse(w._elevenlabs_breaker_open())

    def test_google_tts_client_is_shared_across_instances(self):
        from unittest.mock import MagicMock, patch
        w._SHARED_GOOGLE_TTS_CLIENT = None
        fake = MagicMock()
        with patch("google.cloud.texttospeech.TextToSpeechClient", return_value=fake) as ctor:
            a, b = w.GoogleCloudTTSService(), w.GoogleCloudTTSService()
            self.assertIs(a._get_client(), b._get_client())
            self.assertEqual(ctor.call_count, 1)
        w._SHARED_GOOGLE_TTS_CLIENT = None


@unittest.skipUnless(HAVE_PIOPIY, "piopiy SDK not installed")
class FrameHandlingTests(unittest.TestCase):
    def test_all_frame_types_processed_without_name_error(self):
        from piopiy.frames.frames import (BotStartedSpeakingFrame, BotStoppedSpeakingFrame, TTSStartedFrame,
                                          VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame)
        tracker = {}
        strat = w.GraceWindowInterruptionStrategy(state_tracker=tracker)

        async def run():
            await strat.process_frame(VADUserStartedSpeakingFrame())
            started = tracker.get("user_speaking")
            await strat.process_frame(VADUserStoppedSpeakingFrame())
            await strat.process_frame(BotStartedSpeakingFrame())
            await strat.process_frame(BotStoppedSpeakingFrame())
            await strat.process_frame(TTSStartedFrame())
            return started

        self.assertTrue(asyncio.run(run()))
        self.assertFalse(tracker["user_speaking"])
        self.assertTrue(tracker["first_greeting_done"])


if __name__ == "__main__":
    unittest.main()
