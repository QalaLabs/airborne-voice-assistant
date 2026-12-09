import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

import config
import main
import telecmi_events

ACADEMY = "917948568600"
STUDENT = "919811817062"


class ExtractPhoneTests(unittest.TestCase):
    def test_v132_inbound_uses_caller_id_when_from_absent(self):
        data = {"version": "1.3.2", "direction": "inbound", "caller_id": STUDENT, "to": ACADEMY}
        self.assertEqual(telecmi_events.extract_event_phone(data, "inbound"), STUDENT)

    def test_inbound_never_falls_back_to_academy_did(self):
        data = {"direction": "inbound", "to": ACADEMY, "from": ACADEMY}
        self.assertEqual(telecmi_events.extract_event_phone(data, "inbound"), "")

    def test_inbound_prefers_from_over_to(self):
        data = {"from": STUDENT, "to": ACADEMY}
        self.assertEqual(telecmi_events.extract_event_phone(data, "inbound"), STUDENT)

    def test_outbound_uses_to_and_skips_academy_from(self):
        data = {"from": ACADEMY, "to": STUDENT}
        self.assertEqual(telecmi_events.extract_event_phone(data, "outbound"), STUDENT)
        self.assertEqual(telecmi_events.extract_event_phone({"from": ACADEMY}, "outbound"), "")

    def test_ten_digit_academy_number_is_rejected(self):
        self.assertEqual(telecmi_events.extract_event_phone({"from": "7948568600"}, "inbound"), "")


class DedupeTests(unittest.TestCase):
    def test_duplicates_collapse_per_conversation_and_class(self):
        d = telecmi_events.EventDeduper()
        self.assertFalse(d.is_duplicate("c1", "ended"))
        self.assertTrue(d.is_duplicate("c1", "completed"))   # same class, different spelling
        self.assertFalse(d.is_duplicate("c1", "missed"))     # different class
        self.assertFalse(d.is_duplicate("c2", "ended"))
        self.assertFalse(d.is_duplicate("c3", "ringing"))    # non-terminal never deduped
        self.assertFalse(d.is_duplicate("c3", "ringing"))

    def test_cache_is_bounded(self):
        d = telecmi_events.EventDeduper(max_entries=5)
        for i in range(20):
            d.is_duplicate(f"c{i}", "ended")
        self.assertLessEqual(len(d._seen), 5)


class EventEndpointTests(unittest.TestCase):
    def setUp(self):
        self._tok = config.TELECMI_WEBHOOK_TOKEN
        config.TELECMI_WEBHOOK_TOKEN = ""
        telecmi_events.terminal_deduper.clear()
        self.client = TestClient(main.app)

    def tearDown(self):
        config.TELECMI_WEBHOOK_TOKEN = self._tok

    def _post(self, payload):
        with patch.object(main.database, "record_call_outcome") as rec, \
             patch.object(main.supabase_client, "get_conversation_history", return_value=[]), \
             patch.object(config, "API_SHARED_SECRET", ""):
            r = self.client.post("/telecmi/events", json=payload)
            return r, rec

    def test_duplicate_legs_record_one_outcome_on_student_number(self):
        base = {"direction": "inbound", "status": "missed", "conversation_id": "conv-1", "caller_id": STUDENT, "to": ACADEMY}
        _, rec1 = self._post({**base, "leg": "a"})
        r2, rec2 = self._post({**base, "leg": "ai"})
        self.assertEqual(rec1.call_count, 1)
        self.assertEqual(rec1.call_args.kwargs["phone"], "+" + STUDENT)
        self.assertEqual(rec2.call_count, 0)
        self.assertTrue(r2.json().get("duplicate"))

    def test_event_with_only_academy_did_writes_nothing(self):
        r, rec = self._post({"direction": "inbound", "status": "missed", "conversation_id": "conv-2", "to": ACADEMY})
        self.assertEqual(rec.call_count, 0)
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
