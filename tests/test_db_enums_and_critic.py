import os
import re
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import database
from learning import critic, lesson_injector

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
VALID_ACTIVITY_TYPES = {"CALL", "EMAIL", "WHATSAPP", "SMS", "NOTE", "MEETING", "TASK",
                        "STATUS_CHANGE", "ASSIGNMENT", "SYSTEM"}


def _fake_conn(fetchone=None, fetchall=None):
    cur = MagicMock()
    cur.fetchone.return_value = fetchone
    cur.fetchall.return_value = fetchall
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    return conn, cur


class ActivityTypeTests(unittest.TestCase):
    def test_database_never_uses_follow_up_as_activity_type(self):
        src = open(os.path.join(ROOT, "database.py"), encoding="utf-8").read()
        self.assertIsNone(re.search(r"activity_type\s*(=|!=)\s*[\"']FOLLOW_UP[\"']", src))
        # SQL VALUES clauses: the activityType slot must not be the literal FOLLOW_UP
        self.assertIsNone(re.search(r"%s,\s*(?:%s,\s*)?'FOLLOW_UP',\s*%s", src))

    def test_activity_assignments_use_valid_enum_values(self):
        src = open(os.path.join(ROOT, "database.py"), encoding="utf-8").read()
        used = set(re.findall(r"activity_type\s*=\s*[\"']([A-Z_]+)[\"']", src))
        self.assertTrue(used <= VALID_ACTIVITY_TYPES, used - VALID_ACTIVITY_TYPES)


class RealDictCursorTests(unittest.TestCase):
    def test_critic_reads_dict_row_id_and_stages_lesson(self):
        conn, cur = _fake_conn(fetchone={"id": 42})
        with patch.object(database, "get_connection", return_value=conn):
            issue_id = critic.persist_agent_issue("c1", "+91900", "inbound", "ACCURACY", "HIGH", 1,
                                                  "q", "a", "why", "fix", "never say X", "OPEN")
        self.assertEqual(issue_id, 42)
        self.assertEqual(cur.execute.call_count, 2)  # issue insert + lesson insert

    def test_critic_still_supports_tuple_rows(self):
        conn, _ = _fake_conn(fetchone=(7,))
        with patch.object(database, "get_connection", return_value=conn):
            self.assertEqual(critic.persist_agent_issue("c", "p", "d", "c", "s", 0, "", "", "", "", "", "OPEN"), 7)

    def test_lesson_injector_reads_dict_rows(self):
        rows = [{"topic_tag": "ID", "rule_instruction": "Say Captain Navrang",
                 "negative_constraint": "Never say AI", "priority_score": 9}]
        conn, _ = _fake_conn(fetchall=rows)
        with patch.object(database, "get_connection", return_value=conn):
            lessons = lesson_injector.fetch_active_lessons_from_db(limit=3)
        self.assertEqual(lessons[0]["topic_tag"], "ID")
        self.assertEqual(lessons[0]["priority_score"], 9)

    def test_lesson_injector_still_supports_tuple_rows(self):
        conn, _ = _fake_conn(fetchall=[("T", "R", "N", 5)])
        with patch.object(database, "get_connection", return_value=conn):
            self.assertEqual(lesson_injector.fetch_active_lessons_from_db(limit=3)[0]["rule_instruction"], "R")


if __name__ == "__main__":
    unittest.main()
