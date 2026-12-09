import os
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import config
import precall_manager
import scheduler
import telephony

PHONE = "+919000000011"


class RingingRaceTests(unittest.TestCase):
    def setUp(self):
        self._saved = (config.AGENT_TOKEN, config.TELECMI_TOKEN, config.TELECMI_APP_ID, config.TWILIO_ACCOUNT_SID)
        config.AGENT_TOKEN = config.TELECMI_TOKEN = "tok"
        config.TELECMI_APP_ID = "123"
        config.TWILIO_ACCOUNT_SID = ""
        telephony.clear_cooldowns()
        telephony.cancel_all_watchers()
        precall_manager.manager.register_precall(phone=PHONE, name="T", prewarm_audio=False)

    def tearDown(self):
        telephony.cancel_all_watchers()
        config.AGENT_TOKEN, config.TELECMI_TOKEN, config.TELECMI_APP_ID, config.TWILIO_ACCOUNT_SID = self._saved

    def _dispatch(self, ai_call):
        client = MagicMock()
        client.ai.call = ai_call
        voice = SimpleNamespace(RestClient=lambda token: client)
        with patch.dict(sys.modules, {"piopiy.voice": voice}), \
             patch.object(telephony.supabase_client, "save_conversation_history"):
            return telephony.dispatch_outbound_call(PHONE, "T"), client

    def test_ringing_before_return_is_kept_and_no_watcher_armed(self):
        def ai_call(**kwargs):
            telephony.mark_call_progress(PHONE, "RINGING")  # webhook beats the REST response
            return {"request": "req-race", "message": "call_queued"}

        with patch.object(telephony, "_execute_pcmo_fallback") as fallback:
            result, client = self._dispatch(ai_call)
            self.assertTrue(result["ok"])
            self.assertEqual(result["status"], "RINGING")
            self.assertFalse(result["verification_active"])
            self.assertEqual(telephony.get_dispatched_call_status("req-race")["status"], "RINGING")
            self.assertNotIn("req-race", telephony._active_watchers)
            fallback.assert_not_called()
            client.pcmo.call.assert_not_called()

    def test_normal_dispatch_stays_queued_and_arms_watcher(self):
        result, _ = self._dispatch(lambda **kw: {"request": "req-norm", "message": "call_queued"})
        self.assertEqual(result["status"], "QUEUED")
        self.assertTrue(result["verification_active"])
        self.assertIn("req-norm", telephony._active_watchers)
        self.assertFalse([k for k in telephony._dispatched_calls if k.startswith("pending-")])

    def test_fallback_is_skipped_when_primary_leg_already_ringing(self):
        telephony._dispatched_calls["req-live"] = {"phone": PHONE, "status": "RINGING"}
        client = MagicMock()
        voice = SimpleNamespace(RestClient=lambda token: client)
        with patch.dict(sys.modules, {"piopiy.voice": voice}):
            telephony._execute_pcmo_fallback("req-live", PHONE, "T", {})
        client.pcmo.call.assert_not_called()

    def test_pcmo_error_does_not_overwrite_live_call_with_failed(self):
        telephony._dispatched_calls["req-live2"] = {"phone": PHONE, "status": "QUEUED"}
        client = MagicMock()
        client.pcmo.call.side_effect = lambda **kw: telephony.mark_call_progress("req-live2", "RINGING") or (_ for _ in ()).throw(RuntimeError("app_not_active"))
        voice = SimpleNamespace(RestClient=lambda token: client)
        with patch.dict(sys.modules, {"piopiy.voice": voice}), \
             patch("database.record_call_outcome") as rec:
            telephony._execute_pcmo_fallback("req-live2", PHONE, "T", {})
        rec.assert_not_called()
        self.assertEqual(telephony._dispatched_calls["req-live2"]["status"], "RINGING")


class StaggerTests(unittest.TestCase):
    def test_deferred_jobs_are_spread_out(self):
        scheduler._deferred_counts.clear()
        reopen = datetime(2027, 1, 1, 9, 0, 0)
        dates = [scheduler.staggered_run_date(reopen) for _ in range(4)]
        self.assertEqual(dates[0], reopen)
        gaps = {(b - a).total_seconds() for a, b in zip(dates, dates[1:])}
        self.assertEqual(gaps, {float(scheduler.DEFERRED_STAGGER_SECS)})


if __name__ == "__main__":
    unittest.main()
