import threading
from datetime import datetime, timedelta, timezone
import telephony
import supabase_client

try:
    from apscheduler.schedulers.background import BackgroundScheduler
    scheduler = BackgroundScheduler()
except ImportError:
    scheduler = None

IST = timezone(timedelta(hours=5, minutes=30))
CALL_WINDOW_START_HOUR = 9    # TRAI Limit: no automated calls before 09:00 IST
CALL_WINDOW_END_HOUR = 21     # TRAI Limit: no commercial calls at or after 21:00 IST (9:00 PM)

# Lead statuses that must never be auto-dialled again.
DO_NOT_CALL_STATUSES = {
    "NOT_INTERESTED", "INVALID_NUMBER", "NOT_ELIGIBLE", "OUT_OF_SERVICE",
    "CONVERTED", "WON", "LOST", "JOINED_OTHERS", "TEST_LEAD", "JOB_SEEKER",
    "LANGUAGE_BARRIER", "LOCATION_OUT_OF_SCOPE", "DND", "RESOLVED",
}

DEFERRED_STAGGER_SECS = 7
_deferred_counts = {}
_deferred_lock = threading.Lock()


def staggered_run_date(reopen: datetime, key: str = "") -> datetime:
    """Spreads jobs deferred to the same window-open moment by DEFERRED_STAGGER_SECS each,
    so they don't all fire at 09:00:00 IST and overrun MAX_CONCURRENT_CALLS."""
    bucket = int(reopen.timestamp())
    with _deferred_lock:
        for old in [b for b in _deferred_counts if b < bucket]:
            _deferred_counts.pop(old, None)
        n = _deferred_counts.get(bucket, 0)
        _deferred_counts[bucket] = n + 1
    return reopen + timedelta(seconds=n * DEFERRED_STAGGER_SECS)


def _run_quota_checks():
    try:
        import alerts
        alerts.check_elevenlabs_quota()
    except Exception as e:
        print(f"Quota check notice: {e}")


def init_scheduler():
    """
    Initializes and starts the background scheduler.
    """
    if scheduler and not scheduler.running:
        scheduler.start()
        try:
            scheduler.add_job(_run_quota_checks, 'interval', hours=6, id="elevenlabs_quota_check",
                              replace_existing=True, next_run_time=datetime.now() + timedelta(seconds=30))
        except Exception as e:
            print(f"Notice: could not schedule quota check: {e}")
        print("Outbound call scheduler started successfully.")
    elif not scheduler:
        print("Notice: 'apscheduler' package not installed. Outbound scheduler operating in mock mode.")

def is_callable_lead(lead) -> bool:
    """A lead may be auto-dialled only if it exists and is not in a do-not-call status."""
    if not lead:
        return False
    for key in ("status", "classification"):
        if str(lead.get(key) or "").strip().upper() in DO_NOT_CALL_STATUSES:
            return False
    return True

def in_call_window(now: datetime = None) -> bool:
    """True when `now` (default: current time) falls inside the permitted IST calling hours."""
    now = (now or datetime.now(IST)).astimezone(IST)
    return CALL_WINDOW_START_HOUR <= now.hour < CALL_WINDOW_END_HOUR

def next_window_open(now: datetime = None) -> datetime:
    """Next moment the calling window opens (09:00 IST), used to defer out-of-hours jobs."""
    now = (now or datetime.now(IST)).astimezone(IST)
    opens = now.replace(hour=CALL_WINDOW_START_HOUR, minute=0, second=0, microsecond=0)
    if now >= opens:
        opens += timedelta(days=1)
    return opens

def trigger_call_job(lead_name: str, lead_phone: str, precall_data: dict = None):
    """
    Background job that triggers the outbound call.
    Skips leads that opted out / are invalid and defers calls outside TRAI limits (09:00-21:00 IST).
    Strictly checks concurrency capacity (MAX_CONCURRENT_CALLS) before dialing.
    """
    print(f"Executing scheduled call for {lead_name} ({lead_phone})...")
    lead = supabase_client.get_lead_by_phone(lead_phone)
    if lead is None:
        # Lead not in CRM yet (e.g. DB unavailable): allow the call, there is no opt-out to honour.
        lead = {}
    elif not is_callable_lead(lead):
        print(f"Skipping call to {lead_phone}: lead status is do-not-call ({lead.get('status')}).")
        return

    if not in_call_window():
        reopen = next_window_open()
        if scheduler:
            scheduler.add_job(
                trigger_call_job, 'date', run_date=staggered_run_date(reopen),
                args=[lead_name, lead_phone, precall_data],
                id=f"call_{lead_phone}_{int(reopen.timestamp())}",
                replace_existing=True,
            )
        print(f"Outside TRAI calling hours (09:00 - 21:00 IST): deferred call to {lead_phone} until {reopen.isoformat()}.")
        return

    result = telephony.dispatch_outbound_call(lead_phone, lead_name, precall_data=precall_data)
    if result.get("ok"):
        print(f"Outbound call successfully initiated/queued for {lead_phone}: {result.get('status')}.")
    else:
        print(f"Failed to initiate outbound call for {lead_phone}: {result.get('error')}.")

def schedule_outbound_call(lead_name: str, lead_phone: str, delay_seconds: int = 0, precall_data: dict = None):
    """
    Dispatches immediately or schedules an outbound call strictly within TRAI calling hours (09:00 - 21:00 IST)
    and strictly within telephony concurrency capacity (MAX_CONCURRENT_CALLS).
    - If in call window and delay_seconds == 0: dispatches instantly. If all lines busy, lines up in FIFO queue.
    - If outside TRAI window: defers automatically until 09:00 AM IST next morning.
    - If delay_seconds > 0: schedules via APScheduler.
    """
    # 1. TRAI Calling Window Check (09:00 - 21:00 IST)
    if not in_call_window():
        reopen = next_window_open()
        job_id = f"call_{lead_phone}_{int(reopen.timestamp())}"
        if scheduler:
            scheduler.add_job(
                trigger_call_job, 'date', run_date=staggered_run_date(reopen),
                args=[lead_name, lead_phone, precall_data],
                id=job_id,
                replace_existing=True,
            )
        print(f"Outside TRAI calling hours (09:00 - 21:00 IST): deferred call to {lead_phone} until {reopen.isoformat()}.")
        return {
            "status": "deferred_trai_hours",
            "message": f"Outside TRAI calling hours (09:00 - 21:00 IST). Call scheduled for {reopen.strftime('%I:%M %p IST on %d %b')}.",
            "scheduled_at": reopen.isoformat()
        }

    # 2. Instant Dispatch when delay_seconds <= 0 (Strictly within Capacity)
    if delay_seconds <= 0:
        print(f"Telephony: Instant dispatch triggered for {lead_name} ({lead_phone}) within TRAI hours...")
        lead = supabase_client.get_lead_by_phone(lead_phone)
        if lead and not is_callable_lead(lead):
            print(f"Skipping call to {lead_phone}: lead status is do-not-call ({lead.get('status')}).")
            return {"status": "skipped", "message": f"Lead status is {lead.get('status')}."}

        # Dispatch via telephony (enforces MAX_CONCURRENT_CALLS capacity & auto-queues in FIFO line if full)
        return telephony.dispatch_outbound_call(
            phone_number=lead_phone,
            lead_name=lead_name,
            precall_data=precall_data
        )

    # 3. Delayed Dispatch via Scheduler
    run_time = datetime.now() + timedelta(seconds=delay_seconds)
    job_id = f"call_{lead_phone}_{int(datetime.now().timestamp())}"
    if scheduler:
        scheduler.add_job(
            trigger_call_job,
            'date',
            run_date=run_time,
            args=[lead_name, lead_phone, precall_data],
            id=job_id
        )
        print(f"Scheduled outbound call for {lead_name} ({lead_phone}) at {run_time}.")
    else:
        print(f"Notice: APScheduler not active. Mock schedule outbound call for {lead_name} ({lead_phone}) at {run_time}.")
    return {"status": "scheduled", "job_id": job_id, "run_time": run_time.isoformat()}
