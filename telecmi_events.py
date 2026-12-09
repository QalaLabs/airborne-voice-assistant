"""Helpers for TeleCMI/PioPiy webhook payloads (incl. v1.3.2): phone attribution and de-duplication."""

import threading
import time
from typing import Any, Dict, Optional

import config

TERMINAL_OK = {"completed", "hangup", "end", "ended", "terminated"}
TERMINAL_MISSED = {"missed", "no-answer", "no_answer", "busy", "rejected", "failed", "cancelled", "unavailable"}


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def academy_numbers() -> set:
    """Digit forms of the academy's own DID that must never be treated as a lead's number."""
    nums = set()
    for raw in (getattr(config, "TELECMI_PHONE_NUMBER", ""), "917948568600"):
        d = _digits(raw)
        if d:
            nums.add(d[-10:])
    return nums


def is_academy_number(value: Any) -> bool:
    d = _digits(value)
    return bool(d) and d[-10:] in academy_numbers()


_INBOUND_KEYS = ("from", "caller_id", "phone", "cuser", "customer_number", "callerPhone")
_OUTBOUND_KEYS = ("to", "phone", "callee", "customer_number", "from", "caller_id")


def extract_event_phone(data: Dict[str, Any], direction: str) -> str:
    """Returns the lead/caller number for an event, never the academy's own DID ('' if none)."""
    keys = _OUTBOUND_KEYS if direction == "outbound" else _INBOUND_KEYS
    for key in keys:
        val = data.get(key)
        if val and _digits(val) and not is_academy_number(val):
            return str(val)
    return ""


def extract_event_duration(data: Dict[str, Any]) -> int:
    nested = data.get("data") if isinstance(data.get("data"), dict) else {}
    for src in (data, nested):
        for key in ("duration", "billsec", "billed_duration"):
            try:
                v = int(float(src.get(key) or 0))
            except (TypeError, ValueError):
                v = 0
            if v:
                return v
    return 0


def outcome_class(status: str) -> str:
    s = (status or "").lower()
    if s in TERMINAL_OK:
        return "ended"
    if s in TERMINAL_MISSED:
        return "missed"
    return ""


class EventDeduper:
    """Bounded TTL cache: the first terminal event per (conversation, outcome class) wins."""

    def __init__(self, ttl_secs: float = 600.0, max_entries: int = 2000):
        self._ttl = ttl_secs
        self._max = max_entries
        self._seen: Dict[str, float] = {}
        self._lock = threading.Lock()

    def is_duplicate(self, conversation_id: str, status: str) -> bool:
        cls = outcome_class(status)
        if not conversation_id or not cls:
            return False
        key = f"{conversation_id}:{cls}"
        now = time.time()
        with self._lock:
            for k in [k for k, t in self._seen.items() if now - t > self._ttl]:
                self._seen.pop(k, None)
            if key in self._seen:
                return True
            self._seen[key] = now
            while len(self._seen) > self._max:
                self._seen.pop(next(iter(self._seen)))
        return False

    def clear(self):
        with self._lock:
            self._seen.clear()


terminal_deduper = EventDeduper()
