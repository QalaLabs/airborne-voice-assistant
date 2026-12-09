import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import page_context
import precall_manager

HTML = (
    "<html><head><style>x{}</style><script>var a=1</script></head><body><nav>MENU</nav>"
    "<h1>Parents Webinar</h1><p>Live on Saturday. Rs. 21 seat.</p><footer>FOOT</footer></body></html>"
)


class UrlResolutionTests(unittest.TestCase):
    def test_only_allowlisted_https_hosts(self):
        self.assertTrue(page_context.is_allowed_url("https://www.airborneaviation.in/webinar"))
        self.assertFalse(page_context.is_allowed_url("http://www.airborneaviation.in/webinar"))
        self.assertFalse(page_context.is_allowed_url("https://evil.com/?u=airborneaviation.in"))
        self.assertFalse(page_context.is_allowed_url("https://airborneaviation.in.evil.com/x"))
        self.assertFalse(page_context.is_allowed_url("http://169.254.169.254/latest/meta-data"))

    def test_explicit_url_wins_and_bad_url_ignored(self):
        self.assertEqual(
            page_context.resolve_page_url({"page_url": "https://www.airborneaviation.in/cpl"}),
            "https://www.airborneaviation.in/cpl")
        self.assertIsNone(page_context.resolve_page_url({"page_url": "http://localhost/admin"}))

    def test_webinar_form_maps_to_webinar_page(self):
        self.assertEqual(
            page_context.resolve_page_url({"form_name": "parents_webinar_meta"}),
            "https://www.airborneaviation.in/webinar")
        self.assertIsNone(page_context.resolve_page_url({"form_name": "cpl_admission"}))


class FetchTests(unittest.TestCase):
    def setUp(self):
        page_context._cache.clear()

    def _resp(self, status=200, headers=None):
        r = MagicMock()
        r.status_code = status
        r.headers = headers or {}
        r.encoding = "utf-8"
        r.raw.read.return_value = HTML.encode()
        return r

    def test_extracts_visible_text_and_caches(self):
        url = "https://www.airborneaviation.in/webinar"
        with patch.object(page_context.requests, "get", return_value=self._resp()) as get:
            text = page_context.fetch_page_text(url)
            again = page_context.fetch_page_text(url)
        self.assertIn("Rs. 21 seat", text)
        self.assertNotIn("MENU", text)
        self.assertNotIn("var a", text)
        self.assertEqual(text, again)
        self.assertEqual(get.call_count, 1)

    def test_redirect_off_allowlist_is_refused(self):
        r = self._resp(302, {"Location": "https://evil.com/x"})
        with patch.object(page_context.requests, "get", return_value=r):
            self.assertEqual(page_context.fetch_page_text("https://www.airborneaviation.in/webinar"), "")

    def test_network_failure_returns_empty(self):
        with patch.object(page_context.requests, "get", side_effect=RuntimeError("down")):
            self.assertEqual(page_context.fetch_page_text("https://www.airborneaviation.in/webinar"), "")


class PromptTests(unittest.TestCase):
    def test_page_text_is_injected_into_outbound_prompt(self):
        d = precall_manager.PreCallDossier(
            phone="+919000000050", name="Asha", course_interest="Parents' Webinar: Pilot Career",
            page_url="https://www.airborneaviation.in/webinar", page_context="Rs. 21 seat. Live Saturday.")
        block = precall_manager.PreCallManager._page_context_block(d)
        self.assertIn("ALREADY VISITED", block)
        self.assertIn("Rs. 21 seat", block)

    def test_no_block_without_context(self):
        d = precall_manager.PreCallDossier(phone="+919000000051")
        self.assertEqual(precall_manager.PreCallManager._page_context_block(d), "")


if __name__ == "__main__":
    unittest.main()
