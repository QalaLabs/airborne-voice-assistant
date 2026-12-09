"""Webinar-lead policy for outbound AI calls.

Webinar registrants (forms named ``parents_webinar_*``) must not receive the general
admission AI call. ``WEBINAR_AI_CALL_MODE`` controls what happens instead:

* ``script`` (default) - place the call, but force the short webinar script (confirm seat,
               explain the Rs. 21 payment, send the payment link).
* ``skip``   - do not place an AI call at all.
* ``normal`` - legacy behaviour (no special handling). Not recommended.
"""
import os
from typing import Any, Mapping

WEBINAR_MARKER = "webinar"

# Keys that may carry a form / campaign / source identifier in CRM, Meta Lead Ads or
# website payloads.
_IDENTITY_KEYS = (
    "source", "campaign", "campaign_name", "campaign name", "form", "form_name",
    "form name", "form_id", "formid", "adset", "adset_name", "ad_name", "utm_campaign",
    "utm_source", "utm_content", "platform", "tags", "lead_source", "course",
    "course_interest", "call_objective", "objective", "notes",
)

WEBINAR_SCRIPT_OBJECTIVE = (
    "SHORT WEBINAR CALL (max ~60 seconds). This lead registered for the live Parents' Webinar on Pilot "
    "Careers - do NOT run the general admission/qualification flow. Only: (1) confirm their seat, "
    "(2) explain the Rs. 21 registration payment, (3) say the payment link is being sent on WhatsApp "
    "(airborneaviation.in/webinar), (4) answer at most one quick question, then politely end the call."
)


def webinar_mode() -> str:
    mode = os.environ.get("WEBINAR_AI_CALL_MODE", "script").strip().lower()
    return mode if mode in ("skip", "script", "normal") else "script"


def is_webinar_lead(payload: Mapping[str, Any]) -> bool:
    """True if any identifying field of the lead payload mentions a webinar."""
    if not payload:
        return False
    lowered = {str(k).strip().lower(): v for k, v in payload.items()}
    for key in _IDENTITY_KEYS:
        val = lowered.get(key)
        if val is not None and WEBINAR_MARKER in str(val).lower():
            return True
    return False
