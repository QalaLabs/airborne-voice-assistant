import os
import requests
import threading
import time
import collections
import config
import database
import supabase_client

MAX_CONCURRENT_CALLS = int(getattr(config, "MAX_CONCURRENT_CALLS", os.getenv("MAX_CONCURRENT_CALLS", 4)))
_active_calls_lock = threading.Lock()
_active_calls = {}

# In-memory FIFO queue for calls waiting for a free agent slot
_call_waiting_queue = collections.deque()
_queue_lock = threading.Lock()

CALL_VERIFICATION_TIMEOUT_SECS = float(os.getenv("CALL_VERIFICATION_TIMEOUT_SECS", "45.0"))
FORCE_PCMO_OUTBOUND = os.getenv("FORCE_PCMO_OUTBOUND", "false").lower() in ("1", "true", "yes")

_dispatched_calls_lock = threading.Lock()
_dispatched_calls = {}
_phone_to_req = {}
_active_watchers = {}
_LIVE_OR_FINAL_STATUSES = {"RINGING", "CONNECTED", "ANSWERED", "IN_PROGRESS", "COMPLETED", "HANGUP"}

def get_dispatched_call_status(identifier: str) -> dict:
    """Returns current delivery status for request_id or phone."""
    with _dispatched_calls_lock:
        digits = "".join(filter(str.isdigit, identifier))
        if identifier in _dispatched_calls:
            return dict(_dispatched_calls[identifier])
        if digits in _phone_to_req:
            req_id = _phone_to_req[digits]
            return dict(_dispatched_calls.get(req_id, {}))
        return {}

def cancel_all_watchers():
    """Cancels all active delivery verification timers (useful in tests and shutdown)."""
    with _dispatched_calls_lock:
        for timer in list(_active_watchers.values()):
            try:
                if timer and timer.is_alive():
                    timer.cancel()
            except Exception:
                pass
        _active_watchers.clear()

def mark_call_progress(identifier: str, status: str, call_id: str = None):
    """
    Updates delivery status of an outbound call (e.g. RINGING, CONNECTED, ANSWERED, COMPLETED).
    Satisfies or cancels the delivery verification watcher so stalled queue alerts or fallbacks
    do not misfire once a call is actively ringing or connected.
    """
    with _dispatched_calls_lock:
        digits = "".join(filter(str.isdigit, identifier))
        req_id = identifier if identifier in _dispatched_calls else _phone_to_req.get(digits)
        if req_id and req_id in _dispatched_calls:
            entry = _dispatched_calls[req_id]
            old_status = entry.get("status")
            entry["status"] = status.upper()
            if call_id:
                entry["call_id"] = call_id
            entry["updated_at"] = time.time()
            print(f"Telephony: Call progress updated for {entry.get('phone')} (req={req_id}): {old_status} -> {status.upper()}")

            # If moving to active or terminal status, cancel any pending watcher
            if status.upper() in ("RINGING", "CONNECTED", "ANSWERED", "IN_PROGRESS", "COMPLETED", "HANGUP", "FAILED", "BUSY", "NO_ANSWER", "REJECTED"):
                timer = _active_watchers.pop(req_id, None)
                if timer and timer.is_alive():
                    timer.cancel()

            # Rule: If a reconnect auto-callback was NOT picked up (unanswered, busy, rejected, failed, missed),
            # dispatch the Interakt WhatsApp recovery message.
            if status.upper() in ("MISSED", "NO_ANSWER", "BUSY", "REJECTED", "FAILED", "STALLED_CARRIER_OR_DND"):
                precall_data = entry.get("precall_data") or {}
                if precall_data.get("reconnect"):
                    try:
                        import automation
                        p_phone = entry.get("phone")
                        p_name = precall_data.get("lead_name") or entry.get("lead_name") or "there"
                        p_course = precall_data.get("course_interest") or "Commercial Pilot License (CPL)"
                        print(f"Telephony: Auto-callback to {p_phone} was NOT picked up ({status.upper()}). Dispatching Interakt WhatsApp recovery...")
                        threading.Thread(
                            target=automation.trigger_reconnect_unanswered_recovery,
                            args=(p_phone, p_name, p_course),
                            daemon=True
                        ).start()
                    except Exception as we:
                        print(f"Telephony Notice: WhatsApp recovery trigger failed: {we}")

    # If terminal status, ensure active call slot is released
    if status.upper() in ("COMPLETED", "HANGUP", "FAILED", "REJECTED", "BUSY", "NO_ANSWER", "DND"):
        release_active_call(identifier)

def _execute_pcmo_fallback(parent_request_id: str, formatted_phone: str, lead_name: str, precall_data: dict):
    """
    Emergency recovery dial: bypasses the stalled AI agent message broker queue and dials
    the PSTN handset directly via client.pcmo.call with an agent connect pipeline.
    """
    try:
        agent_uuid = (
            getattr(config, "AGENT_ID", "")
            or config.TELECMI_PIOPIY_APP_ID
            or ""
        )
        pcmo_app_id = (
            getattr(config, "TELECMI_APP_ID", "")
            or config.TELECMI_PIOPIY_APP_ID
            or agent_uuid
        )
        token = getattr(config, "AGENT_TOKEN", "") or config.TELECMI_TOKEN or ""
        if not (token and (agent_uuid or pcmo_app_id)):
            print("Telephony: Fallback failed: missing token, agent_uuid, or pcmo_app_id.")
            return

        from piopiy.voice import RestClient
        client = RestClient(token=token)
        raw_caller = "".join(filter(str.isdigit, str(config.TELECMI_PHONE_NUMBER or "")))
        caller_id = "91" + raw_caller if len(raw_caller) == 10 else raw_caller
        clean_digits = "".join(filter(str.isdigit, formatted_phone))
        telecmi_to = clean_digits if not clean_digits.startswith("+") else clean_digits[1:]
        if len(telecmi_to) == 10:
            telecmi_to = "91" + telecmi_to

        with _dispatched_calls_lock:
            parent_status = (_dispatched_calls.get(parent_request_id) or {}).get("status")
        if parent_status in _LIVE_OR_FINAL_STATUSES:
            print(f"Telephony: Skipping PCMO fallback for {formatted_phone}: primary leg already {parent_status}.")
            return

        pipeline = [
            {
                "action": "connect",
                "params": {
                    "caller_id": caller_id,
                    "options": {
                        "recording": {
                            "enabled": True
                        }
                    }
                },
                "endpoints": [
                    {
                        "type": "agent",
                        "id": agent_uuid or pcmo_app_id
                    }
                ]
            }
        ]

        print(f"Telephony: [AUTO-RECOVERY] Dispatching direct PCMO call to {telecmi_to} (caller_id={caller_id}, agent={agent_uuid}, app_id={pcmo_app_id})...")
        res = client.pcmo.call(
            caller_id=caller_id,
            to_number=telecmi_to,
            app_id=pcmo_app_id,
            pipeline=pipeline
        )
        print(f"Telephony: PioPiy PCMO fallback call dispatched: {res}")
        body_err = _response_error(res)
        if body_err:
            raise RuntimeError(body_err)

        fallback_req = res.get("request") if isinstance(res, dict) and res.get("request") else f"fallback-{int(time.time())}"
        with _dispatched_calls_lock:
            if parent_request_id in _dispatched_calls:
                _dispatched_calls[parent_request_id]["status"] = "FALLBACK_PCMO_DISPATCHED"
                _dispatched_calls[parent_request_id]["fallback_request_id"] = fallback_req
            _dispatched_calls[fallback_req] = {
                "phone": formatted_phone,
                "status": "QUEUED",
                "dispatched_at": time.time(),
                "provider": "piopiy_pcmo_fallback",
                "parent_request_id": parent_request_id
            }
            digits = "".join(filter(str.isdigit, formatted_phone))
            _phone_to_req[digits] = fallback_req

        # Secondary 8-second check on fallback
        def _secondary_check():
            with _dispatched_calls_lock:
                entry = _dispatched_calls.get(fallback_req)
                status = entry.get("status") if entry else None
            if status == "QUEUED":
                print(f"Telephony: [ALERT] Secondary PCMO fallback to {formatted_phone} also stalled in queue. Marking STALLED_CARRIER_OR_DND.")
                mark_call_progress(formatted_phone, "STALLED_CARRIER_OR_DND")
                release_active_call(formatted_phone)
                try:
                    import database
                    database.record_call_outcome(
                        phone=formatted_phone,
                        outcome="STALLED_CARRIER_OR_DND",
                        direction="outbound",
                        duration=0,
                        summary="Call stalled in carrier queue without ringing (PSTN/DND timeout).",
                        provider_call_id=fallback_req
                    )
                except Exception as de:
                    print(f"Telephony Notice: DB update on secondary fallback timeout: {de}")

        sec_timer = threading.Timer(8.0, _secondary_check)
        sec_timer.daemon = True
        sec_timer.start()

    except Exception as e:
        print(f"Telephony Error: Automatic PCMO fallback failed: {e}")
        with _dispatched_calls_lock:
            parent_status = (_dispatched_calls.get(parent_request_id) or {}).get("status")
        if parent_status in _LIVE_OR_FINAL_STATUSES:
            print(f"Telephony: Not overwriting {parent_status} outcome for {formatted_phone} after fallback error.")
            return
        mark_call_progress(formatted_phone, "FALLBACK_FAILED")
        release_active_call(formatted_phone)
        try:
            import database
            database.record_call_outcome(
                phone=formatted_phone,
                outcome="FAILED",
                direction="outbound",
                duration=0,
                summary=f"Automatic PCMO fallback failed: {e}",
                provider_call_id=parent_request_id
            )
        except Exception as de:
            print(f"Telephony Notice: DB update on fallback exception: {de}")

def _schedule_delivery_verification(request_id: str, formatted_phone: str, lead_name: str, precall_data: dict, timeout_secs: float = CALL_VERIFICATION_TIMEOUT_SECS):
    """
    Starts an asynchronous background verification timer.
    If the carrier message broker returned 'call_queued' but no ringing, bridge,
    or session connected event arrives within timeout_secs, triggers automatic PCMO fallback.
    """
    if not request_id:
        return

    def _watcher_callback():
        with _dispatched_calls_lock:
            entry = _dispatched_calls.get(request_id)
            if not entry:
                return
            current_status = entry.get("status")

        if current_status == "QUEUED":
            print(f"Telephony: [ALERT] Call to {formatted_phone} (req={request_id}) STALLED in 'call_queued' for {timeout_secs}s without PSTN ringing.")
            print(f"Telephony: [AUTO-RECOVERY] Triggering automatic PCMO dial fallback for {formatted_phone}...")
            _execute_pcmo_fallback(request_id, formatted_phone, lead_name, precall_data)

    timer = threading.Timer(timeout_secs, _watcher_callback)
    timer.daemon = True
    with _dispatched_calls_lock:
        _active_watchers[request_id] = timer
    timer.start()

ACTIVE_CALL_TIMEOUT_SECS = 300
COOLDOWN_PER_NUMBER_SECS = float(os.getenv("COOLDOWN_PER_NUMBER_SECS", "60.0"))
_last_dispatched_at = {}
_last_dispatched_lock = threading.Lock()

def clear_cooldowns():
    """Resets the per-phone rate limiting cooldown tracker (Rule 9)."""
    with _last_dispatched_lock:
        _last_dispatched_at.clear()

def get_active_calls_count() -> int:
    """Returns number of active concurrent calls (inbound + outbound), pruning expired leases (>5 mins)."""
    with _active_calls_lock:
        now = time.time()
        expired = [
            p for p, data in _active_calls.items()
            if (now - (data["started_at"] if isinstance(data, dict) else data)) > ACTIVE_CALL_TIMEOUT_SECS
        ]
        for p in expired:
            _active_calls.pop(p, None)
        return len(_active_calls)

def get_active_calls_breakdown() -> dict:
    """Returns active call counts broken down by direction across the shared MAX_CONCURRENT_CALLS limit."""
    with _active_calls_lock:
        now = time.time()
        expired = [
            p for p, data in _active_calls.items()
            if (now - (data["started_at"] if isinstance(data, dict) else data)) > ACTIVE_CALL_TIMEOUT_SECS
        ]
        for p in expired:
            _active_calls.pop(p, None)
        
        inbound = 0
        outbound = 0
        for p, data in _active_calls.items():
            dir_str = data.get("direction", "outbound") if isinstance(data, dict) else "outbound"
            if dir_str == "inbound":
                inbound += 1
            else:
                outbound += 1
        return {
            "total": len(_active_calls),
            "inbound": inbound,
            "outbound": outbound,
            "max_concurrent_calls": MAX_CONCURRENT_CALLS,
            "available_slots": max(0, MAX_CONCURRENT_CALLS - len(_active_calls))
        }

def register_active_call(phone: str, direction: str = "outbound") -> bool:
    """
    Attempts to acquire a call slot under the MAX_CONCURRENT_CALLS limit (4).
    This concurrency limit strictly pools BOTH inbound and outbound calls.
    Returns True if registered, False if concurrency ceiling is reached.
    """
    with _active_calls_lock:
        now = time.time()
        expired = [
            p for p, data in _active_calls.items()
            if (now - (data["started_at"] if isinstance(data, dict) else data)) > ACTIVE_CALL_TIMEOUT_SECS
        ]
        for p in expired:
            _active_calls.pop(p, None)

        # If this phone already holds an active lease, refresh timestamp/direction and return True
        digits = "".join(filter(str.isdigit, phone))
        for existing_key in list(_active_calls.keys()):
            existing_digits = "".join(filter(str.isdigit, existing_key))
            if existing_key == phone or (digits and existing_digits == digits):
                _active_calls[existing_key] = {"started_at": now, "direction": direction, "phone": phone}
                return True

        # Check total combined concurrent calls (inbound + outbound)
        if len(_active_calls) >= MAX_CONCURRENT_CALLS:
            return False

        _active_calls[phone] = {"started_at": now, "direction": direction, "phone": phone}
        return True

def enqueue_pending_call(phone_number: str, lead_name: str = None, precall_data: dict = None) -> int:
    """Enqueues a call request in the waiting line when all concurrency slots are currently busy."""
    with _queue_lock:
        clean_new = "".join(filter(str.isdigit, phone_number))
        for idx, item in enumerate(_call_waiting_queue):
            if "".join(filter(str.isdigit, item["phone_number"])) == clean_new:
                return idx + 1
        _call_waiting_queue.append({
            "phone_number": phone_number,
            "lead_name": lead_name,
            "precall_data": precall_data,
            "enqueued_at": time.time()
        })
        return len(_call_waiting_queue)

def get_waiting_queue_status() -> dict:
    """Returns current state of the call waiting queue."""
    with _queue_lock:
        return {
            "max_concurrent_calls": MAX_CONCURRENT_CALLS,
            "active_calls_count": get_active_calls_count(),
            "queued_count": len(_call_waiting_queue),
            "queue": [
                {
                    "position": idx + 1,
                    "phone": it["phone_number"],
                    "name": it["lead_name"],
                    "wait_seconds": int(time.time() - it["enqueued_at"])
                }
                for idx, it in enumerate(list(_call_waiting_queue))
            ]
        }

def clear_waiting_queue() -> int:
    """Clears all calls currently waiting in line."""
    with _queue_lock:
        count = len(_call_waiting_queue)
        _call_waiting_queue.clear()
        print(f"Telephony: Cleared {count} calls from waiting queue.")
        return count

def _drain_waiting_queue():
    """
    Checks if active calls are below MAX_CONCURRENT_CALLS and dispatches the next queued call(s) FIFO.
    """
    time.sleep(0.5)
    while get_active_calls_count() < MAX_CONCURRENT_CALLS:
        with _queue_lock:
            if not _call_waiting_queue:
                break
            item = _call_waiting_queue.popleft()
        
        # Check expiration (> 30 mins)
        if time.time() - item.get("enqueued_at", 0) > 1800:
            print(f"Telephony: [LINE-UP] Queued call for {item['phone_number']} expired (>30m). Skipping.")
            continue
            
        print(f"Telephony: [LINE-UP] Line freed! Auto-dispatching queued lead: {item['lead_name']} ({item['phone_number']})...")
        try:
            dispatch_outbound_call(
                phone_number=item["phone_number"],
                lead_name=item["lead_name"],
                precall_data=item["precall_data"]
            )
        except Exception as e:
            print(f"Telephony Error: Auto-dispatching lined up call failed: {e}")
        time.sleep(1.0)

def release_active_call(phone: str):
    """Releases an active call slot when the call concludes or fails, and dispatches the next call in line."""
    released = False
    with _active_calls_lock:
        digits = "".join(filter(str.isdigit, phone))
        to_remove = [k for k in _active_calls if k == phone or (digits and "".join(filter(str.isdigit, k)) == digits)]
        for k in to_remove:
            _active_calls.pop(k, None)
            released = True
    if released:
        threading.Thread(target=_drain_waiting_queue, daemon=True).start()

def clear_all_active_calls():
    """Forces immediate reset of all active call concurrency slots, clears cooldowns, and drains waiting queue."""
    with _active_calls_lock:
        _active_calls.clear()
    clear_cooldowns()
    threading.Thread(target=_drain_waiting_queue, daemon=True).start()

try:
    from twilio.rest import Client
except ImportError:
    Client = None

try:
    import piopiy
except ImportError:
    piopiy = None

def _response_error(res):
    """Returns an error string if a carrier response body signals failure, else None."""
    if isinstance(res, dict):
        status = str(res.get("status", "")).lower()
        if res.get("error"):
            return str(res.get("error"))
        if status in ("error", "failed"):
            return str(res.get("msg") or res.get("message") or res.get("code") or "carrier reported an error")
        code = res.get("code")
        if isinstance(code, int) and code >= 400:
            return str(res.get("msg") or res.get("message") or code)
    return None

def make_outbound_call(phone_number: str, lead_name: str = None, precall_data: dict = None, bypass_cooldown: bool = False) -> bool:
    """Boolean wrapper around dispatch_outbound_call() for callers that only need success/failure."""
    return dispatch_outbound_call(phone_number, lead_name, precall_data, bypass_cooldown=bypass_cooldown)["ok"]

def dispatch_outbound_call(phone_number: str, lead_name: str = None, precall_data: dict = None, bypass_cooldown: bool = False) -> dict:
    """
    Triggers an outbound call using PioPiy / TeleCMI (primary) or Twilio (fallback).
    Bridges the call to the FastAPI '/telecmi/answer' or '/answer-call' endpoints.
    Accepts precall_data to pre-feed lead information, pre-warm audio, and eliminate latency.

    Returns {"ok": bool, "provider": str|None, "error": str|None, "request_id": str|None}.
    ok is True only when a carrier accepted the call (or in simulation mode when NO carrier
    credentials are configured); a carrier rejection such as kyc_not_verified yields ok=False.
    """
    errors = []
    carrier_configured = False
    # Normalize phone number (ensure country code)
    clean_digits = "".join(filter(str.isdigit, phone_number))
    if len(clean_digits) == 10:
        formatted_phone = "+91" + clean_digits
        telecmi_to = "91" + clean_digits
    elif clean_digits.startswith("91") and len(clean_digits) == 12:
        formatted_phone = "+" + clean_digits
        telecmi_to = clean_digits
    else:
        formatted_phone = "+" + clean_digits if not phone_number.startswith("+") else phone_number
        telecmi_to = clean_digits

    # Rule 9: Enforce 60-second cooldown per target phone number to prevent room collisions
    now = time.time()
    if not bypass_cooldown and clean_digits:
        with _last_dispatched_lock:
            last_call = _last_dispatched_at.get(clean_digits, 0)
            if now - last_call < COOLDOWN_PER_NUMBER_SECS:
                remaining = int(COOLDOWN_PER_NUMBER_SECS - (now - last_call))
                msg = f"Outbound call to {formatted_phone} rejected: 60-second cooldown active ({remaining}s remaining to prevent room collision)."
                print(f"Telephony: [COOLDOWN] {msg}")
                return {
                    "ok": False,
                    "provider": "telephony_rate_limiter",
                    "status": "COOLDOWN_ACTIVE",
                    "error": msg,
                    "cooldown_remaining_secs": remaining,
                    "request_id": None
                }
            
    # Enforce concurrency ceiling: maximum 4 calls simultaneously across both inbound + outbound; line up if all lines busy
    if not register_active_call(formatted_phone, direction="outbound"):
        queue_pos = enqueue_pending_call(phone_number, lead_name, precall_data)
        msg = f"All {MAX_CONCURRENT_CALLS} agent lines are currently busy. Call lined up in queue at position #{queue_pos}."
        print(f"Telephony: [LINE-UP] {lead_name or 'Candidate'} ({formatted_phone}) - {msg}")
        return {
            "ok": True,
            "provider": "telephony_queue",
            "status": "QUEUED_LINE",
            "queue_position": queue_pos,
            "request_id": f"queue-{int(time.time()*1000)}",
            "message": msg
        }

    # Record dispatch timestamp for cooldown enforcement
    if clean_digits:
        with _last_dispatched_lock:
            _last_dispatched_at[clean_digits] = time.time()

    print(f"Telephony: Initiating outbound call to {lead_name or 'Candidate'} at {formatted_phone} (active calls: {get_active_calls_count()}/{MAX_CONCURRENT_CALLS})...")
    
    # 0. Register & pre-warm pre-call context
    import precall_manager
    if precall_data and isinstance(precall_data, dict):
        dossier = precall_manager.manager.register_precall(
            phone=formatted_phone,
            name=lead_name or precall_data.get("name") or "Candidate",
            course_interest=precall_data.get("course_interest") or "Commercial Pilot License (CPL)",
            education=precall_data.get("education"),
            age=precall_data.get("age"),
            city=precall_data.get("city"),
            prior_aviation_exp=precall_data.get("prior_aviation_exp"),
            medicals_status=precall_data.get("medicals_status"),
            budget_or_loan=precall_data.get("budget_or_loan"),
            notes=precall_data.get("notes"),
            call_objective=precall_data.get("call_objective"),
            preferred_language=precall_data.get("preferred_language", "Hinglish"),
            custom_instructions=precall_data.get("custom_instructions"),
            source=precall_data.get("source", "OUTBOUND_CALL"),
            prewarm_audio=True,
            page_url=precall_data.get("page_url") or None,
            page_context=precall_data.get("page_context") or None
        )
    else:
        dossier = precall_manager.manager.get_dossier(formatted_phone)
        if not dossier:
            dossier = precall_manager.manager.register_precall(
                phone=formatted_phone,
                name=lead_name or "Candidate",
                source="OUTBOUND_CALL",
                prewarm_audio=True
            )

    # 1. Piopiy PCMO Developer App (Primary using app_id e65072de and Token)
    app_id = (
        getattr(config, "AGENT_ID", "")
        or config.TELECMI_PIOPIY_APP_ID
        or config.TELECMI_APP_ID
    )
    token = getattr(config, "AGENT_TOKEN", "") or config.TELECMI_TOKEN or ""

    if token and app_id:
        carrier_configured = True
        try:
            from piopiy.voice import RestClient
            client = RestClient(token=token)
            raw_caller = "".join(filter(str.isdigit, str(config.TELECMI_PHONE_NUMBER or "")))
            if len(raw_caller) == 10:
                caller_id = "91" + raw_caller
            else:
                caller_id = raw_caller

            # Dynamic personalized greeting audio for the lead
            greeting_text = precall_manager.manager.generate_greeting(dossier, direction="outbound")
            greeting_url = precall_manager.manager.get_prewarmed_audio_url(formatted_phone) or "https://storage.googleapis.com/airborne-aviation-media-prod/tts-audio/greeting_navrang.mp3"
            try:
                import assistant
                # MP3 greeting is only used by the PCMO/IVR pipelines; client.ai.call() uses the worker's TTS.
                if FORCE_PCMO_OUTBOUND and not precall_manager.manager.get_prewarmed_audio_url(formatted_phone):
                    print(f"Telephony: Synthesizing personalized greeting: '{greeting_text}'")
                    greeting_url = assistant.get_greeting_voice_url(greeting_text)
                
                supabase_client.save_conversation_history(
                    formatted_phone,
                    [{"role": "assistant", "content": greeting_text}],
                    "outbound"
                )
            except Exception as ge:
                print(f"Telephony: Notice generating custom greeting ({ge}), using default.")

            base_url = (getattr(config, "APP_URL", "") or getattr(config, "NGROK_URL", "") or "https://airborne-voice-assistant-368523757732.asia-south1.run.app").rstrip("/")
            action_url = f"{base_url}/telecmi/process-recording?phone={telecmi_to}&direction=outbound"
            
            # Agent connect pipeline bridges answered PSTN leg straight to LiveKit agent
            agent_connect_pipeline = [
                {
                    "action": "connect",
                    "params": {
                        "caller_id": caller_id,
                        "options": {
                            "recording": {
                                "enabled": True
                            }
                        }
                    },
                    "endpoints": [
                        {
                            "type": "agent",
                            "id": app_id
                        }
                    ]
                }
            ]
            ivr_fallback_pipeline = [
                {
                    "action": "play_get_input",
                    "prompt": {
                        "type": "file",
                        "file_name": greeting_url
                    },
                    "input": ["speech", "dtmf"],
                    "on_result": {
                        "type": "url",
                        "url": action_url
                    }
                }
            ]
            active_pipeline = agent_connect_pipeline if app_id else ivr_fallback_pipeline

            # Format lightweight variables and call options as specified in Piopiy v3 REST docs
            first_name = (lead_name or (dossier.name if dossier else "Candidate")).strip().split()[0]
            lead_ref = (precall_data.get("lead_id") or precall_data.get("ticket_id") or precall_data.get("id")) if precall_data else None
            ticket_id = str(lead_ref) if lead_ref else f"TCK-{abs(hash(formatted_phone)) % 10000:04d}"

            call_options = {
                "max_duration_sec": 600,
                "record": True,
                "ring_timeout_sec": 40
            }
            call_variables = {
                "customer_name": first_name,
                "ticket_id": ticket_id
            }

            # Optional bypass: If FORCE_PCMO_OUTBOUND is enabled, skip the AI agent queue
            # and dial the PSTN leg directly via PCMO with an immediate agent bridge
            if FORCE_PCMO_OUTBOUND:
                print(f"Telephony: FORCE_PCMO_OUTBOUND is active. Dispatching direct PCMO call to {telecmi_to}...")
                res = client.pcmo.call(
                    caller_id=caller_id,
                    to_number=telecmi_to,
                    app_id=app_id,
                    pipeline=active_pipeline
                )
                print(f"Telephony: PioPiy direct PCMO call dispatched: {res}")
                body_err = _response_error(res)
                if body_err:
                    raise RuntimeError(body_err)
                req_id = res.get("request") if isinstance(res, dict) and res.get("request") else f"req-{int(time.time())}"
                with _dispatched_calls_lock:
                    _dispatched_calls[req_id] = {
                        "phone": formatted_phone,
                        "status": "QUEUED",
                        "dispatched_at": time.time(),
                        "provider": "piopiy_pcmo",
                        "lead_name": lead_name,
                        "precall_data": precall_data
                    }
                    _phone_to_req[clean_digits] = req_id
                return {"ok": True, "provider": "piopiy_pcmo", "error": None,
                        "request_id": req_id, "status": "QUEUED", "verification_active": False}

            print(f"Telephony: Dispatching Piopiy AI call (caller_id={caller_id}, to={telecmi_to}, agent_id={app_id}, vars={call_variables})...")
            # Pre-register a provisional entry: TeleCMI 'ringing' webhooks can arrive before
            # client.ai.call() returns, and must find something to update.
            pending_id = f"pending-{clean_digits}-{int(time.time())}"
            with _dispatched_calls_lock:
                _dispatched_calls[pending_id] = {
                    "phone": formatted_phone,
                    "status": "DISPATCHING",
                    "dispatched_at": time.time(),
                    "provider": "piopiy_ai",
                    "lead_name": lead_name,
                    "precall_data": precall_data
                }
                _phone_to_req[clean_digits] = pending_id
            try:
                res = client.ai.call(
                    caller_id=caller_id,
                    to_number=telecmi_to,
                    agent_id=app_id,
                    options=call_options,
                    variables=call_variables
                )
                print(f"Telephony: PioPiy AI call dispatched: {res}")
                body_err = _response_error(res)
                if body_err:
                    raise RuntimeError(body_err)

                req_id = res.get("request") if isinstance(res, dict) and res.get("request") else f"req-{int(time.time())}"
                with _dispatched_calls_lock:
                    pending = _dispatched_calls.pop(pending_id, {})
                    early_status = pending.get("status", "DISPATCHING")
                    entry = {
                        "phone": formatted_phone,
                        "status": "QUEUED" if early_status == "DISPATCHING" else early_status,
                        "dispatched_at": pending.get("dispatched_at", time.time()),
                        "provider": "piopiy_ai",
                        "lead_name": lead_name,
                        "precall_data": precall_data
                    }
                    for k in ("call_id", "updated_at"):
                        if k in pending:
                            entry[k] = pending[k]
                    _dispatched_calls[req_id] = entry
                    _phone_to_req[clean_digits] = req_id
                    final_status = entry["status"]

                # Arm delivery verification only if no ringing/connected event has already arrived
                verification_active = final_status in ("DISPATCHING", "QUEUED")
                if verification_active:
                    _schedule_delivery_verification(
                        request_id=req_id,
                        formatted_phone=formatted_phone,
                        lead_name=lead_name,
                        precall_data=precall_data,
                        timeout_secs=CALL_VERIFICATION_TIMEOUT_SECS
                    )

                return {"ok": True, "provider": "piopiy_ai", "error": None,
                        "request_id": req_id, "status": final_status, "verification_active": verification_active}
            except Exception as ai_err:
                with _dispatched_calls_lock:
                    _dispatched_calls.pop(pending_id, None)
                    if _phone_to_req.get(clean_digits) == pending_id:
                        _phone_to_req.pop(clean_digits, None)
                print(f"Telephony: AI call failed ({ai_err}), attempting client.pcmo.call fallback...")
                try:
                    res = client.pcmo.call(
                        caller_id=caller_id,
                        to_number=telecmi_to,
                        app_id=app_id,
                        pipeline=active_pipeline
                    )
                    print(f"Telephony: PioPiy PCMO call dispatched: {res}")
                    body_err = _response_error(res)
                    if body_err:
                        raise RuntimeError(body_err)
                    req_id = res.get("request") if isinstance(res, dict) and res.get("request") else f"req-{int(time.time())}"
                    with _dispatched_calls_lock:
                        _dispatched_calls[req_id] = {
                            "phone": formatted_phone,
                            "status": "QUEUED",
                            "dispatched_at": time.time(),
                            "provider": "piopiy_pcmo",
                            "lead_name": lead_name,
                            "precall_data": precall_data
                        }
                        _phone_to_req[clean_digits] = req_id
                    return {"ok": True, "provider": "piopiy_pcmo", "error": None,
                            "request_id": req_id, "status": "QUEUED", "verification_active": False}
                except Exception as pcmo_err:
                    print(f"Telephony: PCMO dispatch also failed: {pcmo_err}")
                    raise
        except Exception as e:
            print(f"Telephony Error: PioPiy dispatch error: {e}")
            errors.append(str(e))

    # 1b. TeleCMI Legacy REST API fallback
    if config.TELECMI_APP_ID and config.TELECMI_APP_SECRET:
        carrier_configured = True
        try:
            base_url = (getattr(config, "APP_URL", "") or getattr(config, "NGROK_URL", "") or "https://airborne-voice-assistant-hehklcowza-el.a.run.app").rstrip("/")
            answer_url = f"{base_url}/telecmi/answer?direction=outbound&phone={formatted_phone}"
            telecmi_api_url = "https://rest.telecmi.com/v2/make_call"
            
            headers = {
                "Content-Type": "application/json"
            }
            if config.TELECMI_TOKEN:
                headers["Authorization"] = f"Bearer {config.TELECMI_TOKEN}"
                headers["token"] = config.TELECMI_TOKEN
            
            try:
                from_num = int("".join(filter(str.isdigit, str(config.TELECMI_PHONE_NUMBER or ""))))
                to_num = int("".join(filter(str.isdigit, str(telecmi_to))))
            except Exception:
                from_num = config.TELECMI_PHONE_NUMBER or ""
                to_num = telecmi_to

            payload = {
                "appid": config.TELECMI_APP_ID,
                "secret": config.TELECMI_APP_SECRET,
                "from": from_num,
                "to": to_num,
                "answer_url": answer_url
            }
            
            print(f"Telephony: Dispatching TeleCMI REST API call for {formatted_phone}...")
            response = requests.post(telecmi_api_url, json=payload, headers=headers, timeout=10)
            if response.status_code in [200, 201]:
                try:
                    body = response.json()
                except ValueError:
                    body = None
                # TeleCMI reports many failures as HTTP 200 with {"status": "error", "code": ...}.
                body_err = _response_error(body)
                if body_err is None:
                    print(f"Telephony: TeleCMI call initiated successfully: {response.text}")
                    return {"ok": True, "provider": "telecmi_rest", "error": None,
                            "request_id": body.get("request_id") if isinstance(body, dict) else None}
                print(f"Telephony: TeleCMI rejected the call: {response.text}")
                errors.append(body_err)
            else:
                print(f"Telephony: TeleCMI returned HTTP {response.status_code}: {response.text}")
                errors.append(f"HTTP {response.status_code}")
        except Exception as e:
            print(f"Telephony Error: TeleCMI dispatch error: {e}")
            errors.append(str(e))

    # 2. Fallback to Twilio if configured
    if config.TWILIO_ACCOUNT_SID and config.TWILIO_AUTH_TOKEN and Client:
        carrier_configured = True
        try:
            client = Client(config.TWILIO_ACCOUNT_SID, config.TWILIO_AUTH_TOKEN)
            twiml_url = f"{config.NGROK_URL}/answer-call?direction=outbound&phone={formatted_phone}"
            
            call = client.calls.create(
                to=formatted_phone,
                from_=config.TWILIO_PHONE_NUMBER,
                url=twiml_url
            )
            print(f"Telephony: Twilio call created successfully. SID: {call.sid}")
            return {"ok": True, "provider": "twilio", "error": None, "request_id": call.sid}
        except Exception as e:
            print(f"Telephony Error: Failed to create Twilio call: {e}")
            errors.append(str(e))

    # Every configured carrier was tried and none accepted the call: report the failure
    # instead of falling through to simulation mode.
    if carrier_configured:
        release_active_call(formatted_phone)
        error = errors[0] if errors else "no carrier accepted the call"
        print(f"Telephony: Outbound call to {formatted_phone} FAILED: {error}")
        return {"ok": False, "provider": None, "error": error, "request_id": None}

    # 3. Standalone simulation / mock (only when no carrier credentials exist at all, e.g. local dev)
    print("Telephony (Simulation Mode): Dispatched outbound call signal.")
    print(f"Telephony (Simulation Mode): Route: {config.NGROK_URL}/telecmi/answer?direction=outbound&phone={formatted_phone}")
    return {"ok": True, "provider": "simulation", "error": None, "request_id": None}

