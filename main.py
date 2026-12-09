from fastapi import FastAPI, Request, Form, Query, BackgroundTasks, Depends, HTTPException

from fastapi.responses import PlainTextResponse, HTMLResponse, JSONResponse, Response

from fastapi.staticfiles import StaticFiles

try:

    from twilio.twiml.voice_response import VoiceResponse

except ImportError:

    class VoiceResponse:

        def __init__(self):

            self.elements = []

        def play(self, url):

            self.elements.append(f"<Play>{url}</Play>")

        def record(self, **kwargs):

            attrs = " ".join(f'{k}="{v}"' for k, v in kwargs.items())

            self.elements.append(f"<Record {attrs}/>")

        def say(self, text, **kwargs):

            attrs = " ".join(f'{k}="{v}"' for k, v in kwargs.items())

            attr_str = f" {attrs}" if attrs else ""

            self.elements.append(f"<Say{attr_str}>{text}</Say>")

        def __str__(self):

            return f"<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<Response>\n  " + "\n  ".join(self.elements) + "\n</Response>"

import uvicorn

import os

import hmac



from contextlib import asynccontextmanager



import config

import database

import rag

import scheduler

import asyncio

import page_context

import supabase_client

from assistant import handle_conversation, get_greeting_voice_url, run_post_call_pipeline



@asynccontextmanager

async def lifespan(app: FastAPI):

    """

    Starts background services, initializes PostgreSQL database schema,

    and runs the PioPiy AI Agent Worker for real-time signaling.

    """

    import asyncio

    is_testing = os.environ.get("TESTING", "").lower() in ("true", "1") or os.environ.get("PYTEST_CURRENT_TEST") is not None



    if not is_testing:

        database.init_db()

        scheduler.init_scheduler()



    # Launch Piopiy AI agent worker for real-time call signaling

    worker_task = None

    if not is_testing:

        try:

            import piopiy_agent_worker

            if getattr(piopiy_agent_worker, "agent", None):

                worker_task = asyncio.create_task(piopiy_agent_worker.run_worker())

                print("ðŸš€ Piopiy AI Agent Worker background task launched.", flush=True)

        except Exception as e:

            import traceback

            traceback.print_exc()

            print(f"Notice starting piopiy_agent_worker: {e}", flush=True)



    yield



    if worker_task:

        worker_task.cancel()

        try:

            await worker_task

        except asyncio.CancelledError:

            pass



is_testing_mode = os.environ.get("TESTING", "").lower() in ("true", "1") or os.environ.get("PYTEST_CURRENT_TEST") is not None

app = FastAPI(title="Airborne Aviation AI Voice Assistant", lifespan=None if is_testing_mode else lifespan)



# Ensure static directory exists

os.makedirs("static", exist_ok=True)

app.mount("/static", StaticFiles(directory="static"), name="static")



async def require_api_key(request: Request) -> None:

    """

    Guards endpoints that place calls or expose/modify lead data.

    Accepts 'X-API-Key: <secret>' or 'Authorization: Bearer <secret>'.

    Fails closed (503) when config.API_SHARED_SECRET is not set.

    """

    expected = config.API_SHARED_SECRET

    if not expected:

        raise HTTPException(status_code=503, detail="API key auth not configured")



    provided = request.headers.get("x-api-key", "")

    if not provided:

        auth = request.headers.get("authorization", "")

        if auth.lower().startswith("bearer "):

            provided = auth[7:].strip()



    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):

        raise HTTPException(status_code=401, detail="unauthorized")



def get_base_url(request: Request) -> str:

    """

    Dynamically resolves the public base URL from reverse-proxy headers (Cloud Run),

    falling back to config.NGROK_URL or default production domain.

    """

    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"

    host = request.headers.get("x-forwarded-host") or request.headers.get("host")

    if host:

        return f"{proto}://{host}".rstrip("/")

    if config.NGROK_URL:

        return config.NGROK_URL.rstrip("/")

    return "https://airborne-voice-assistant-368523757732.asia-south1.run.app"



WELCOME_MUSIC_URL = "https://storage.googleapis.com/airborne-aviation-media-prod/tts-audio/airborne_welcome_connecting.mp3"



def format_lead_date(dt) -> str:

    """Formats a datetime or timestamp into natural date string like '27th October'."""

    if not dt:

        return "recently"

    if isinstance(dt, str):

        try:

            from datetime import datetime

            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))

        except Exception:

            return "recently"

    try:

        day = dt.day

        suffix = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")

        return f"{day}{suffix} {dt.strftime('%B')}"

    except Exception:

        return "recently"



@app.get("/health")

async def health_check():

    """Lightweight health probe endpoint for Cloud Run and uptime monitoring."""

    return JSONResponse({"status": "ok", "service": "airborne-voice-assistant", "online": True})



@app.get("/")

async def root_status(request: Request):

    """

    Public health & service status endpoint.

    Serves interactive HTML dashboard for browser requests, or JSON for API monitors.

    """

    base_url = get_base_url(request)

    accept = request.headers.get("accept", "")

    if "application/json" in accept and "text/html" not in accept:

        return JSONResponse({

            "service": "Airborne Aviation AI Voice Assistant",

            "version": "1.0.0",

            "status": "healthy",

            "base_url": base_url,

            "endpoints": {

                "docs": f"{base_url}/docs",

                "telecmi_answer": f"{base_url}/telecmi/answer",

                "telecmi_process_recording": f"{base_url}/telecmi/process-recording",

                "telecmi_events": f"{base_url}/telecmi/events",

                "webhooks_new_lead": f"{base_url}/webhooks/new-lead",

                "twilio_answer_call": f"{base_url}/answer-call"

            }

        })



    html_content = f"""<!DOCTYPE html>

<html lang="en">

<head>

    <meta charset="UTF-8">

    <meta name="viewport" content="width=device-width, initial-scale=1.0">

    <title>Airborne Aviation AI Voice Assistant</title>

    <style>

        * {{ box-sizing: border-box; }}

        body {{

            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;

            background: #090e17;

            color: #f1f5f9;

            margin: 0;

            padding: 40px 16px;

            display: flex;

            justify-content: center;

            align-items: center;

            min-height: 100vh;

        }}

        .card {{

            background: #111827;

            border-radius: 16px;

            padding: 36px;

            max-width: 680px;

            width: 100%;

            box-shadow: 0 20px 40px rgba(0,0,0,0.6);

            border: 1px solid #1f2937;

        }}

        .badge {{

            display: inline-flex;

            align-items: center;

            gap: 6px;

            background: rgba(16, 185, 129, 0.15);

            color: #34d399;

            border: 1px solid rgba(16, 185, 129, 0.3);

            font-size: 12px;

            font-weight: 600;

            padding: 5px 12px;

            border-radius: 9999px;

            margin-bottom: 20px;

            text-transform: uppercase;

            letter-spacing: 0.05em;

        }}

        .dot {{ width: 8px; height: 8px; background: #10b981; border-radius: 50%; box-shadow: 0 0 8px #10b981; }}

        h1 {{ margin: 0 0 10px 0; font-size: 26px; color: #ffffff; letter-spacing: -0.02em; }}

        p {{ color: #94a3b8; font-size: 14px; line-height: 1.6; margin: 0 0 28px 0; }}

        .endpoints {{ background: #0b1120; border-radius: 10px; padding: 18px; border: 1px solid #1e293b; }}

        .item {{ display: flex; justify-content: space-between; align-items: center; padding: 12px 0; border-bottom: 1px solid #1e293b; gap: 12px; }}

        .item:last-child {{ border-bottom: none; }}

        .label {{ font-size: 13px; color: #cbd5e1; font-weight: 500; min-width: 170px; }}

        a.link {{ color: #38bdf8; text-decoration: none; font-size: 13px; font-family: monospace; word-break: break-all; }}

        a.link:hover {{ text-decoration: underline; }}

        .actions {{ margin-top: 24px; display: flex; gap: 12px; }}

        .btn {{

            background: #2563eb;

            color: #fff;

            padding: 10px 20px;

            border-radius: 8px;

            font-weight: 600;

            font-size: 14px;

            text-decoration: none;

            display: inline-block;

            transition: background 0.15s;

        }}

        .btn:hover {{ background: #1d4ed8; text-decoration: none; }}

        .btn-subtle {{ background: #1e293b; color: #94a3b8; border: 1px solid #334155; }}

        .btn-subtle:hover {{ background: #334155; color: #fff; }}

    </style>

</head>

<body>

    <div class="card">

        <div class="badge"><div class="dot"></div> System Operational & Ready</div>

        <h1>Airborne Aviation AI Voice Agent</h1>

        <p>Telephony gateway, RAG knowledge engine, and automated CRM pipeline deployed on Google Cloud Run for Airborne Aviation Academy, Dwarka, Delhi.</p>

        <div class="endpoints">

            <div class="item"><span class="label">Swagger API Docs:</span> <a class="link" href="{base_url}/docs" target="_blank">{base_url}/docs</a></div>

            <div class="item"><span class="label">TeleCMI Inbound Answer:</span> <a class="link" href="{base_url}/telecmi/answer" target="_blank">{base_url}/telecmi/answer</a></div>

            <div class="item"><span class="label">TeleCMI Events / CDR:</span> <a class="link" href="{base_url}/telecmi/events" target="_blank">{base_url}/telecmi/events</a></div>

            <div class="item"><span class="label">New Lead Intake:</span> <a class="link" href="{base_url}/webhooks/new-lead" target="_blank">{base_url}/webhooks/new-lead</a></div>

            <div class="item"><span class="label">Twilio Voice Entry:</span> <a class="link" href="{base_url}/answer-call" target="_blank">{base_url}/answer-call</a></div>

        </div>

        <div class="actions">

            <a class="btn" href="{base_url}/docs" target="_blank">Open Swagger UI â†’</a>

            <a class="btn btn-subtle" href="https://www.airborneaviation.in" target="_blank">Visit Academy Website</a>

        </div>

    </div>

</body>

</html>"""

    return HTMLResponse(content=html_content)



@app.post("/internal/rag/query")

async def internal_rag_query(request: Request):

    """
    Internal-only knowledge lookup endpoint. Thin wrapper around rag.query_rag()
    so RAG logic and its pgvector/Cloud SQL connection stay canonical in Cloud Run.

    Auth: requires header 'X-Internal-Secret' matching config.INTERNAL_RAG_SHARED_SECRET.
    If that secret is unset, the endpoint refuses all requests (fails closed).
    """

    if not config.INTERNAL_RAG_SHARED_SECRET:

        return JSONResponse({"error": "internal RAG endpoint not configured"}, status_code=503)



    provided_secret = request.headers.get("x-internal-secret", "")

    if provided_secret != config.INTERNAL_RAG_SHARED_SECRET:

        return JSONResponse({"error": "unauthorized"}, status_code=401)



    try:

        data = await request.json()

    except Exception:

        data = {}



    query = (data.get("query") or "").strip()

    if not query:

        return JSONResponse({"error": "missing 'query'"}, status_code=400)



    limit = int(data.get("limit", 3))

    context = rag.query_rag(query, limit=limit)

    return JSONResponse({"context": context})



@app.get("/webhooks/new-lead")

async def get_new_lead_webhook_info():

    """

    Informational endpoint for the new lead ingestion webhook.

    """

    return {

        "status": "ready",

        "method": "POST",

        "description": "Send new leads via JSON or application/x-www-form-urlencoded POST request.",

        "expected_payload": {

            "name": "Candidate Name (optional, defaults to 'New Lead')",

            "phone": "Candidate phone with country code (e.g. +919953777320) [Required]",

            "email": "Candidate email (optional)",

            "course": "Program of interest (e.g. 'CPL', 'A320 Simulator', 'Cabin Crew') [Optional]"

        }

    }



@app.post("/webhooks/new-lead", dependencies=[Depends(require_api_key)])

async def new_lead_webhook(request: Request):

    """

    Webhook triggered when a new lead is submitted on the website or WhatsApp.

    Ingests the lead into Supabase and schedules an outbound call.

    """

    try:

        content_type = request.headers.get("content-type", "")

        if "application/json" in content_type:

            data = await request.json()

        else:

            form_data = await request.form()

            data = dict(form_data)

            

        name = data.get("name") or data.get("Name") or "New Lead"

        phone = data.get("phone") or data.get("Phone") or data.get("mobile")

        email = data.get("email") or data.get("Email")

        course = data.get("course") or data.get("Course") or "Commercial Pilot License (CPL)"

        education = data.get("education") or data.get("Education")

        city = data.get("city") or data.get("City")

        notes = data.get("notes") or data.get("Notes")

        call_objective = data.get("call_objective") or data.get("objective")

        import webinar_policy
        is_webinar = webinar_policy.is_webinar_lead(data)
        webinar_mode = webinar_policy.webinar_mode() if is_webinar else "normal"
        source_tag = "webinar" if is_webinar else str(data.get("source") or data.get("campaign") or data.get("form") or "").lower()
        if webinar_mode == "script":
            call_objective = webinar_policy.WEBINAR_SCRIPT_OBJECTIVE
        if "webinar" in source_tag or "webinar" in str(course).lower():
            if "webinar" not in str(course).lower():
                course = "Parents' Webinar: Pilot Career"
            if not call_objective:
                call_objective = (
                    "Engage parent/candidate regarding the live Parents' Webinar (Saturday 21 Nov 2:00 PM IST). "
                    "Address any upfront questions on pilot training costs or eligibility, confirm their seat reservation at "
                    "airborneaviation.in/webinar (Rs. 21 registration), and ensure they receive the WhatsApp join link."
                )

        

        if not phone:

            return {"status": "error", "message": "Phone number is required."}

        if webinar_mode == "skip":
            # Webinar registrants must not get the general admission AI call.
            lead = supabase_client.save_lead(name, phone, email, course, status="Cold")
            print(f"Webinar lead {phone}: AI admission call skipped (WEBINAR_AI_CALL_MODE=skip).")
            return {
                "status": "success",
                "message": "Webinar lead registered. AI admission call intentionally skipped.",
                "dispatch_status": "skipped_webinar",
                "lead_id": lead.get("id") if lead else None,
            }



        # Register in PreCallManager for zero-latency prompt compilation & 0ms audio pre-warm

        import precall_manager

        dossier = precall_manager.manager.register_precall(

            phone=phone,

            name=name,

            course_interest=course,

            education=education,

            city=city,

            notes=notes,

            call_objective=call_objective,

            source="WEBHOOK_NEW_LEAD",

            **(await asyncio.to_thread(page_context.build_page_context, {**data, "course": course})),

            prewarm_audio=True

        )



        # Ingest lead into database

        lead = supabase_client.save_lead(name, phone, email, course, status="Cold")

        

        # Instant outbound dispatch within TRAI calling hours (09:00 - 21:00 IST) and concurrency capacity
        precall_dict = dossier.to_dict() if hasattr(dossier, "to_dict") else {}
        dispatch_res = scheduler.schedule_outbound_call(name, phone, delay_seconds=0, precall_data=precall_dict)

        return {
            "status": "success",
            "message": "Lead registered, pre-call dossier compiled, audio pre-warmed, and call dispatched.",
            "dispatch_status": dispatch_res.get("status") if isinstance(dispatch_res, dict) else "dispatched",
            "lead_id": lead.get("id") if lead else None,
            "greeting_text": precall_manager.manager.generate_greeting(dossier, direction="outbound")
        }

    except Exception as e:

        return {"status": "error", "message": str(e)}



@app.post("/api/calls/prefeed", dependencies=[Depends(require_api_key)])

async def api_feed_precall_data(request: Request):

    """

    Feeds lead context to the voice agent BEFORE making a call.

    Pre-compiles the LLM system prompt and pre-warms the opening greeting audio.

    Ensures the subsequent phone call has ZERO mid-call database lag and 0ms initial pickup latency.

    """

    try:

        data = await request.json()

        phone = data.get("phone")

        if not phone:

            return JSONResponse({"status": "error", "message": "Phone number is required."}, status_code=400)



        import precall_manager

        dossier = precall_manager.manager.register_precall(

            phone=phone,

            name=data.get("name", "Candidate"),

            course_interest=data.get("course_interest", "Commercial Pilot License (CPL)"),

            education=data.get("education"),

            age=data.get("age"),

            city=data.get("city"),

            prior_aviation_exp=data.get("prior_aviation_exp"),

            medicals_status=data.get("medicals_status"),

            budget_or_loan=data.get("budget_or_loan"),

            notes=data.get("notes"),

            call_objective=data.get("call_objective"),

            preferred_language=data.get("preferred_language", "Hinglish"),

            custom_instructions=data.get("custom_instructions"),

            source=data.get("source", "PREFEED_API"),

            prewarm_audio=data.get("prewarm_audio", True)

        )



        greeting = precall_manager.manager.generate_greeting(dossier, direction="outbound")

        compiled_prompt = precall_manager.manager.compile_system_prompt(dossier, direction="outbound")



        return JSONResponse({

            "status": "success",

            "message": "Pre-call context successfully fed and cached.",

            "phone": phone,

            "candidate_name": dossier.name,

            "course": dossier.course_interest,

            "generated_greeting": greeting,

            "prewarm_audio_triggered": True,

            "prompt_length_chars": len(compiled_prompt)

        })

    except Exception as e:

        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)



@app.post("/api/calls/dispatch", dependencies=[Depends(require_api_key)])

async def api_dispatch_call_with_prefeed(request: Request, background_tasks: BackgroundTasks):

    """

    Feeds lead context AND immediately triggers the outbound call.

    The agent answers with pre-warmed audio (0ms latency) and full candidate context baked in.

    """

    try:

        data = await request.json()

        phone = data.get("phone")

        if not phone:

            return JSONResponse({"status": "error", "message": "Phone number is required."}, status_code=400)



        import precall_manager

        import telephony

        import webinar_policy

        if webinar_policy.is_webinar_lead(data):
            _wmode = webinar_policy.webinar_mode()
            if _wmode == "skip":
                print(f"Dispatch: webinar lead {phone} - AI admission call skipped (WEBINAR_AI_CALL_MODE=skip).")
                return JSONResponse({
                    "status": "skipped",
                    "message": "Webinar lead: AI admission call intentionally skipped.",
                    "dispatch_status": "skipped_webinar",
                    "phone": phone,
                })
            if _wmode == "script":
                data["call_objective"] = webinar_policy.WEBINAR_SCRIPT_OBJECTIVE
                data["course_interest"] = "Parents' Webinar: Pilot Career"



        # 1. Register & pre-warm

        dossier = precall_manager.manager.register_precall(

            phone=phone,

            name=data.get("name", "Candidate"),

            course_interest=data.get("course_interest", "Commercial Pilot License (CPL)"),

            education=data.get("education"),

            age=data.get("age"),

            city=data.get("city"),

            prior_aviation_exp=data.get("prior_aviation_exp"),

            medicals_status=data.get("medicals_status"),

            budget_or_loan=data.get("budget_or_loan"),

            notes=data.get("notes"),

            call_objective=data.get("call_objective"),

            preferred_language=data.get("preferred_language", "Hinglish"),

            custom_instructions=data.get("custom_instructions"),

            source=data.get("source", "API_DISPATCH"),

            **(await asyncio.to_thread(page_context.build_page_context, data)),

            prewarm_audio=True

        )



        # 2. Dispatch the call now (off the event loop) so a carrier rejection such as

        #    kyc_not_verified is reported to the caller instead of being logged and lost.

        result = await asyncio.to_thread(

            telephony.dispatch_outbound_call, phone, dossier.name, dossier.to_dict()

        )



        if not result.get("ok"):

            status_code = 429 if "concurrency limit" in str(result.get("error", "")).lower() else 502

            return JSONResponse({

                "status": "error",

                "message": "Outbound call was NOT placed.",

                "error": result.get("error"),

                "phone": phone,

                "candidate": dossier.name

            }, status_code=status_code)



        return JSONResponse({

            "status": "success",

            "message": "Outbound call initiated with pre-fed context and delivery verification active.",

            "provider": result.get("provider"),

            "request_id": result.get("request_id"),

            "delivery_status": result.get("status", "QUEUED"),

            "verification_active": result.get("verification_active", False),

            "phone": phone,

            "candidate": dossier.name,

            "course": dossier.course_interest,

            "greeting": precall_manager.manager.generate_greeting(dossier, direction="outbound")

        })

    except Exception as e:

        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)



@app.get("/api/calls/status/{identifier}", dependencies=[Depends(require_api_key)])

async def api_get_call_delivery_status(identifier: str):

    """

    Queries real-time delivery status of an outbound call by phone or request_id.

    Reports whether the call is QUEUED, RINGING, CONNECTED, or FALLBACK_DISPATCHED.

    """

    import telephony

    st = telephony.get_dispatched_call_status(identifier)

    if not st:

        return JSONResponse({"status": "unknown", "message": "No active dispatch record found for this identifier."}, status_code=404)

    return JSONResponse({"status": "found", "call": st})



@app.post("/api/calls/clear-concurrency", dependencies=[Depends(require_api_key)])

async def api_clear_concurrency():

    """Forces immediate reset of all active call concurrency slots."""

    import telephony

    telephony.clear_all_active_calls()

    return {"status": "success", "message": "All concurrency slots cleared."}



@app.get("/api/calls/queue", dependencies=[Depends(require_api_key)])

async def api_get_call_queue():

    """Returns the status of currently active calls and the waiting line queue."""

    import telephony

    return JSONResponse(telephony.get_waiting_queue_status())



@app.post("/api/calls/clear-queue", dependencies=[Depends(require_api_key)])

async def api_clear_call_queue():

    """Clears all pending calls from the waiting line."""

    import telephony

    cleared = telephony.clear_waiting_queue()

    return JSONResponse({"status": "success", "cleared_count": cleared})



@app.get("/api/calls/prefeed/{phone}", dependencies=[Depends(require_api_key)])

async def api_get_precall_data(phone: str):

    """

    Retrieves current pre-call dossier and audio cache status for a phone number.

    """

    import precall_manager

    dossier = precall_manager.manager.get_dossier(phone)

    if not dossier:

        return JSONResponse({"status": "not_found", "message": "No active dossier for this number."}, status_code=404)

    return JSONResponse({

        "status": "found",

        "dossier": dossier.to_dict(),

        "greeting": precall_manager.manager.generate_greeting(dossier, direction="outbound"),

        "audio_url": precall_manager.manager.get_prewarmed_audio_url(phone)

    })



@app.post("/answer-call", response_class=PlainTextResponse)

async def answer_call(

    request: Request,

    background_tasks: BackgroundTasks,

    From: str = Form(None), 

    phone: str = Query(None), 

    direction: str = Query("inbound")

):

    """

    Twilio SIP / Voice entrypoint for inbound and outbound calls.

    Directs the call into the AI processing loop with sub-15ms greeting response.

    """

    import precall_manager

    caller_phone = phone or From or ""

    base_url = get_base_url(request)

    

    # Rapid in-memory dossier check (<1ms)

    dossier = precall_manager.manager.get_dossier(caller_phone) if caller_phone else None

    

    if direction == "inbound":
        import telephony
        if not telephony.register_active_call(caller_phone, direction="inbound"):
            print(f"Twilio Inbound: [BUSY] All {telephony.MAX_CONCURRENT_CALLS} lines busy. Returning busy TwiML for {caller_phone}.")
            resp = VoiceResponse()
            resp.say("All our admissions counselor lines are currently busy. We will call you back shortly.")
            resp.hangup()
            return str(resp)

        if dossier and dossier.name not in ["Candidate", "Future Pilot", "Inbound Caller", "New Lead"]:

            greeting_text = f"Hello {dossier.name}! Captain Navrang here from Airborne Aviation. How can I help you today?"

            greeting_url = precall_manager.manager.get_prewarmed_audio_url(caller_phone) or precall_manager.INBOUND_DEFAULT_GREETING_URL

        else:

            greeting_text = "Hello! Captain Navrang here from Airborne Aviation. How may I help you?"

            greeting_url = precall_manager.INBOUND_DEFAULT_GREETING_URL



        # Save lead and history non-blockingly

        if caller_phone:

            background_tasks.add_task(supabase_client.save_lead, name="Inbound Caller", phone=caller_phone, course="General Inquiry", status="NEW")

            background_tasks.add_task(supabase_client.save_conversation_history, caller_phone, [{"role": "assistant", "content": greeting_text}], direction)

    else:

        # Outbound call path

        lead_name = dossier.name if dossier else "Future Pilot"

        course_interest = dossier.course_interest if dossier else "Commercial Pilot License"

        greeting_text = precall_manager.manager.generate_greeting(dossier, direction="outbound") if dossier else f"Hi {lead_name}, calling from Airborne Aviation Academy regarding {course_interest}."

        greeting_url = precall_manager.manager.get_prewarmed_audio_url(caller_phone) if caller_phone else get_greeting_voice_url(greeting_text)

        if caller_phone:

            background_tasks.add_task(supabase_client.save_conversation_history, caller_phone, [{"role": "assistant", "content": greeting_text}], direction)



    # Twilio Voice Response: instant play

    resp = VoiceResponse()

    resp.play(greeting_url)

    

    # Record caller input and route back to process-recording (absolute URL required by Twilio)

    action_url = f"{base_url}/process-recording?phone={caller_phone}&direction={direction}"

    resp.record(

        action=action_url,

        method="POST",

        max_length=30,

        play_beep=False,

        timeout=4

    )

    return str(resp)



@app.post("/process-recording", response_class=PlainTextResponse)

def process_recording(

    request: Request,

    background_tasks: BackgroundTasks,

    RecordingUrl: str = Form(...),

    phone: str = Query(None),

    direction: str = Query("inbound")

):

    """

    Process caller recording, query RAG, generate reply using LLM, and loop.

    """

    caller_phone = phone or ""

    base_url = get_base_url(request)

    

    # Process speech using Whisper/LLM/TTS

    audio_url, should_hang_up = handle_conversation(RecordingUrl, caller_phone, direction)

    

    resp = VoiceResponse()

    resp.play(audio_url)

    

    if should_hang_up:

        resp.hangup()

        # Schedule post-call processing in a background task

        background_tasks.add_task(run_post_call_pipeline, caller_phone, direction, RecordingUrl)

    else:

        # Continue loop: record caller's next input directly without repeating opening greeting

        action_url = f"{base_url}/process-recording?phone={caller_phone}&direction={direction}"

        resp.record(

            action=action_url,

            method="POST",

            max_length=30,

            play_beep=False,

            timeout=4

        )

        

    return str(resp)



# ==========================================

# TeleCMI Voice API & SIP Trunk Endpoints

# ==========================================



def _agent_connect_pcmo():

    """PCMO that bridges the call to the PioPiy AI agent. Used as the last-resort response so

    an unexpected error in the answer handler still connects the caller instead of hanging up."""

    agent_id = getattr(config, "AGENT_ID", "") or getattr(config, "TELECMI_PIOPIY_APP_ID", "")

    raw_caller = "".join(filter(str.isdigit, str(config.TELECMI_PHONE_NUMBER or "")))

    caller_id = raw_caller if len(raw_caller) > 10 else f"91{raw_caller}"

    return [{

        "action": "connect",

        "params": {

            "caller_id": caller_id,

            "options": {

                "recording": {

                    "enabled": True

                }

            }

        },

        "endpoints": [{"type": "agent", "id": agent_id}],

    }]



@app.head("/telecmi/answer", operation_id="telecmi_answer_head")

async def telecmi_answer_head():

    """Liveness probe some carriers send before dispatching the real webhook."""

    return Response(status_code=200)



@app.get("/telecmi/answer", operation_id="telecmi_answer_get")

@app.post("/telecmi/answer", operation_id="telecmi_answer_post")

async def telecmi_answer(request: Request, background_tasks: BackgroundTasks):

    """

    TeleCMI PIOPIY Answer URL Webhook.

    Returns PCMO instructions in sub-15ms using pre-synthesized inbound greetings

    and non-blocking background CRM synchronization.

    """

    try:

        # Extract parameters from query params, json, or form data

        query_params = dict(request.query_params)

        body_data = {}

        content_type = request.headers.get("content-type", "")

        if "application/json" in content_type:

            try:

                body_data = await request.json()

            except Exception:

                pass

        elif "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:

            try:

                form = await request.form()

                body_data = dict(form)

            except Exception:

                pass



        data = {**query_params, **body_data}

        base_url = get_base_url(request)



        raw_phone = (

            data.get("phone") or 

            data.get("from") or 

            data.get("From") or 

            data.get("caller") or 

            data.get("caller_id") or 

            data.get("cuser") or 

            data.get("customer_number") or

            data.get("call_from") or

            data.get("cli") or

            data.get("user") or

            ""

        )

        caller_phone = str(raw_phone).strip()



        # Format caller phone with +91 if Indian 10-digit number

        if caller_phone and not caller_phone.startswith("+"):

            if caller_phone.isdigit() and len(caller_phone) == 10:

                caller_phone = "+91" + caller_phone

            elif caller_phone.isdigit():

                caller_phone = "+" + caller_phone



        if not caller_phone:

            caller_phone = "guest"



        direction = data.get("direction", "inbound")



        import precall_manager

        import asyncio

        # get_dossier can fall back to a blocking DB query; keep it off the event loop.

        dossier = await asyncio.to_thread(precall_manager.manager.get_dossier, caller_phone) if caller_phone != "guest" else None



        if direction == "inbound":
            import telephony
            if not telephony.register_active_call(caller_phone, direction="inbound"):
                print(f"TeleCMI Inbound: [BUSY] All {telephony.MAX_CONCURRENT_CALLS} agent lines currently engaged for {caller_phone}.")
                if caller_phone != "guest":
                    background_tasks.add_task(
                        supabase_client.save_lead,
                        name="Inbound Lead (Lines Busy)",
                        phone=caller_phone,
                        course="General Inquiry",
                        status="MISSED_CALL_BUSY"
                    )
                busy_audio_url = get_greeting_voice_url("All our admissions counselor lines are currently busy. We have registered your number and our team will call you back shortly. Thank you.")
                return [
                    {"action": "play", "file_name": busy_audio_url},
                    {"action": "hangup"}
                ]

            if dossier and dossier.name not in ["Candidate", "Future Pilot", "Inbound Caller", "TeleCMI Inbound Lead", "New Lead"]:

                greeting_text = f"Hello {dossier.name}! Captain Navrang here from Airborne Aviation. How can I help you today?"

                greeting_url = precall_manager.manager.get_prewarmed_audio_url(caller_phone) or precall_manager.INBOUND_DEFAULT_GREETING_URL

            else:

                greeting_text = "Hello! Captain Navrang here from Airborne Aviation. How may I help you?"

                greeting_url = precall_manager.INBOUND_DEFAULT_GREETING_URL



            # Non-blocking background CRM synchronization

            if caller_phone != "guest":

                background_tasks.add_task(supabase_client.save_lead, name="TeleCMI Inbound Lead", phone=caller_phone, course="General Inquiry", status="NEW")

                background_tasks.add_task(supabase_client.save_conversation_history, caller_phone, [{"role": "assistant", "content": greeting_text}], direction)

        else:

            # Outbound call path

            greeting_text = precall_manager.manager.generate_greeting(dossier, direction="outbound") if dossier else f"Hi, this is Captain Navrang from Airborne Aviation Academy."

            greeting_url = precall_manager.manager.get_prewarmed_audio_url(caller_phone) or "https://storage.googleapis.com/airborne-aviation-media-prod/tts-audio/greeting_navrang.mp3"

            if caller_phone != "guest":

                background_tasks.add_task(supabase_client.save_conversation_history, caller_phone, [{"role": "assistant", "content": greeting_text}], direction)



        # 1. PioPiy AI Agent Mode (Ultra-low-latency WebRTC worker)

        agent_id = getattr(config, "AGENT_ID", "") or getattr(config, "TELECMI_PIOPIY_APP_ID", "")

        raw_caller = "".join(filter(str.isdigit, str(config.TELECMI_PHONE_NUMBER or "")))

        caller_id = raw_caller if len(raw_caller) > 10 else f"91{raw_caller}"



        if agent_id:

            pcmo_response = [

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

                            "id": agent_id

                        }

                    ]

                }

            ]

            print(f"TeleCMI Answer: Bridging call to PioPiy AI Agent {agent_id} (caller={caller_phone})")

            return pcmo_response



        # 2. Legacy Turn-by-Turn IVR Fallback

        action_url = f"{base_url}/telecmi/process-recording?phone={caller_phone}&direction={direction}"

        pcmo_response = [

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

        return pcmo_response

    except Exception as e:

        print(f"TeleCMI Answer Error: {e}")

        return _agent_connect_pcmo()



def extract_recording_url(payload: dict) -> str:
    """
    Extracts audio recording URL from carrier webhook payloads (TeleCMI, Piopiy, Twilio).
    Handles both flat and nested payload schemas:
    - payload["recording"]["file_url"]
    - payload["recording"]["record_url"]
    - payload["record_url"]
    - payload["recording_url"]
    - payload["file_url"]
    - payload["recording_file"]
    """
    if not isinstance(payload, dict):
        return ""
    rec = payload.get("recording")
    if isinstance(rec, dict):
        url = rec.get("file_url") or rec.get("record_url") or rec.get("url") or rec.get("recording_url") or ""
        if url:
            return str(url).strip()
    elif isinstance(rec, str) and rec.strip():
        return rec.strip()
    url = (
        payload.get("record_url")
        or payload.get("recording_url")
        or payload.get("file_url")
        or payload.get("recording_file")
        or payload.get("audio_url")
        or ""
    )
    return str(url).strip()

@app.get("/telecmi/process-recording", operation_id="telecmi_process_recording_get")

@app.post("/telecmi/process-recording", operation_id="telecmi_process_recording_post")

async def telecmi_process_recording(request: Request, background_tasks: BackgroundTasks):

    """

    Process caller recording from TeleCMI / PIOPIY, query RAG/LLM/TTS, and return next PCMO action.

    """

    try:

        base_url = get_base_url(request)

        query_params = dict(request.query_params)

        body_data = {}

        content_type = request.headers.get("content-type", "")

        if "application/json" in content_type:

            try:

                body_data = await request.json()

            except Exception:

                pass

        elif "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:

            try:

                form = await request.form()

                body_data = dict(form)

            except Exception:

                pass



        data = {**query_params, **body_data}

        raw_phone = (

            data.get("phone") or 

            data.get("from") or 

            data.get("From") or 

            data.get("caller") or 

            data.get("caller_id") or 

            data.get("cuser") or 

            data.get("customer_number") or

            ""

        )

        caller_phone = str(raw_phone).strip() or "guest"

        direction = data.get("direction", "inbound")

        raw_speech = (

            data.get("speech") or 

            data.get("transcript") or 

            data.get("text") or 

            data.get("digit") or 

            data.get("digits") or 

            data.get("dtmf") or 

            ""

        )

        if isinstance(raw_speech, dict):

            caller_speech = raw_speech.get("text") or raw_speech.get("transcript") or raw_speech.get("speech") or str(raw_speech)

        else:

            caller_speech = str(raw_speech)

        recording_url = extract_recording_url(data)



        import anyio

        audio_url, should_hang_up = await anyio.to_thread.run_sync(

            handle_conversation, recording_url, caller_phone, direction, caller_speech

        )



        if should_hang_up:

            if caller_phone != "guest":

                background_tasks.add_task(run_post_call_pipeline, caller_phone, direction, recording_url)

            return [

                {"action": "play", "file_name": audio_url},

                {"action": "hangup"}

            ]

        else:

            action_url = f"{base_url}/telecmi/process-recording?phone={caller_phone}&direction={direction}"

            return [

                {

                    "action": "play_get_input",

                    "prompt": {

                        "type": "file",

                        "file_name": audio_url

                    },

                    "input": ["speech", "dtmf"],

                    "on_result": {

                        "type": "url",

                        "url": action_url

                    }

                }

            ]

    except Exception as e:

        print(f"TeleCMI Process Recording Error: {e}")

        return [

            {"action": "play", "file_name": get_greeting_voice_url("Thank you for calling Airborne Aviation Academy.")},

            {"action": "hangup"}

        ]





@app.get("/telecmi/events", operation_id="telecmi_events_get")

@app.post("/telecmi/events", operation_id="telecmi_events_post")

@app.get("/telecmi/debug", operation_id="telecmi_debug_get")

@app.post("/telecmi/debug", operation_id="telecmi_debug_post")

async def telecmi_events(request: Request, background_tasks: BackgroundTasks):

    """

    TeleCMI Debug / Event URL Webhook.

    Receives real-time call lifecycle events (ringing, answered, hangup, CDR).

    Triggers post-call processing on call completion.

    """

    try:

        query_params = dict(request.query_params)



        # Verify the shared webhook token (configured as ?token=... on the TeleCMI

        # Debug/Event URL and/or an X-Webhook-Token header) so arbitrary callers can't

        # forge call-outcome events and trigger CRM writes / post-call pipelines.

        if config.TELECMI_WEBHOOK_TOKEN:

            provided_token = query_params.get("token") or request.headers.get("x-webhook-token") or ""

            if not hmac.compare_digest(provided_token, config.TELECMI_WEBHOOK_TOKEN):

                print("TeleCMI Event Rejected: invalid or missing webhook token")

                return JSONResponse({"status": "error", "message": "Unauthorized"}, status_code=401)



        body_data = {}

        content_type = request.headers.get("content-type", "")

        if "application/json" in content_type:

            try:

                body_data = await request.json()

            except Exception:

                pass

        elif "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:

            try:

                form = await request.form()

                body_data = dict(form)

            except Exception:

                pass



        data = {**query_params, **body_data}

        print(f"[TeleCMI Debug / Event Log]: {data}")



        status = (data.get("status") or data.get("event") or "").lower()

        direction = (data.get("direction") or "inbound").lower()

        

        # TeleCMI v1.3.2 CDRs carry the student in caller_id/cuser (not always 'from'); the academy's own DID
        # must never be recorded as the lead, so extract_event_phone() skips it for both directions.
        import telecmi_events

        caller_phone = telecmi_events.extract_event_phone(data, direction)

        conversation_id = str(data.get("conversation_id") or data.get("conversationId") or "")

        try:
            from alerts import check_telecmi_balance
            billing = data.get("billing") if isinstance(data.get("billing"), dict) else {}
            check_telecmi_balance(billing.get("balance"))
        except Exception as be:
            print(f"TeleCMI balance check notice: {be}")

        provider_call_id = str(data.get("call_id") or data.get("request_id") or data.get("uuid") or data.get("call_uuid") or "")

        recording_url = extract_recording_url(data)

        duration = telecmi_events.extract_event_duration(data)



        if caller_phone and not caller_phone.startswith("+"):

            caller_phone = "+" + caller_phone



        # Update call delivery tracker and release watcher if progressing

        if caller_phone:

            import telephony

            if status in ["ringing", "ring", "in-progress", "early", "progress"]:

                telephony.mark_call_progress(caller_phone, status="RINGING")

            elif status in ["answered", "answer", "connected", "bridge"]:

                telephony.mark_call_progress(caller_phone, status="CONNECTED")

            elif status in ["completed", "hangup", "end", "ended", "terminated"]:

                telephony.mark_call_progress(caller_phone, status="COMPLETED")

            elif status in ["missed", "no-answer", "no_answer", "busy", "rejected", "failed", "cancelled", "unavailable"]:

                telephony.mark_call_progress(caller_phone, status=status.upper())

            else:

                telephony.mark_call_progress(caller_phone, status=status.upper())



        # Forward telephony event to Admin App for real-time UI/timeline update and queue draining

        admin_api_url = os.environ.get("ADMIN_API_URL", "https://airborne-admin-368523757732.asia-south1.run.app")

        shared_secret = config.API_SHARED_SECRET

        if admin_api_url and shared_secret:

            admin_event_payload = {

                **data,

                "phone": caller_phone,

                "callerPhone": caller_phone,

                "providerCallId": provider_call_id,

                "recordingUrl": recording_url,

                "recording_url": recording_url,

                "record_url": recording_url,

                "duration": duration,

                "direction": direction,

                "status": status,

            }

            async def forward_to_admin(payload: dict):

                import httpx

                try:

                    async with httpx.AsyncClient(timeout=8.0) as client:

                        await client.post(

                            f"{admin_api_url.rstrip('/')}/api/v1/telephony/events",

                            json=payload,

                            headers={"X-API-Key": shared_secret, "Content-Type": "application/json"}

                        )

                except Exception as fe:

                    print(f"Notice: Failed to forward telephony event to Admin: {fe}")



            background_tasks.add_task(forward_to_admin, admin_event_payload)



        if telecmi_events.terminal_deduper.is_duplicate(conversation_id or provider_call_id, status):
            print(f"TeleCMI duplicate terminal event ignored (conversation={conversation_id or provider_call_id}, status={status})")
            return {"status": "success", "event_received": True, "event_type": status, "duplicate": True}

        if not caller_phone:
            return {"status": "success", "event_received": True, "event_type": status or "logged", "skipped": "no_lead_phone"}

        # 1. Unanswered, Busy, or Rejected calls -> Schedule 2-hour CRM follow-up in Cloud SQL

        if status in ["missed", "no-answer", "no_answer", "busy", "rejected", "failed", "cancelled", "unavailable"] and caller_phone:

            outcome = "BUSY" if status == "busy" else "NO_ANSWER"

            background_tasks.add_task(

                database.record_call_outcome,

                phone=caller_phone,

                outcome=outcome,

                direction=direction,

                duration=duration,

                recording_url="",

                provider_call_id=provider_call_id

            )

        # 2. Early hangup (answered, but disconnected under 8 seconds) -> Schedule 4-hour CRM follow-up

        elif status in ["completed", "hangup", "end", "ended", "terminated"] and 0 < duration <= 8 and caller_phone:

            background_tasks.add_task(

                database.record_call_outcome,

                phone=caller_phone,

                outcome="EARLY_HANGUP",

                direction=direction,

                duration=duration,

                recording_url=recording_url,

                provider_call_id=provider_call_id

            )

        # 3. Conversed call completed -> Execute full AI qualification, GCS archiving, and CRM sync

        elif status in ["completed", "hangup", "end", "ended", "terminated"] and caller_phone:

            hist = supabase_client.get_conversation_history(caller_phone)

            # Only trigger if session has dialogue history to process

            if hist and len(hist) > 1:

                background_tasks.add_task(run_post_call_pipeline, caller_phone, direction, recording_url, provider_call_id)

            else:

                # Still record standard completed outcome if session had no dialog turns

                background_tasks.add_task(

                    database.record_call_outcome,

                    phone=caller_phone,

                    outcome="COMPLETED",

                    direction=direction,

                    duration=duration,

                    recording_url=recording_url,

                    provider_call_id=provider_call_id

                )



        return {"status": "success", "event_received": True, "event_type": status or "logged"}

    except Exception as e:

        print(f"TeleCMI Event Error: {e}")

        return {"status": "error", "message": str(e)}



if __name__ == "__main__":

    uvicorn.run(app, host="0.0.0.0", port=8000)



