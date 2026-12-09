"""
Automated Low-Balance & Auth Failure Email Alerts for Airborne Aviation.
Reuses the GCP SMTP configuration (smtp.gmail.com:587, noreply@airborneaviation.in,
Secret Manager smtp-pass) to notify info@airborneaviation.in when paid services
need recharge or credential rotation.
"""

import os
import smtplib
import threading
import time
from email.message import EmailMessage
from typing import Dict, Optional

import requests
import config

_alert_lock = threading.Lock()
_last_alert_sent: Dict[str, float] = {}

DEFAULT_COOLDOWN_SECS = 12 * 3600  # At most 1 email per 12 hours per service


def reset_alert_cooldowns():
    """Clears in-memory alert cooldown state (for tests)."""
    with _alert_lock:
        _last_alert_sent.clear()


def _should_send(alert_key: str, cooldown_secs: float = DEFAULT_COOLDOWN_SECS) -> bool:
    now = time.time()
    with _alert_lock:
        last = _last_alert_sent.get(alert_key, 0.0)
        if now - last < cooldown_secs:
            return False
        _last_alert_sent[alert_key] = now
        return True


def send_recharge_alert(
    service_key: str,
    subject: str,
    body: str,
    cooldown_secs: float = DEFAULT_COOLDOWN_SECS,
) -> bool:
    """
    Sends a rate-limited alert email to ALERT_EMAIL_TO (default info@airborneaviation.in).
    Safe no-op if SMTP credentials are not configured (e.g. local dev/tests).
    """
    if os.environ.get("TESTING", "").lower() in ("true", "1") or os.environ.get("PYTEST_CURRENT_TEST") is not None:
        # Allow explicit unit tests to bypass when smtp is mocked by checking SMTP_USER/PASS
        if not (getattr(config, "SMTP_USER", "") and getattr(config, "SMTP_PASS", "")):
            return False

    smtp_host = getattr(config, "SMTP_HOST", "") or "smtp.gmail.com"
    smtp_port = int(getattr(config, "SMTP_PORT", 587) or 587)
    smtp_user = getattr(config, "SMTP_USER", "")
    smtp_pass = getattr(config, "SMTP_PASS", "")
    smtp_from = getattr(config, "SMTP_FROM", "") or smtp_user
    alert_to = getattr(config, "ALERT_EMAIL_TO", "") or "info@airborneaviation.in"

    if not (smtp_user and smtp_pass and alert_to):
        print(f"[ALERTS] SMTP not configured; skipped alert '{subject}' ({service_key}).")
        return False

    if not _should_send(service_key, cooldown_secs=cooldown_secs):
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_from
    msg["To"] = alert_to
    msg.set_content(body)

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
        print(f"[ALERTS] Sent recharge/status email to {alert_to}: {subject}")
        return True
    except Exception as e:
        # Roll back cooldown timestamp on transient SMTP failure so next trigger can retry
        with _alert_lock:
            _last_alert_sent.pop(service_key, None)
        print(f"[ALERTS] Failed to send email '{subject}': {e}")
        return False


def send_recharge_alert_async(
    service_key: str,
    subject: str,
    body: str,
    cooldown_secs: float = DEFAULT_COOLDOWN_SECS,
):
    """Non-blocking background wrapper so live calls never wait on SMTP."""
    t = threading.Thread(
        target=send_recharge_alert,
        args=(service_key, subject, body, cooldown_secs),
        daemon=True,
    )
    t.start()


def notify_auth_failure(service_name: str, status_code: int, detail: str = ""):
    """Notifies info@airborneaviation.in when a provider returns 401/402/403."""
    key = f"auth_{service_name.lower().replace(' ', '_')}_{status_code}"
    subject = f"[Airborne Voice AI] Action Required: {service_name} returned HTTP {status_code}"
    body = (
        f"Hello Team,\n\n"
        f"The Airborne Aviation AI Voice Agent received HTTP {status_code} from {service_name}.\n\n"
        f"Details: {detail or 'Unauthorized / Quota exhausted / Open invoice'}\n\n"
        f"Please check billing/quota or rotate the {service_name} API key in GCP Secret Manager "
        f"(project: airborne-aviation-505100).\n\n"
        f"- Airborne Voice AI Monitor"
    )
    send_recharge_alert_async(key, subject, body)


def check_elevenlabs_quota(min_remaining_chars: Optional[int] = None) -> Dict[str, object]:
    """
    Queries ElevenLabs /v1/user/subscription and emails info@airborneaviation.in
    when remaining characters fall below threshold or open invoices block TTS.
    """
    api_key = getattr(config, "ELEVENLABS_API_KEY", "")
    if not api_key:
        return {"ok": False, "reason": "missing_api_key"}

    threshold = (
        int(min_remaining_chars)
        if min_remaining_chars is not None
        else int(getattr(config, "ELEVENLABS_ALERT_MIN_CHARS", 20000) or 20000)
    )

    try:
        resp = requests.get(
            "https://api.elevenlabs.io/v1/user/subscription",
            headers={"xi-api-key": api_key},
            timeout=10,
        )
        if resp.status_code in (401, 402, 403):
            notify_auth_failure("ElevenLabs TTS", resp.status_code, resp.text[:300])
            return {"ok": False, "status_code": resp.status_code}
        if resp.status_code != 200:
            return {"ok": False, "status_code": resp.status_code}

        data = resp.json()
        used = int(data.get("character_count") or 0)
        limit = int(data.get("character_limit") or 0)
        remaining = max(0, limit - used)
        sub_status = str(data.get("status") or "")
        has_open_invoices = bool(data.get("has_open_invoices"))

        if remaining < threshold or sub_status != "active":
            subject = f"[Airborne Voice AI] ElevenLabs Recharge Needed ({remaining:,} chars remaining)"
            body = (
                f"Hello Team,\n\n"
                f"ElevenLabs TTS character balance is low on the Airborne Voice AI account:\n"
                f"  - Subscription Tier: {data.get('tier', 'unknown')} ({sub_status})\n"
                f"  - Characters Used:   {used:,} / {limit:,}\n"
                f"  - Remaining Balance: {remaining:,} chars (alert threshold: {threshold:,})\n"
                f"  - Open Invoices:     {has_open_invoices}\n\n"
                f"Please recharge ElevenLabs credits at https://elevenlabs.io/app/subscription "
                f"to avoid falling back to Google Cloud TTS.\n\n"
                f"- Airborne Voice AI Monitor"
            )
            send_recharge_alert_async("elevenlabs_low_quota", subject, body)

        return {
            "ok": True,
            "used": used,
            "limit": limit,
            "remaining": remaining,
            "status": sub_status,
            "has_open_invoices": has_open_invoices,
        }
    except Exception as e:
        print(f"[ALERTS] ElevenLabs quota check error: {e}")
        return {"ok": False, "error": str(e)}


def check_telecmi_balance(balance_value, min_balance_inr: Optional[float] = None) -> bool:
    """
    Checks TeleCMI billing.balance from v1.3.2 webhook payloads and sends a
    recharge email to info@airborneaviation.in if below min_balance_inr (default Rs. 200).
    """
    if balance_value is None or balance_value == "":
        return False
    try:
        bal = float(balance_value)
    except (TypeError, ValueError):
        return False

    threshold = (
        float(min_balance_inr)
        if min_balance_inr is not None
        else float(getattr(config, "TELECMI_ALERT_MIN_BALANCE", 200.0) or 200.0)
    )
    if bal < threshold:
        subject = f"[Airborne Voice AI] TeleCMI Wallet Low (Rs. {bal:.2f} remaining)"
        body = (
            f"Hello Team,\n\n"
            f"TeleCMI / PioPiy voice wallet balance has dropped below Rs. {threshold:.2f}:\n"
            f"  - Current Balance: Rs. {bal:.2f}\n\n"
            f"Please recharge the TeleCMI account so outbound & inbound AI calls continue uninterrupted.\n\n"
            f"- Airborne Voice AI Monitor"
        )
        send_recharge_alert_async("telecmi_low_balance", subject, body)
        return True
    return False
