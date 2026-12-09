import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

import config
import main
import scheduler
import telephony
import webinar_policy


class WebinarDetectionTests(unittest.TestCase):
    def test_detects_form_name_variants(self):
        self.assertTrue(webinar_policy.is_webinar_lead({"form_name": "parents_webinar_meta_dec"}))
        self.assertTrue(webinar_policy.is_webinar_lead({"Form Name": "Parents_Webinar_01"}))
        self.assertTrue(webinar_policy.is_webinar_lead({"campaign": "Meta Webinar 12 Dec"}))

    def test_general_admission_not_flagged(self):
        self.assertFalse(webinar_policy.is_webinar_lead({"form_name": "cpl_admission_2026", "course": "CPL"}))
        self.assertFalse(webinar_policy.is_webinar_lead({}))

    def test_mode_defaults_to_script_and_rejects_garbage(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WEBINAR_AI_CALL_MODE", None)
            self.assertEqual(webinar_policy.webinar_mode(), "script")
        with patch.dict(os.environ, {"WEBINAR_AI_CALL_MODE": "bogus"}):
            self.assertEqual(webinar_policy.webinar_mode(), "script")


class WebinarEndpointTests(unittest.TestCase):
    def setUp(self):
        self._orig = config.API_SHARED_SECRET
        config.API_SHARED_SECRET = "s3cret"
        self.client = TestClient(main.app)
        self.headers = {"X-API-Key": "s3cret"}

    def tearDown(self):
        config.API_SHARED_SECRET = self._orig

    def test_dispatch_skips_webinar_form(self):
        with patch.dict(os.environ, {"WEBINAR_AI_CALL_MODE": "skip"}), \
                patch.object(telephony, "dispatch_outbound_call") as dial:
            r = self.client.post(
                "/api/calls/dispatch",
                json={"phone": "+919000000001", "name": "Meta Ad Check", "form_name": "parents_webinar_meta"},
                headers=self.headers,
            )
        self.assertEqual(r.json()["dispatch_status"], "skipped_webinar")
        dial.assert_not_called()

    def test_new_lead_webhook_skips_webinar_form(self):
        with patch.dict(os.environ, {"WEBINAR_AI_CALL_MODE": "skip"}), \
                patch.object(main.supabase_client, "save_lead", return_value={"id": 1}), \
                patch.object(scheduler, "schedule_outbound_call") as sched:
            r = self.client.post(
                "/webhooks/new-lead",
                json={"phone": "+919000000001", "name": "Meta Ad Check", "form_name": "parents_webinar_meta"},
                headers=self.headers,
            )
        self.assertEqual(r.json()["dispatch_status"], "skipped_webinar")
        sched.assert_not_called()

    def test_default_script_mode_dials_with_short_webinar_script(self):
        os.environ.pop("WEBINAR_AI_CALL_MODE", None)
        with patch.object(main.supabase_client, "save_lead", return_value={"id": 3}), \
                patch.object(scheduler, "schedule_outbound_call", return_value={"status": "dispatched"}) as sched:
            self.client.post(
                "/webhooks/new-lead",
                json={"phone": "+919000000003", "name": "Meta Ad Check", "form_name": "parents_webinar_meta"},
                headers=self.headers,
            )
        sched.assert_called_once()
        precall = sched.call_args.kwargs["precall_data"]
        self.assertIn("SHORT WEBINAR CALL", precall["call_objective"])
        self.assertIn("Webinar", precall["course_interest"])

    def test_new_lead_webhook_still_dials_general_admission(self):
        with patch.dict(os.environ, {"WEBINAR_AI_CALL_MODE": "skip"}), \
                patch.object(main.supabase_client, "save_lead", return_value={"id": 2}), \
                patch.object(scheduler, "schedule_outbound_call", return_value={"status": "dispatched"}) as sched:
            self.client.post(
                "/webhooks/new-lead",
                json={"phone": "+919000000002", "name": "Real Lead", "form_name": "cpl_admission"},
                headers=self.headers,
            )
        sched.assert_called_once()


if __name__ == "__main__":
    unittest.main()
