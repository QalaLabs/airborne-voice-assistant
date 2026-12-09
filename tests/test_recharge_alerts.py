import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import alerts
import config


class AlertTests(unittest.TestCase):
    def setUp(self):
        self._saved = {k: getattr(config, k, None) for k in
                       ("SMTP_USER", "SMTP_PASS", "SMTP_HOST", "SMTP_PORT", "SMTP_FROM", "ALERT_EMAIL_TO", "ELEVENLABS_API_KEY")}
        config.SMTP_USER, config.SMTP_PASS = "noreply@airborneaviation.in", "pw"
        config.SMTP_HOST, config.SMTP_PORT, config.SMTP_FROM = "smtp.gmail.com", 587, "Airborne <noreply@airborneaviation.in>"
        config.ALERT_EMAIL_TO, config.ELEVENLABS_API_KEY = "info@airborneaviation.in", "k"
        alerts.reset_alert_cooldowns()
        # run "async" sends synchronously so assertions are deterministic
        self._p = patch.object(alerts, "send_recharge_alert_async",
                               side_effect=lambda *a, **k: alerts.send_recharge_alert(*a, **k))
        self._p.start()

    def tearDown(self):
        self._p.stop()
        for k, v in self._saved.items():
            setattr(config, k, v)

    def _smtp(self):
        smtp = MagicMock()
        smtp.return_value.__enter__.return_value = smtp.return_value
        return smtp

    def _sub(self, status=200, used=170000, limit=183500, sub="active"):
        r = MagicMock(status_code=status, text="x")
        r.json.return_value = {"character_count": used, "character_limit": limit, "status": sub, "tier": "creator"}
        return r

    def test_low_quota_emails_info_address(self):
        smtp = self._smtp()
        with patch.object(alerts.smtplib, "SMTP", smtp), patch.object(alerts.requests, "get", return_value=self._sub()):
            res = alerts.check_elevenlabs_quota()
        self.assertEqual(res["remaining"], 13500)
        msg = smtp.return_value.send_message.call_args.args[0]
        self.assertEqual(msg["To"], "info@airborneaviation.in")
        smtp.return_value.starttls.assert_called_once()

    def test_healthy_quota_sends_nothing(self):
        smtp = self._smtp()
        with patch.object(alerts.smtplib, "SMTP", smtp), \
             patch.object(alerts.requests, "get", return_value=self._sub(used=62500)):
            alerts.check_elevenlabs_quota()
        smtp.return_value.send_message.assert_not_called()

    def test_elevenlabs_401_alerts(self):
        smtp = self._smtp()
        with patch.object(alerts.smtplib, "SMTP", smtp), \
             patch.object(alerts.requests, "get", return_value=self._sub(status=401)):
            alerts.check_elevenlabs_quota()
        self.assertEqual(smtp.return_value.send_message.call_count, 1)

    def test_telecmi_low_balance_alerts_and_high_does_not(self):
        smtp = self._smtp()
        with patch.object(alerts.smtplib, "SMTP", smtp):
            self.assertFalse(alerts.check_telecmi_balance(950))
            self.assertTrue(alerts.check_telecmi_balance(150))
        self.assertEqual(smtp.return_value.send_message.call_count, 1)

    def test_interakt_401_alert(self):
        smtp = self._smtp()
        with patch.object(alerts.smtplib, "SMTP", smtp):
            alerts.notify_auth_failure("Interakt", 401, "Invalid token provided")
        self.assertEqual(smtp.return_value.send_message.call_count, 1)

    def test_twelve_hour_cooldown(self):
        smtp = self._smtp()
        with patch.object(alerts.smtplib, "SMTP", smtp):
            alerts.check_telecmi_balance(100)
            alerts.check_telecmi_balance(90)
            self.assertEqual(smtp.return_value.send_message.call_count, 1)
            with patch.object(alerts.time, "time", return_value=__import__("time").time() + 13 * 3600):
                alerts.check_telecmi_balance(80)
            self.assertEqual(smtp.return_value.send_message.call_count, 2)


if __name__ == "__main__":
    unittest.main()
