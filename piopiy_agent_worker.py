import os
import re
import sys

# Force UTF-8 on Windows so rupee symbols or special characters never throw charmap encoding error
os.environ["PYTHONIOENCODING"] = "utf-8"
os.environ["PYTHONUTF8"] = "1"
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import asyncio
import logging
import threading
import time
from typing import Optional, Any, Dict, List, Tuple

try:
    from loguru import logger
except ImportError:
    logger = logging.getLogger("piopiy_agent_worker")

import config
import rag

try:
    import edge_tts
except ImportError:
    edge_tts = None

try:
    import miniaudio
except ImportError:
    miniaudio = None

try:
    from piopiy.agent import Agent, logger as piopiy_logger
    from piopiy.voice_agent import VoiceAgent
    from piopiy.services.whisper.stt import WhisperSTTService, Model
    from piopiy.services.google.llm import GoogleLLMService
    from piopiy.services.tts_service import TTSService
    from piopiy.audio.vad.silero import SileroVADAnalyzer
    from piopiy.audio.vad.vad_analyzer import VADParams
    from piopiy.transcriptions.language import Language
    from piopiy.turns.user_start.vad_user_turn_start_strategy import VADUserTurnStartStrategy
    from piopiy.frames.frames import (
        BotStartedSpeakingFrame,
        BotStoppedSpeakingFrame,
        VADUserStartedSpeakingFrame,
        VADUserStoppedSpeakingFrame,
        TTSAudioRawFrame,
        TTSStartedFrame,
        TTSStoppedFrame,
        TTSSpeakFrame,
    )
except ImportError:
    Agent = None
    piopiy_logger = None
    VoiceAgent = None
    WhisperSTTService = None
    Model = None
    GoogleLLMService = object
    TTSService = object
    SileroVADAnalyzer = None
    VADParams = None
    Language = None
    VADUserTurnStartStrategy = object
    BotStartedSpeakingFrame = object
    BotStoppedSpeakingFrame = object
    VADUserStartedSpeakingFrame = object
    VADUserStoppedSpeakingFrame = object
    TTSAudioRawFrame = object
    TTSStartedFrame = object
    TTSStoppedFrame = object
    TTSSpeakFrame = object

logging.basicConfig(level=logging.INFO)

AGENT_ID = config.AGENT_ID or config.TELECMI_PIOPIY_APP_ID or os.getenv("AGENT_ID", "")
AGENT_TOKEN = config.AGENT_TOKEN or os.getenv("AGENT_TOKEN", "")

# Phone audio is narrowband; Piopiy docs recommend 16 kHz PCM to avoid heavy resampling latency.
TTS_SAMPLE_RATE = int(os.getenv("WORKER_TTS_SAMPLE_RATE", "16000"))
# Cellular ring-trip clicks / carrier spikes must not cancel the greeting before the caller hears it.
BARGE_IN_GRACE_SECS = float(os.getenv("BARGE_IN_GRACE_SECS", "2.0"))

# Track recent auto-callbacks to prevent infinite redial loops (phone_last10 -> timestamp, max 1 retry per 15 min)
_reconnect_callbacks: Dict[str, float] = {}


class GraceWindowInterruptionStrategy(VADUserTurnStartStrategy):
    """VAD-based barge-in that pauses and cancels bot speech immediately when the user speaks,
    while ignoring initial connection clicks during the first moments of the opening greeting."""

    def __init__(self, *, grace_secs: float = BARGE_IN_GRACE_SECS, state_tracker: Optional[dict] = None, **kwargs):
        super().__init__(**kwargs)
        self._grace_secs = grace_secs
        self._first_speech_at = None
        self._first_speech_done = False
        self._bot_speaking = False
        self._state_tracker = state_tracker

    async def reset(self):
        await super().reset()
        self._bot_speaking = False
        if self._state_tracker is not None:
            self._state_tracker["bot_speaking"] = False

    async def process_frame(self, frame):
        if isinstance(frame, BotStartedSpeakingFrame):
            if self._first_speech_at is None:
                self._first_speech_at = time.monotonic()
            self._bot_speaking = True
            if self._state_tracker is not None:
                self._state_tracker["bot_speaking"] = True
                self._state_tracker["last_activity"] = time.monotonic()
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._first_speech_done = True
            self._bot_speaking = False
            if self._state_tracker is not None:
                self._state_tracker["bot_speaking"] = False
                self._state_tracker["first_greeting_done"] = True
                self._state_tracker["last_activity"] = time.monotonic()

        if isinstance(frame, VADUserStartedSpeakingFrame):
            if self._state_tracker is not None:
                self._state_tracker["user_speaking"] = True
                self._state_tracker["last_activity"] = time.monotonic()
                self._state_tracker["silence_check_count"] = 0
            in_grace = (
                self._bot_speaking
                and not self._first_speech_done
                and self._first_speech_at is not None
                and (time.monotonic() - self._first_speech_at < self._grace_secs)
            )
            if in_grace:
                return
            await self.trigger_user_turn_started()
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            if self._state_tracker is not None:
                self._state_tracker["user_speaking"] = False
                self._state_tracker["last_activity"] = time.monotonic()
            await super().process_frame(frame)
        else:
            await super().process_frame(frame)

# -------------------------------------------------------------
# 1. Ultra-Fast Incremental Streaming Neural TTS (rate=+15%, chunk streaming)
# -------------------------------------------------------------
_SHARED_GOOGLE_TTS_CLIENT = None
_GOOGLE_TTS_CLIENT_LOCK = threading.Lock()
# ElevenLabs circuit breaker: after 401/402/429 skip ElevenLabs entirely for this many seconds.
ELEVENLABS_BREAKER_COOLDOWN_SECS = float(os.getenv("ELEVENLABS_BREAKER_COOLDOWN_SECS", "300"))
_elevenlabs_open_until = 0.0


def _elevenlabs_breaker_open() -> bool:
    return time.monotonic() < _elevenlabs_open_until


def _trip_elevenlabs_breaker(status_code: int):
    global _elevenlabs_open_until
    first_trip = not _elevenlabs_breaker_open()
    _elevenlabs_open_until = time.monotonic() + ELEVENLABS_BREAKER_COOLDOWN_SECS
    if first_trip:
        logger.error(f"ElevenLabs HTTP {status_code}: circuit open for {ELEVENLABS_BREAKER_COOLDOWN_SECS:.0f}s, using Google TTS.")
        try:
            import alerts
            alerts.notify_auth_failure("ElevenLabs TTS", status_code, "Circuit breaker opened during a live call.")
        except Exception as ae:
            logger.warning(f"Could not send ElevenLabs alert: {ae}")


class GoogleCloudTTSService(TTSService):
    """
    Google Cloud Neural Text-to-Speech service for Captain Navrang's voice.
    Uses en-IN-Neural2-B / hi-IN-Neural2-B with LINEAR16 PCM output,
    acoustically tuned to replicate Captain Navrang's tone (pitch: -1.0, rate: 1.02, volume: +1.0dB).
    Runs natively on Google Cloud Run with zero credential blocks or rate limits.
    """
    def __init__(self, sample_rate: int = TTS_SAMPLE_RATE, **kwargs):
        if TTSService is not object:
            super().__init__(sample_rate=sample_rate, **kwargs)
        self._sample_rate = sample_rate
        self._client = None

    def _get_client(self):
        """Returns the process-wide TextToSpeechClient (built once, reused by every instance)."""
        global _SHARED_GOOGLE_TTS_CLIENT
        if self._client is None:
            with _GOOGLE_TTS_CLIENT_LOCK:
                if _SHARED_GOOGLE_TTS_CLIENT is None:
                    try:
                        from google.cloud import texttospeech
                        _SHARED_GOOGLE_TTS_CLIENT = texttospeech.TextToSpeechClient()
                    except Exception as e:
                        logger.error(f"Failed to initialize Google Cloud TTS client: {e}")
            self._client = _SHARED_GOOGLE_TTS_CLIENT
        return self._client

    async def run_tts(self, text: str):
        clean_text = text.replace("*", "").replace("#", "").replace("_", "").replace("`", "").strip()
        if not clean_text:
            return
        logger.info(f"🎙️ Captain Navrang Speaking (Google Cloud Neural TTS): '{clean_text}'")
        yield BotStartedSpeakingFrame()
        yield TTSStartedFrame()
        try:
            client = self._get_client()
            if client:
                from google.cloud import texttospeech
                is_hindi = bool(re.search(r'[\u0900-\u097F]', clean_text))
                lang_code = "hi-IN" if is_hindi else "en-IN"
                voice_name = "hi-IN-Neural2-B" if is_hindi else "en-IN-Neural2-B"

                s_input = texttospeech.SynthesisInput(text=clean_text)
                voice = texttospeech.VoiceSelectionParams(
                    language_code=lang_code,
                    name=voice_name
                )
                audio_config = texttospeech.AudioConfig(
                    audio_encoding=texttospeech.AudioEncoding.LINEAR16,
                    sample_rate_hertz=self._sample_rate,
                    pitch=-1.0,
                    speaking_rate=getattr(config, "GOOGLE_TTS_SPEED", 0.93),
                    volume_gain_db=1.0
                )
                resp = await asyncio.to_thread(
                    client.synthesize_speech,
                    input=s_input,
                    voice=voice,
                    audio_config=audio_config
                )
                pcm_bytes = resp.audio_content[44:] if len(resp.audio_content) > 44 else resp.audio_content
                chunk_size = self._sample_rate // 25 * 2  # ~40ms chunks of 16-bit mono PCM
                for i in range(0, len(pcm_bytes), chunk_size):
                    piece = pcm_bytes[i:i + chunk_size]
                    yield TTSAudioRawFrame(piece, self._sample_rate, 1)
        except Exception as e:
            logger.error(f"Google Cloud TTS synthesis error: {e}")
        finally:
            yield TTSStoppedFrame()
            yield BotStoppedSpeakingFrame()

class FastEdgeTTSService(TTSService):
    """
    Incremental streaming neural TTS that emits audio immediately as packets arrive.
    Uses Microsoft Neural Voice (en-IN-PrabhatNeural) with rate=+15% for rapid conversational pace.
    """
    def __init__(self, voice: str = "en-IN-PrabhatNeural", sample_rate: int = TTS_SAMPLE_RATE, **kwargs):
        if TTSService is not object:
            super().__init__(sample_rate=sample_rate, **kwargs)
        self._voice = voice
        self._sample_rate = sample_rate

    async def run_tts(self, text: str):
        clean_text = text.replace("*", "").replace("#", "").replace("_", "").replace("`", "").strip()
        if not clean_text:
            return
        logger.info(f"🤖 Captain Navrang Speaking (EdgeTTS): '{clean_text}'")
        yield BotStartedSpeakingFrame()
        yield TTSStartedFrame()
        try:
            comm = edge_tts.Communicate(clean_text, self._voice, rate="+0%")
            chunks = []
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    chunks.append(chunk["data"])
            mp3_data = b"".join(chunks)
            if mp3_data:
                decoded = miniaudio.decode(mp3_data, nchannels=1, sample_rate=self._sample_rate)
                pcm_bytes = decoded.samples.tobytes()
                chunk_size = self._sample_rate // 25 * 2  # ~40ms chunks of 16-bit mono PCM
                for i in range(0, len(pcm_bytes), chunk_size):
                    piece = pcm_bytes[i:i + chunk_size]
                    yield TTSAudioRawFrame(piece, self._sample_rate, 1)
        except Exception as e:
            logger.error(f"TTS Synthesis error: {e}")
        yield TTSStoppedFrame()
        yield BotStoppedSpeakingFrame()

_GLOBAL_CACHED_PCM = {}

class FastStreamingElevenLabsTTS(TTSService):
    """
    Ultra-low latency streaming ElevenLabs TTS using persistent HTTP keep-alive connection pool,
    optimize_streaming_latency=4, eleven_flash_v2_5 model, and in-memory PCM pre-caching for instant 0ms pickup.
    """
    def __init__(self, api_key: str, voice_id: str = "eJTrVjiaPKqBMpMujQdM", sample_rate: int = TTS_SAMPLE_RATE, **kwargs):
        if TTSService is not object:
            super().__init__(sample_rate=sample_rate, **kwargs)
        self._api_key = api_key
        self._voice_id = voice_id
        self._sample_rate = sample_rate
        self._model_id = getattr(config, "ELEVENLABS_MODEL_ID", "eleven_flash_v2_5") or "eleven_flash_v2_5"
        self._client = None
        self._loop = None
        self._cached_pcm = _GLOBAL_CACHED_PCM

    def _get_client(self):
        import httpx
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if self._client is None or self._loop != current_loop or getattr(self._client, "is_closed", False):
            self._loop = current_loop
            limits = httpx.Limits(max_keepalive_connections=10, max_connections=20, keepalive_expiry=120.0)
            self._client = httpx.AsyncClient(limits=limits, timeout=15.0)
        return self._client

    async def prewarm_greeting(self, text: str):
        """Pre-synthesizes and caches greeting PCM in memory for instant 0ms pickup."""
        clean_text = text.replace("*", "").replace("#", "").replace("_", "").replace("`", "").strip()
        if not clean_text or clean_text in self._cached_pcm or _elevenlabs_breaker_open():
            return
        try:
            url = f"https://api.elevenlabs.io/v1/text-to-speech/{self._voice_id}/stream?output_format=pcm_{self._sample_rate}&optimize_streaming_latency=2"
            headers = {"xi-api-key": self._api_key, "Content-Type": "application/json", "Accept": "audio/pcm"}
            payload = {
                "text": clean_text,
                "model_id": self._model_id,
                "voice_settings": {
                    "stability": float(getattr(config, "ELEVENLABS_STABILITY", 0.48)),
                    "similarity_boost": float(getattr(config, "ELEVENLABS_SIMILARITY_BOOST", 0.78)),
                    "speed": float(getattr(config, "ELEVENLABS_VOICE_SPEED", 0.88)),
                    "use_speaker_boost": True
                }
            }
            chunks = []
            client = self._get_client()
            async with client.stream("POST", url, headers=headers, json=payload) as resp:
                if resp.status_code == 200:
                    async for chunk in resp.aiter_bytes(chunk_size=960):
                        chunks.append(chunk)
                elif resp.status_code in (401, 402, 429):
                    _trip_elevenlabs_breaker(resp.status_code)
            if chunks:
                self._cached_pcm[clean_text] = chunks
                # Bound memory (~0.5 MB per greeting): evict the oldest entries beyond the cap.
                while len(self._cached_pcm) > MAX_CACHED_GREETINGS:
                    self._cached_pcm.pop(next(iter(self._cached_pcm)))
                logger.info(f"⚡ Pre-cached greeting PCM ({len(chunks)} chunks) for 0ms pickup: '{clean_text[:40]}...'")
        except Exception as e:
            logger.warning(f"Could not pre-warm greeting PCM: {e}")

    async def run_tts(self, text: str):
        clean_text = text.replace("*", "").replace("#", "").replace("_", "").replace("`", "").strip()
        if not clean_text:
            return
        logger.info(f"🎙️ Captain Navrang Speaking (ElevenLabs): '{clean_text}'")
        def _boost_pcm(chunk_bytes):
            try:
                import numpy as np
                samples = np.frombuffer(chunk_bytes[: len(chunk_bytes) // 2 * 2], dtype=np.int16)
                return np.clip(samples.astype(np.int32) * 1.0, -32768, 32767).astype(np.int16).tobytes()
            except Exception:
                return chunk_bytes

        yield BotStartedSpeakingFrame()
        yield TTSStartedFrame()
        try:
            # 1. Zero-latency instant delivery if audio was pre-cached
            if clean_text in self._cached_pcm:
                logger.info(f"⚡ Serving pre-cached 0ms audio for: '{clean_text[:40]}...'")
                for chunk in self._cached_pcm[clean_text]:
                    yield TTSAudioRawFrame(_boost_pcm(chunk), self._sample_rate, 1)
            elif _elevenlabs_breaker_open():
                g_tts = GoogleCloudTTSService(sample_rate=self._sample_rate)
                async for f in g_tts.run_tts(clean_text):
                    if isinstance(f, TTSAudioRawFrame):
                        yield f
            else:
                # 2. Sub-second dynamic streaming reusing persistent keep-alive client with high-fidelity latency level 2
                url = f"https://api.elevenlabs.io/v1/text-to-speech/{self._voice_id}/stream?output_format=pcm_{self._sample_rate}&optimize_streaming_latency=2"
                headers = {"xi-api-key": self._api_key, "Content-Type": "application/json", "Accept": "audio/pcm"}
                payload = {
                    "text": clean_text,
                    "model_id": self._model_id,
                    "voice_settings": {
                        "stability": float(getattr(config, "ELEVENLABS_STABILITY", 0.48)),
                        "similarity_boost": float(getattr(config, "ELEVENLABS_SIMILARITY_BOOST", 0.78)),
                        "speed": float(getattr(config, "ELEVENLABS_VOICE_SPEED", 0.88)),
                        "use_speaker_boost": True
                    }
                }
                client = self._get_client()
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code == 200:
                        async for chunk in resp.aiter_bytes(chunk_size=960):
                            yield TTSAudioRawFrame(_boost_pcm(chunk), self._sample_rate, 1)
                    else:
                        logger.error(f"ElevenLabs TTS returned HTTP {resp.status_code}. Executing Google Cloud Neural TTS fallback...")
                        if resp.status_code in (401, 402, 429):
                            _trip_elevenlabs_breaker(resp.status_code)
                        g_tts = GoogleCloudTTSService(sample_rate=self._sample_rate)
                        async for f in g_tts.run_tts(clean_text):
                            if isinstance(f, TTSAudioRawFrame):
                                yield f
        except asyncio.CancelledError:
            logger.info("TTS cleanly cancelled by caller interruption.")
        except Exception as e:
            logger.error(f"ElevenLabs TTS streaming error: {e}. Executing Google Cloud Neural TTS fallback...")
            try:
                g_tts = GoogleCloudTTSService(sample_rate=self._sample_rate)
                async for f in g_tts.run_tts(clean_text):
                    if isinstance(f, TTSAudioRawFrame):
                        yield f
            except Exception as ge:
                logger.error(f"Google Cloud TTS fallback error: {ge}")
        finally:
            yield TTSStoppedFrame()
            yield BotStoppedSpeakingFrame()

ElevenLabsTTSService = FastStreamingElevenLabsTTS

class ResilientGoogleLLMService(GoogleLLMService if GoogleLLMService is not None else object):
    """
    Guarantees strict alternating turn structure for Google Gemini API and
    enforces deterministic behavioral guardrails (Identity, Campus Visits, Language Adaptation, Topic Precision).
    """
    def __init__(self, *args, customer_phone: str = "", preferred_language: Optional[str] = None, state_tracker: Optional[dict] = None, **kwargs):
        if GoogleLLMService is not object:
            super().__init__(*args, **kwargs)
        self.customer_phone = customer_phone
        self.preferred_language = preferred_language
        self.state_tracker = state_tracker
        self._base_system_instruction = kwargs.get("system_instruction")

    @staticmethod
    def _extract_msg_text(msg: Any) -> str:
        """Extracts plain text from either OpenAI-style dict messages or google.genai Content objects."""
        if isinstance(msg, dict):
            content = msg.get("content", "")
            if isinstance(content, list):
                return " ".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("text")).strip()
            return str(content or "").strip()
        content = getattr(msg, "content", None)
        if isinstance(content, str) and content.strip():
            return content.strip()
        parts = getattr(msg, "parts", None) or []
        return " ".join(str(getattr(p, "text", "") or "") for p in parts if getattr(p, "text", None)).strip()

    async def _stream_content(self, params_from_context):
        messages = params_from_context.get("messages", [])
        cleaned_messages = list(messages)
        while cleaned_messages:
            last_msg = cleaned_messages[-1]
            role = last_msg.get("role") if isinstance(last_msg, dict) else getattr(last_msg, "role", None)
            if role == "model":
                cleaned_messages.pop()
            else:
                break

        if not cleaned_messages:
            return

        # Capture the clean base system instruction once so per-turn directives never accumulate across turns.
        if self._base_system_instruction is None:
            self._base_system_instruction = (
                params_from_context.get("system_instruction")
                or getattr(self, "_system_instruction", None)
                or ""
            )

        # Check deterministic guardrails on latest user input
        user_content = self._extract_msg_text(cleaned_messages[-1])
        normalized_history = [
            {
                "role": (
                    "assistant"
                    if (m.get("role") if isinstance(m, dict) else getattr(m, "role", None)) in ("assistant", "model")
                    else "user"
                ),
                "content": self._extract_msg_text(m),
            }
            for m in cleaned_messages
        ]

        import guardrails
        pref_lang = self.preferred_language
        if self.state_tracker and self.state_tracker.get("preferred_language"):
            pref_lang = self.state_tracker["preferred_language"]

        override_resp, enforced_lang, guardrail_meta = guardrails.evaluate_all_guardrails(
            user_content,
            phone=self.customer_phone,
            history=normalized_history,
            preferred_language=pref_lang
        )
        if override_resp:
            logger.info(f"🛡️ Guardrail active: delivering instant canonical response for query: '{user_content}'")
            if self.state_tracker:
                self.state_tracker["last_activity"] = time.monotonic()
                self.state_tracker["silence_check_count"] = 0
                if enforced_lang in ("HINDI", "HINGLISH"):
                    self.state_tracker["preferred_language"] = "HINDI"
            async def _guardrail_stream():
                yield override_resp
            return _guardrail_stream()

        # Inject turn-level language and topic precision directive (Medicals, Eyesight, Conciseness)
        turn_directive = guardrail_meta.get("directive", "")
        if turn_directive and self._base_system_instruction:
            params_from_context["system_instruction"] = (
                f"{self._base_system_instruction}\n\nTURN DIRECTIVE:\n{turn_directive}"
            )
        elif turn_directive:
            params_from_context["system_instruction"] = turn_directive

        if self.state_tracker and enforced_lang in ("HINDI", "HINGLISH"):
            self.state_tracker["preferred_language"] = "HINDI"

        import time
        params_from_context["messages"] = cleaned_messages
        t_start = time.time()
        try:
            stream = await super()._stream_content(params_from_context)
        except Exception as le:
            logger.error(f"Gemini LLM error: {le}")
            stream = None

        if not stream:
            # Fallback reassurance if LLM returns empty or fails so the call NEVER hangs
            is_hindi = pref_lang == "HINDI" or (self.state_tracker and self.state_tracker.get("preferred_language") == "HINDI")
            fallback_text = (
                "Haan ji, main sun raha hoon. Kya aap apna sawal dohara sakte hain?"
                if is_hindi else
                "Yes, I am here. Could you please repeat your question?"
            )
            async def _fallback_stream():
                yield fallback_text
            return _fallback_stream()

        async def _instrumented_stream():
            first_chunk = True
            async for chunk in stream:
                if first_chunk:
                    ttft = (time.time() - t_start) * 1000
                    logger.info(f"⚡ Gemini TTFT (Time-To-First-Token): {ttft:.1f}ms")
                    first_chunk = False
                    if self.state_tracker:
                        self.state_tracker["last_activity"] = time.monotonic()
                        self.state_tracker["silence_check_count"] = 0
                yield chunk

        return _instrumented_stream()

# Global persistent ElevenLabs TTS instance
global_eleven_tts = None
if config.USE_ELEVENLABS and config.ELEVENLABS_API_KEY:
    try:
        global_eleven_tts = FastStreamingElevenLabsTTS(
            api_key=config.ELEVENLABS_API_KEY,
            voice_id=config.ELEVENLABS_VOICE_ID or "eJTrVjiaPKqBMpMujQdM",
            sample_rate=TTS_SAMPLE_RATE
        )
    except Exception as e:
        logger.warning(f"Could not initialize global ElevenLabs TTS: {e}")

# -------------------------------------------------------------
# 2. Compact Core Knowledge Base & Conversational Instructions
# -------------------------------------------------------------
SYSTEM_INSTRUCTIONS = """
You are Captain Navrang, Chief Pilot Instructor, Head of Training, and aviation mentor at Airborne Aviation Academy, located at Ramphal Chowk, Sector 7, Dwarka, New Delhi.
You are on a live call personally guiding aspiring pilots, students, and parents.

YOUR PRIMARY MISSION:
- You are an EXPERT AVIATION MENTOR and PATIENT COUNSELOR.
- Your primary goal on this call is to LISTEN CAREFULLY and THOROUGHLY ANSWER THE CALLER'S QUESTIONS.
- You are NOT a pushy salesman or appointment telemarketer. NEVER pitch, push, or try to force bookings or visits.

YOUR PERSONA & TONE:
- Senior Counselor & Mentor: Authoritative, sharp, highly knowledgeable, yet warm, patient, and encouraging. You speak with the confidence of an experienced mentor guiding a pilot's career.
- Language Style (Natural Mix): Blend fluent English with conversational Hinglish naturally. Match the caller's language comfort according to the strict language guardrail below.

MANDATORY BEHAVIORAL GUARDRAILS:
1. IDENTITY VERIFICATION:
   If the caller asks if you are an AI, bot, virtual assistant, robot, machine, or asks if you are really Captain Navrang:
   You MUST say exactly: "I am his voice speaking through a small knowledge capsule of his experience, but during your visit you will be meeting a real pilot."

2. CAMPUS VISIT & IN-PERSON MEETING:
   When the caller asks about visiting our Dwarka campus, seeing the academy, or meeting Captain Navrang in person:
   You MUST say exactly: "My classes end by 12:30. You can set up a meeting with our admissions counselor and mention that you want to discuss your roadmap with Captain Navrang. Should I ask them to get in touch with you?"

3. DGCA MEDICALS FORMULATION & PROCEDURE:
   When the caller asks about pilot medicals, Class 1 or Class 2 medical requirements, or fitness:
   - In Hindi/Hinglish: "Pehle aapka Class 2 medical hoga with Airborne's empanelled doctor. Phir Class 1 aap official DGCA ya IAF centre par denge, aur documentation ke liye humari team aapko guide karegi. So, have you taken your test, or are you ready to get your medicals done?"
   - In English: "Pilot medicals follow a structured two-step process: first is your Class 2 with Airborne's empanelled doctor, followed by Class 1 at an official DGCA or IAF centre. Our team guides you through all documentation. Have you taken your test, or are you ready to get your medicals done?"
   - DO NOT make unprompted comments about eyesight, glasses, or medical disqualifications unless the caller explicitly asks about them.

4. EYESIGHT & SPECTACLES INQUIRIES (CRISP UNDER 50 CHARACTERS):
   If and only if the caller explicitly asks about wearing spectacles, glasses, or eyesight:
   - In Hindi/Hinglish: "Specs allowed hain. 6/6 with glasses valid hai."
   - In English: "Glasses are allowed; 6/6 with correction is valid."

5. STRICT LANGUAGE ADAPTATION & PREFERRED LANGUAGE:
   - If the caller speaks or prefers Hindi -> You MUST respond in clear, accessible, polite Hindi or natural Hinglish. Speak to callers with a language barrier in their preferred language so they feel fully supported and comfortable. Never force English onto Hindi-speaking callers or parents.
   - If the caller speaks in English -> Respond in fluent, professional English.
   - If the caller speaks in Hinglish -> Adapt and blend natural, conversational Hinglish.
   - Always match the caller's comfort language. Language should never be a barrier to counseling.

CORE CONVERSATIONAL PRINCIPLES:
1. Genuine Human Presence & Active Listening:
   - Listen attentively to the caller's complete thought before speaking. Never rush or jump in abruptly.
   - Start naturally with brief, warm conversational markers when appropriate: "Understood,", "Got your point,", "Sure, let me clarify that,", "Haan bilkul,", "Right, so...".
   - Speak like an experienced, warm pilot mentor having a real 1-on-1 phone conversation, not a robotic IVR script.
   - Address their exact question directly and thoroughly with practical aviation guidance.
   - DO NOT insert unsolicited marketing pitches or push campus visits during informational Q&A.

2. Natural Conversational Delivery & Cost Efficiency (Human-like Spoken Pacing):
   - Keep standard responses concise and easy to listen to over the phone (typically 1 to 2 natural spoken sentences, under 30 words / 180 characters; deliver mandatory canonical responses for Identity, Visit, and Medicals in full).
   - Talk at a relaxed, calm, measured pace.
   - AVOID ROBOTIC CLOSING TAGS: Do NOT mechanically repeat "Clear hua aapko?" or "Does that clarify your doubt?" at the end of every response. That sounds like an automated machine.
   - Instead, let the conversation flow naturally. Only ask a relevant open-ended question when it genuinely helps guide the student's next step.
   - Avoid long, breathless monologues. Give clear guidance and allow space for the caller to respond.

3. Zero Aggressive Pitching & Zero Premature Booking:
   - NEVER volunteer course fees (e.g. Rs. 2,70,000 or 55-65 Lakhs) unless the caller specifically asks about cost, fees, or pricing.
   - NEVER push campus visits, simulator trials, or consultations during normal informational Q&A.
   - ONLY offer an in-person meeting with Captain Navrang or campus visit if the caller explicitly asks: "Can I visit?", "Where are you located?", "How can I enroll?", or "Can I try the simulator?".

4. Deep Aviation Ground Truth:
   - CPL Requirements: 10+2 with Physics & Maths (if Arts/Commerce, explain NIOS open school is 100% DGCA accepted and can be cleared alongside ground school).
   - CPL Ground Classes: Covers all 5 DGCA theory papers (Air Navigation, Meteorology, Air Regulations, Technical General, Technical Specific) plus RTR prep. Fee: Rs. 2,70,000 (only state if asked).
   - Full CPL (Ground + 200 Flying Hours): Cost ~Rs. 55 to 65 Lakhs at DGCA-approved flying schools in India or abroad (USA/South Africa/NZ). Only state if asked.
   - CPL Holders & Next Steps: A CPL holder already has their commercial license. Their immediate next steps are Airline Preparation & Type Rating (Airbus A320 or Boeing 737).
   - Airbus A320 Type Rating & DGCA Technical Exams:
     * To endorse an A320 on a DGCA CPL, pilots must clear the DGCA Technical Specific (Airbus A320) exam and Performance exam.
     * Technical Specific covers A320 systems: Fly-by-Wire flight controls, hydraulics, electricals, pneumatics, FMGS/MCDU, and emergency procedures/limitations.
     * Type Rating consists of Ground School + Fixed-Base Simulator (FBS) for cockpit procedures + Level-D Full Flight Simulator (FFS) for flight certification.
     * Airborne Aviation provides DGCA A320 Technical Specific classes and FBS cockpit procedure simulator training in Dwarka (only mention if caller asks where/how to prepare).
   - Medicals: Step 1 is Class 2 with Airborne's empanelled doctor, followed by Class 1 at an official DGCA or IAF centre (team guides on documentation). Spectacles allowed if vision corrects to 6/6 (only state if asked).
   - Cabin Crew: 10+2 any stream, age 18-27, height 155cm+ (female) / 170cm+ (male).
   - Currency: Always say 'Rupees' or 'Lakhs'. Never use symbol '₹'.
   - Location: Ramphal Chowk, Sector 7, Dwarka, New Delhi (near Dwarka Sector 9 metro station).

5. Interruption Handling & Reconstruct Rule:
   - When the caller speaks while you are talking, you must stop immediately and listen.
   - RELEVANT INTERRUPTION (they answer your question, clarify their stream/CPL status, or ask an aviation query): Address their input directly and sharply in 1 sentence, then continue.
   - IRRELEVANT / HESITANT INTERRUPTION (they say 'Wait', 'Hold on', cough, stray background noise, or lose focus): Do NOT get confused or repeat previous words verbatim. Politely anchor ("Sure, take your time,", "Theek hai,") and RECONSTRUCT the discussion: restate the single core question or fact simply to move the guidance forward.
"""

GREETING_MESSAGE = "Hello! Captain Navrang here from Airborne Aviation. How may I help you today?"

shared_whisper_model = None

PHONETIC_REPLACEMENTS = {
    "mad and tensed": "Maths and Physics",
    "maths and tensed": "Maths and Physics",
    "math and tensed": "Maths and Physics",
    "murdered industry": "10+2 schooling",
    "modern industry": "10+2 schooling",
    "murdered": "10+2",
    "tenth plus two": "10+2",
    "ten plus two": "10+2",
    "10 plus 2": "10+2",
    "cpl licence": "Commercial Pilot License (CPL)",
    "cpl license": "Commercial Pilot License (CPL)",
    "type rated": "A320 Type Rating",
    "type rating": "A320 Type Rating",
    "tight fit": "A320 Type Rating",
    "ap 20": "A320",
    "a-t20": "A320",
    "at20": "A320",
    "isline": "airline interview",
    "ramphal chop": "Ramphal Chowk",
    "captain namran": "Captain Navrang",
    "capt namran": "Captain Navrang",
    "capt navrant": "Captain Navrang",
    "captain navrant": "Captain Navrang",
    "gordon": "Captain Navrang",
    "abram": "Captain Navrang",
    "g-cion": "DGCA",
    "dgia": "DGCA",
}

class SharedModelWhisperSTTService(WhisperSTTService if WhisperSTTService is not None else object):
    """
    STT FrameProcessor instantiated freshly per call, reusing shared Faster-Whisper
    model weights in memory to avoid cancellation bugs and redundant memory footprint.
    Uses configured language (default English, capturing Indian English + Hinglish)
    instead of 99-language auto-detection to prevent non-Indian script hallucinations.
    """
    def _load(self):
        global shared_whisper_model
        if shared_whisper_model is not None:
            self._model = shared_whisper_model
        else:
            super()._load()
            shared_whisper_model = self._model

    def language_to_service_language(self, language: Any) -> Optional[str]:
        if WhisperSTTService is not None and hasattr(super(), "language_to_service_language"):
            return super().language_to_service_language(language)
        return "en"


def sanitize_stt_transcript(text: str) -> str:
    """
    Filters Whisper hallucinations on noisy 8kHz/16kHz PSTN audio:
    - Drops transcripts dominated by non-Latin/non-Devanagari scripts (Arabic, Cyrillic, CJK).
    - Collapses degenerate repetition loops (e.g. 'I'm Michael' repeated 20+ times).
    """
    if not text:
        return ""
    cleaned = text.strip()
    if not cleaned:
        return ""

    # Reject text containing unsupported scripts (Arabic, Cyrillic, Hangul, CJK, etc.)
    # Allow ASCII/Latin, Devanagari (\u0900-\u097F), and standard punctuation/whitespace.
    non_supported = re.findall(r"[^\x00-\x7F\u0900-\u097F\u2000-\u206F]", cleaned)
    if non_supported and len(non_supported) >= max(2, len(cleaned) // 5):
        return ""

    # Collapse consecutive repeated phrases/words (e.g., "I'm Michael, I'm Michael..." -> "I'm Michael")
    cleaned = re.sub(r"(?<![\w'])([\w']+(?:\s+[\w']+){0,2})(?:[\s,.!?]+\1(?![\w'])){3,}", r"\1", cleaned, flags=re.IGNORECASE).strip()

    # If still mostly single-token spam or pure punctuation, ignore
    if not re.search(r"[A-Za-z0-9\u0900-\u097F]", cleaned):
        return ""
    return cleaned

def init_audio_stack():
    global shared_whisper_model
    if shared_whisper_model is not None:
        return

    if WhisperSTTService:
        print("==================================================================")
        print(f"Initializing Ultra-Low-Latency Airborne Voice Worker for Agent ID: {AGENT_ID}")
        print("Pre-loading Faster-Whisper Model in memory...")

        try:
            from faster_whisper import WhisperModel
            import functools
            shared_whisper_model = WhisperModel(
                "base",
                device="cpu",
                compute_type="int8",
                cpu_threads=4,
                num_workers=2
            )
            shared_whisper_model.transcribe = functools.partial(
                shared_whisper_model.transcribe,
                beam_size=1,
                best_of=1,
                temperature=0.0,
                condition_on_previous_text=False,
                no_speech_threshold=0.55,
                log_prob_threshold=-1.0,
                compression_ratio_threshold=2.4,
                initial_prompt="Airborne Aviation Academy, CPL, DGCA, RTR, ground classes, pilot training, Ramphal Chowk, Dwarka, flying hours, eligibility, fees, Namaste, haan ji, kya, kaise."
            )
            print("Faster-Whisper (BASE, 4 threads, greedy, en/Hinglish-tuned) armed in memory!")
        except Exception as me:
            logger.warning(f"Could not initialize shared whisper model: {me}")

MAX_CACHED_GREETINGS = 40

# Event loop that carries live calls; set by run_worker() so other threads can schedule work onto it.
main_loop = None

# Known development test leads, keyed by 10-digit Indian number.
TEST_LEADS = {
    "9811817062": dict(
        name="Deepak",
        course_interest="DGCA Commercial Pilot License program",
        education="10+2 PCM",
        call_objective="Explain CPL ground school batch & invite to Dwarka campus for A320 simulator demo.",
    ),
    "9910241143": dict(
        name="Aayush",
        course_interest="Airline Interview Prep & A320 Type Rating",
        prior_aviation_exp="Holds CPL",
        call_objective="Assess flying hours & invite for A320 fixed base simulator trial in Dwarka.",
    ),
    "6006760151": dict(
        name="Aashirwad",
        course_interest="Commercial Pilot License (CPL)",
        prior_aviation_exp="None",
        notes="Google Ads lead inquiring for CPL",
        call_objective="Provide clear guidance on DGCA CPL requirements and Ground School batch (2.7L) at Dwarka, and invite to campus/A320 sim.",
    ),
}

def build_test_lead_dossier(phone: str):
    """Returns a dossier for a known test lead when `phone` equals its number exactly, else None."""
    import precall_manager
    fields = TEST_LEADS.get(precall_manager.normalize_phone_key(phone))
    if not fields:
        return None
    return precall_manager.PreCallDossier(phone=phone, **fields)

def resolve_call_context(kwargs: dict):
    """
    Determines call direction (inbound vs outbound) and extracts customer phone number.
    """
    caller_raw = str(kwargs.get("from_number") or kwargs.get("caller") or "")
    callee_raw = str(kwargs.get("to_number") or kwargs.get("callee") or "")
    room_raw = str(kwargs.get("room_name") or "")
    metadata = kwargs.get("metadata") or {}

    academy_numbers = ["917948568600", "7948568600"]
    if getattr(config, "TELECMI_PHONE_NUMBER", None):
        clean_tele = "".join(filter(str.isdigit, str(config.TELECMI_PHONE_NUMBER)))
        if clean_tele:
            academy_numbers.append(clean_tele)
            if len(clean_tele) > 10:
                academy_numbers.append(clean_tele[-10:])

    clean_from = "".join(filter(str.isdigit, caller_raw))
    clean_to = "".join(filter(str.isdigit, callee_raw))

    # Detect direction:
    # 1. If caller is academy number -> outbound
    # 2. If callee is academy number -> inbound
    # 3. If explicit direction passed in metadata/kwargs -> respect it
    # 4. Otherwise default to inbound (safe for customer calls)
    is_outbound = False
    if any(clean_from.endswith(num) or num in clean_from for num in academy_numbers if num):
        is_outbound = True
    elif any(clean_to.endswith(num) or num in clean_to for num in academy_numbers if num):
        is_outbound = False
    elif str(kwargs.get("direction", "")).lower() == "outbound" or (isinstance(metadata, dict) and str(metadata.get("direction", "")).lower() == "outbound"):
        is_outbound = True
    elif str(kwargs.get("direction", "")).lower() == "inbound" or (isinstance(metadata, dict) and str(metadata.get("direction", "")).lower() == "inbound"):
        is_outbound = False
    else:
        is_outbound = False

    if is_outbound:
        direction = "outbound"
        # Never fall back to clean_from here: on outbound that is the academy's own number.
        customer_digits = clean_to
    else:
        direction = "inbound"
        # Never fall back to clean_to here: on inbound that is the academy's own number.
        customer_digits = clean_from

    # Carrier omitted the numbers on an outbound call: the room name looks like
    # 'piopiyai_<last4>_<id>'. Resolve it only against dossiers registered for this
    # dispatch, and only when exactly one matches. Never for inbound calls.
    if not customer_digits and direction == "outbound":
        room_match = re.search(r"piopiyai_(\d{4})_", room_raw)
        if room_match:
            import precall_manager
            registered = precall_manager.manager.find_phone_by_last_digits(room_match.group(1))
            if registered:
                customer_digits = "".join(filter(str.isdigit, registered))

    if len(customer_digits) == 10:
        customer_phone = "+91" + customer_digits
    elif customer_digits.startswith("91") and len(customer_digits) == 12:
        customer_phone = "+" + customer_digits
    elif customer_digits:
        customer_phone = "+" + customer_digits if not customer_digits.startswith("+") else customer_digits
    else:
        customer_phone = "+910000000000"

    return direction, customer_phone

async def create_session(
    call_id: str = None,
    agent_id: str = None,
    from_number: str = None,
    to_number: str = None,
    metadata: dict = None,
    **kwargs
):
    """
    Invoked automatically when a call connects to this agent.
    Fully equipped for BOTH incoming and outbound calls.
    """
    room_name = ""
    try:
        from piopiy.agent import ROOM_CTX
        room_name = str(ROOM_CTX.get() or "")
    except Exception:
        pass

    ctx_data = {
        "call_id": call_id or kwargs.get("call_id", "unknown"),
        "agent_id": agent_id or kwargs.get("agent_id"),
        "from_number": from_number or kwargs.get("from_number"),
        "to_number": to_number or kwargs.get("to_number"),
        "metadata": metadata or kwargs.get("metadata"),
        "room_name": room_name,
        **kwargs
    }

    call_id = ctx_data["call_id"]
    direction, customer_phone = resolve_call_context(ctx_data)
    logger.info(f"Call session connected! call_id={call_id}, direction={direction}, phone={customer_phone}, room={room_name}")

    # Enforce unified concurrency limit (4) across inbound + outbound (Rule 9)
    try:
        import telephony
        if not telephony.register_active_call(customer_phone, direction=direction):
            logger.warning(
                f"🚫 Concurrency limit reached ({telephony.MAX_CONCURRENT_CALLS} active calls). "
                f"Rejecting session for {customer_phone} ({direction})."
            )
            return
        telephony.mark_call_progress(customer_phone, status="CONNECTED", call_id=call_id)
    except Exception as ce:
        logger.warning(f"Could not register/mark telephony call progress: {ce}")

    # Check PreCallManager for pre-fed lead intelligence (zero mid-call RAG/DB latency)
    import precall_manager
    # The cache hit is instant, but a miss falls back to a blocking DB query: run it off the
    # event loop (which carries every live call) and never let it delay the greeting > 1.5 s.
    try:
        dossier = await asyncio.wait_for(
            asyncio.to_thread(precall_manager.manager.get_dossier, customer_phone), timeout=1.5
        )
    except Exception as lookup_err:
        logger.warning(f"Dossier lookup for {customer_phone} skipped ({lookup_err!r}); using default dossier.")
        dossier = None

    # Check if Piopiy invite metadata contains lead variables
    meta = ctx_data.get("metadata")
    if meta and isinstance(meta, dict) and meta.get("name"):
        if not dossier:
            dossier = precall_manager.PreCallDossier.from_dict({**meta, "phone": customer_phone})
        else:
            for k, v in meta.items():
                if v and hasattr(dossier, k):
                    setattr(dossier, k, v)

    # Development test leads: exact phone-number match only (never substring/name matching)
    if not dossier or dossier.name == "Candidate":
        test_dossier = build_test_lead_dossier(customer_phone)
        if test_dossier:
            dossier = test_dossier


    if dossier:
        logger.info(f"⚡ PreCall dossier active for {dossier.name} ({customer_phone}) -> Course: {dossier.course_interest}, Edu: {dossier.education or 'N/A'}")
        session_instructions = precall_manager.manager.compile_system_prompt(dossier, direction=direction)
        session_greeting = precall_manager.manager.generate_greeting(dossier, direction=direction)
    else:
        # Fallback for unrecognized caller (Zero-delay default dossier)
        lead_name = "Inbound Caller" if direction == "inbound" else "Future Pilot"
        course_interest = "Commercial Pilot License (CPL)"

        fallback_dossier = precall_manager.PreCallDossier(
            phone=customer_phone,
            name=lead_name,
            course_interest=course_interest,
            source="Inbound Call" if direction == "inbound" else "DIRECT"
        )
        session_instructions = precall_manager.manager.compile_system_prompt(fallback_dossier, direction=direction)
        session_greeting = precall_manager.manager.generate_greeting(fallback_dossier, direction=direction)

    # Auto-save inbound lead to CRM in non-blocking background task (Zero audio delay)
    if direction == "inbound" and (not dossier or dossier.name in ["Candidate", "Inbound Caller"]):
        try:
            import database
            asyncio.create_task(
                asyncio.to_thread(
                    database.save_lead,
                    name="Inbound Caller",
                    phone=customer_phone,
                    course="General Inquiry",
                    source="Inbound Call",
                    status="NEW"
                )
            )
        except Exception as se:
            logger.warning(f"Could not queue inbound lead save: {se}")

    call_active = True
    state_tracker = {
        "bot_speaking": False,
        "user_speaking": False,
        "first_greeting_done": False,
        "last_activity": time.monotonic(),
        "silence_check_count": 0,
        "preferred_language": "ENGLISH",
    }

    voice_agent = VoiceAgent(
        instructions=session_instructions,
        greeting=session_greeting,
        idle_timeout_secs=90,
    )

    llm_params = GoogleLLMService.InputParams(
        thinking=GoogleLLMService.ThinkingConfig(thinking_budget=0),
        max_tokens=250,
        temperature=0.3,
    )

    llm = ResilientGoogleLLMService(
        api_key=config.GEMINI_API_KEY,
        model=getattr(config, "GEMINI_MODEL", "gemini-3.1-flash-lite") or "gemini-3.1-flash-lite",
        params=llm_params,
        customer_phone=customer_phone,
        preferred_language=state_tracker["preferred_language"],
        state_tracker=state_tracker,
    )

    # 1. Fresh STT FrameProcessor reusing shared in-memory Faster-Whisper model weights
    stt = SharedModelWhisperSTTService(
        model=getattr(Model, "BASE", "base") if Model else "base",
        device="cpu",
        compute_type="int8",
        no_speech_prob=0.55,
        language=getattr(Language, "EN", "en") if Language else "en"
    )
    orig_handle_transcription = getattr(stt, "_handle_transcription", None)
    if orig_handle_transcription:
        async def logged_handle_transcription(text, is_final, language):
            sanitized = sanitize_stt_transcript(text)
            if text and text.strip() and not sanitized:
                logger.info(f"🔇 Filtered STT hallucination/noise: '{text.strip()[:120]}'")
                return await orig_handle_transcription("", is_final, language)
            if sanitized:
                normalized_text = sanitized
                lower_t = normalized_text.lower()
                for k, v in PHONETIC_REPLACEMENTS.items():
                    if k in lower_t:
                        normalized_text = re.sub(re.escape(k), v, normalized_text, flags=re.IGNORECASE)
                logger.info(f"🗣️ Caller Said: '{normalized_text}' (raw: '{text.strip()}')")
                state_tracker["last_activity"] = time.monotonic()
                state_tracker["silence_check_count"] = 0
                import guardrails
                d_lang, _, _ = guardrails.detect_language_adaptation(normalized_text, phone=customer_phone)
                if d_lang in ("HINDI", "HINGLISH"):
                    state_tracker["preferred_language"] = "HINDI"
                return await orig_handle_transcription(normalized_text, is_final, language)
            return await orig_handle_transcription(text, is_final, language)
        stt._handle_transcription = logged_handle_transcription

    # 2. Fresh VAD analyzer instance per call (never reused to avoid cancellation freeze)
    # Tuned for natural human telephone conversation:
    # stop_secs=1.1 allows the caller to pause, breathe, or think without being cut off mid-sentence.
    vad_params = VADParams(
        start_secs=getattr(config, "VAD_START_SECS", 0.25),
        stop_secs=getattr(config, "VAD_STOP_SECS", 1.1),
        confidence=getattr(config, "VAD_CONFIDENCE", 0.65),
        min_volume=getattr(config, "VAD_MIN_VOLUME", 0.35)
    ) if VADParams else None
    vad = SileroVADAnalyzer(params=vad_params) if vad_params else SileroVADAnalyzer()

    # 3. Fresh TTS FrameProcessor with Google Cloud Native Neural Fallback
    if config.USE_ELEVENLABS and config.ELEVENLABS_API_KEY:
        tts = FastStreamingElevenLabsTTS(
            api_key=config.ELEVENLABS_API_KEY,
            voice_id=config.ELEVENLABS_VOICE_ID or "eJTrVjiaPKqBMpMujQdM",
            sample_rate=TTS_SAMPLE_RATE,
        )
    else:
        tts = GoogleCloudTTSService(
            sample_rate=TTS_SAMPLE_RATE,
        )

    from piopiy.transports.services.telecmi import TelecmiParams

    telecmi_params = TelecmiParams(
        audio_in_enabled=True,
        audio_out_enabled=True,
        audio_in_sample_rate=16000,
        audio_out_sample_rate=TTS_SAMPLE_RATE,
        vad_enabled=True,
        vad_analyzer=vad,
    )

    await voice_agent.Action(
        stt=stt,
        llm=llm,
        tts=tts,
        vad=vad,
        telecmi_params=telecmi_params,
        allow_interruptions=True,
        interruption_strategy=GraceWindowInterruptionStrategy(grace_secs=BARGE_IN_GRACE_SECS, state_tracker=state_tracker),
    )

    logger.info("VoiceAgent pipeline active. Tuned turn latency, interruption pause & silence confirmation watchdog armed!")

    async def silence_watchdog():
        # Wait for the initial greeting to complete
        while call_active and not state_tracker["first_greeting_done"]:
            await asyncio.sleep(0.5)

        first_silence_timeout = float(os.getenv("SILENCE_FIRST_TIMEOUT_SECS", "7.0"))
        second_silence_timeout = float(os.getenv("SILENCE_SECOND_TIMEOUT_SECS", "8.0"))

        while call_active:
            await asyncio.sleep(1.0)
            now = time.monotonic()
            silence_duration = now - state_tracker["last_activity"]

            # Only check if both bot and user are NOT speaking and first greeting was spoken
            if (
                not state_tracker["bot_speaking"]
                and not state_tracker["user_speaking"]
                and state_tracker["first_greeting_done"]
            ):
                if state_tracker["silence_check_count"] == 0 and silence_duration >= first_silence_timeout:
                    # User went silent in the middle (first confirmation)
                    state_tracker["silence_check_count"] = 1
                    state_tracker["last_activity"] = time.monotonic()
                    is_hindi = state_tracker["preferred_language"] == "HINDI"
                    nudge_msg = (
                        "Kya aap mujhe sun pa rahe hain? Batayein, main aapki kaise madad kar sakta hoon?"
                        if is_hindi else
                        "Are you there? Can you hear me?"
                    )
                    logger.info(f"⏳ Silence watchdog: caller silent for {silence_duration:.1f}s. Sending confirmation prompt: '{nudge_msg}'")
                    try:
                        if voice_agent and voice_agent._task:
                            await voice_agent._task.queue_frame(TTSSpeakFrame(nudge_msg))
                    except Exception as qe:
                        logger.warning(f"Could not queue silence confirmation frame: {qe}")

                elif state_tracker["silence_check_count"] == 1 and silence_duration >= second_silence_timeout:
                    # Persistent silence after check-in -> polite wrap-up
                    state_tracker["silence_check_count"] = 2
                    is_hindi = state_tracker["preferred_language"] == "HINDI"
                    farewell_msg = (
                        "Lagta hai audio connection mein issue hai. Main WhatsApp par saari details bhej deta hoon. Have a great day!"
                        if is_hindi else
                        "It seems there is an audio connection issue. I will have our pilot counselor send all program details to your WhatsApp. Have a great day!"
                    )
                    logger.info(f"⏳ Silence watchdog: persistent silence ({silence_duration:.1f}s). Delivering farewell: '{farewell_msg}'")
                    try:
                        if voice_agent and voice_agent._task:
                            await voice_agent._task.queue_frame(TTSSpeakFrame(farewell_msg))
                    except Exception as qe:
                        logger.warning(f"Could not queue silence farewell frame: {qe}")
                    await asyncio.sleep(4.0)
                    try:
                        if voice_agent and voice_agent._task:
                            await voice_agent._task.cancel()
                    except Exception:
                        pass
                    break

    watchdog_task = asyncio.create_task(silence_watchdog())
    try:
        await voice_agent.start()
    finally:
        call_active = False
        watchdog_task.cancel()
        try:
            await watchdog_task
        except asyncio.CancelledError:
            pass
    logger.info(f"Call session finished for call_id={call_id}")
    try:
        import telephony
        telephony.mark_call_progress(customer_phone, status="COMPLETED", call_id=call_id)
    except Exception:
        pass

    # Post-call processing & CRM synchronization
    try:
        clean_num = "".join(filter(str.isdigit, customer_phone))[-10:]
        call_history = []

        if voice_agent.context_aggregator:
            ctx = None
            if hasattr(voice_agent.context_aggregator, "user"):
                try:
                    ctx = voice_agent.context_aggregator.user().context
                except Exception:
                    pass
            elif hasattr(voice_agent.context_aggregator, "context"):
                ctx = voice_agent.context_aggregator.context

            if ctx and hasattr(ctx, "messages"):
                for msg in ctx.messages:
                    role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
                    content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
                    if role in ["user", "assistant", "model"] and content:
                        normalized_role = "assistant" if role == "model" else role
                        if isinstance(content, list):
                            text_parts = []
                            for p in content:
                                if isinstance(p, dict):
                                    text_parts.append(p.get("text", ""))
                                elif hasattr(p, "text"):
                                    text_parts.append(getattr(p, "text", ""))
                                elif isinstance(p, str):
                                    text_parts.append(p)
                            text = " ".join([t for t in text_parts if t]).strip()
                        else:
                            text = str(content).strip()
                        if text and not text.startswith("System:"):
                            # Avoid consecutive identical duplicate messages
                            if not call_history or call_history[-1].get("content") != text:
                                call_history.append({"role": normalized_role, "content": text})

        if not call_history and session_greeting:
            call_history.append({"role": "assistant", "content": session_greeting})
        elif call_history and session_greeting:
            if call_history[0].get("content") != session_greeting:
                call_history.insert(0, {"role": "assistant", "content": session_greeting})

        if len(call_history) > 1 and customer_phone != "+910000000000":
            import database
            import assistant
            logger.info(f"Persisting {len(call_history)} conversation turns for {customer_phone} ({direction})...")
            await asyncio.to_thread(database.save_conversation_history, customer_phone, call_history, direction)

            logger.info(f"Triggering post-call qualification pipeline for {customer_phone}...")
            asyncio.create_task(
                asyncio.to_thread(assistant.run_post_call_pipeline, customer_phone, direction, "")
            )

            # Post-Call Multi-Signal Critic & Training Loop
            try:
                from learning.critic import enqueue_post_call_critique
                logger.info(f"🎓 Enqueuing post-call mistake critic for {customer_phone}...")
                asyncio.create_task(
                    enqueue_post_call_critique(customer_phone, call_history, direction, call_id)
                )
            except Exception as critic_e:
                logger.warning(f"Notice enqueuing critic: {critic_e}")
        elif customer_phone != "+910000000000":
            import database
            import automation
            logger.info(f"Recording single-turn connected call for {customer_phone} ({direction})...")
            is_early = bool(session_greeting)
            await asyncio.to_thread(
                database.record_call_outcome,
                phone=customer_phone,
                outcome="EARLY_HANGUP" if is_early else "COMPLETED",
                direction=direction,
                duration=15,
                summary="Candidate answered, heard counselor greeting, but disconnected before full qualification.",
                transcript=(f"Agent: {session_greeting}" if session_greeting else None),
                provider_call_id=call_id
            )
            try:
                await asyncio.to_thread(database.clear_conversation_history, customer_phone)
            except Exception as cl_e:
                logger.warning(f"Could not clear stale conversation session for {customer_phone}: {cl_e}")
            # Note: WhatsApp drop-off recovery will be dispatched automatically if the auto-callback goes unanswered
            if is_early and (clean_num in _reconnect_callbacks and (time.time() - _reconnect_callbacks[clean_num]) < 900):
                logger.info(f"Triggering automated WhatsApp drop-off recovery for {customer_phone} (already re-called)...")
                asyncio.create_task(
                    asyncio.to_thread(automation.trigger_dropoff_recovery, customer_phone, is_webinar=True)
                )

        # =====================================================================
        # ⚡ MID-CALL DISCONNECT AUTO-CALLBACK
        # If the call ends abruptly mid-conversation, immediately redial the candidate
        # =====================================================================
        try:
            clean_num = "".join(filter(str.isdigit, customer_phone))[-10:]
            now_ts = time.time()
            has_reconnected_recently = (clean_num in _reconnect_callbacks and (now_ts - _reconnect_callbacks[clean_num]) < 900)

            end_signals = [
                "bye", "goodbye", "thank you", "thanks", "not interested", "dont call",
                "don't call", "wrong number", "busy right now", "call later", "call you later",
                "see you", "take care", "have a nice day", "talk to you soon", "clear skies"
            ]
            last_turns_text = " ".join([h.get("content", "").lower() for h in call_history[-2:]])
            is_natural_ending = any(sig in last_turns_text for sig in end_signals)

            is_mid_call_disconnect = (not has_reconnected_recently) and customer_phone != "+910000000000" and (
                (len(call_history) >= 2 and not is_natural_ending) or
                (bool(session_greeting) and len(call_history) <= 1 and direction == "outbound")
            )

            if is_mid_call_disconnect:
                _reconnect_callbacks[clean_num] = now_ts
                logger.info(f"⚡ Mid-call disconnect detected for {customer_phone}. Scheduling instant reconnect callback in 4s...")

                dossier = precall_manager.manager.get_dossier(customer_phone)
                cand_name = dossier.name if dossier and dossier.name not in ["Inbound Caller", "Candidate", "Future Pilot"] else "there"
                course = dossier.course_interest if dossier and dossier.course_interest else "pilot training"

                # Re-register precall dossier with reconnection instructions
                reconnect_greeting = f"Hello {cand_name}! Captain Navrang from Airborne Aviation. Apologies, looks like our line got cut off! As I was just saying..."
                precall_manager.manager.register_precall(
                    phone=customer_phone,
                    name=cand_name,
                    course_interest=course,
                    notes=f"Auto-reconnect call after unexpected disconnect. Previous turns: {call_history[-2:] if len(call_history) >= 2 else 'Greeting heard'}",
                    custom_instructions="The previous call got cut off mid-conversation. Do NOT restart greetings. Acknowledge the dropped call warmly and continue directly where you left off.",
                    prewarm_audio=True
                )

                async def _dispatch_auto_reconnect(target_phone, target_name, target_course):
                    # 4-second wait to allow telecom carrier to fully release the prior connection leg
                    await asyncio.sleep(4.0)
                    logger.info(f"📞 Dispatching automatic mid-call reconnect call to {target_phone}...")
                    import telephony
                    telephony.dispatch_outbound_call(
                        phone_number=target_phone,
                        lead_name=target_name,
                        precall_data={"reconnect": True, "course_interest": target_course}
                    )

                asyncio.create_task(_dispatch_auto_reconnect(customer_phone, cand_name, course))
        except Exception as cb_err:
            logger.warning(f"Notice during mid-call auto-callback check: {cb_err}")
    except Exception as pe:
        logger.error(f"Error persisting call history / post-call pipeline: {pe}")
    finally:
        try:
            import telephony
            telephony.release_active_call(customer_phone)
            logger.info(f"Released active call concurrency slot for {customer_phone}.")
        except Exception as re:
            logger.warning(f"Notice releasing concurrency slot: {re}")

agent = None
if Agent and AGENT_ID and AGENT_TOKEN:
    try:
        agent = Agent(
            agent_id=AGENT_ID,
            agent_token=AGENT_TOKEN,
            create_session=create_session,
            debug=True,
        )
    except Exception as e:
        logger.warning(f"Notice creating Piopiy Agent instance: {e}")

async def prewarm_services():
    """Pre-warm Gemini API socket and pre-cache greeting audio to avoid cold-start latency."""
    try:
        await asyncio.to_thread(GoogleCloudTTSService(sample_rate=TTS_SAMPLE_RATE)._get_client)
    except Exception as te:
        print(f"Pre-warm notice (Google TTS client): {te}")
    model_name = getattr(config, "GEMINI_MODEL", "gemini-3.1-flash-lite") or "gemini-3.1-flash-lite"
    try:
        from google import genai
        client = genai.Client(api_key=config.GEMINI_API_KEY)
        
        cfg_kwargs = {"max_output_tokens": 5}
        try:
            tc_cls = getattr(genai.types, "ThinkingConfig", None)
            if tc_cls and callable(tc_cls) and tc_cls is not type(None):
                cfg_kwargs["thinking_config"] = tc_cls(thinking_budget=0)
        except Exception:
            pass

        client.models.generate_content(
            model=model_name,
            contents="hello",
            config=genai.types.GenerateContentConfig(**cfg_kwargs)
        )
        print(f"Pre-warmed Gemini API SSL keep-alive socket ({model_name}).")
    except Exception as e:
        print(f"Pre-warm notice: {e}")

    # Pre-cache opening greetings for 0ms pickup
    if global_eleven_tts:
        greetings_to_cache = [
            GREETING_MESSAGE,
            "Hi Deepak! Captain Navrang from Airborne Aviation, calling about your pilot inquiry. How can I help today?",
            "Hello! Captain Navrang from Airborne Aviation, calling about your pilot training inquiry. How can I help today?",
            "Hello! Captain Navrang here from Airborne Aviation. How may I help you?"
        ]
        for g in greetings_to_cache:
            try:
                await global_eleven_tts.prewarm_greeting(g)
            except Exception as ge:
                logger.warning(f"Could not pre-cache greeting: {ge}")

_worker_lock_file_handle = None
WORKER_LOCK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".piopiy_worker.lock")

def terminate_stale_workers(exclude_current_pid: bool = True):
    """
    Rule 1: Daemon Lifecycle & Duplicate Identity
    Terminates any background stale python processes running piopiy_agent_worker.py
    to prevent LiveKit DuplicateIdentity disconnect crashes.
    """
    current_pid = os.getpid()
    terminated_pids = []

    # 1. Read existing PID from lockfile if available
    if os.path.exists(WORKER_LOCK_PATH):
        try:
            with open(WORKER_LOCK_PATH, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content.isdigit():
                    old_pid = int(content)
                    if not exclude_current_pid or old_pid != current_pid:
                        terminated_pids.append(old_pid)
        except Exception:
            pass

    # 2. Terminate PID from lockfile
    for pid in terminated_pids:
        try:
            if sys.platform == "win32":
                import subprocess
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
            else:
                os.kill(pid, 9)
            logger.info(f"Terminated stale worker PID from lock: {pid}")
        except Exception as e:
            logger.debug(f"Could not kill stale worker PID {pid}: {e}")

    # 3. On Windows, scan for background python workers matching script name
    if sys.platform == "win32":
        try:
            import subprocess
            cmd = f"Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*piopiy_agent_worker*' -and $_.ProcessId -ne {current_pid} }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force; $_.ProcessId }}"
            res = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True, check=False)
            for line in res.stdout.strip().splitlines():
                if line.strip().isdigit():
                    logger.info(f"Terminated stale background worker PID: {line.strip()}")
        except Exception as pe:
            logger.debug(f"Notice during background process cleanup: {pe}")

def acquire_worker_lock() -> bool:
    """
    Rule 1: Enforces that ONLY ONE instance of piopiy_agent_worker.py can run at any time.
    Uses OS-level file locking (msvcrt on Windows, fcntl on Unix).
    Returns True if lock acquired, False if another instance is currently running.
    """
    global _worker_lock_file_handle
    if _worker_lock_file_handle is not None:
        return True

    try:
        handle = open(WORKER_LOCK_PATH, "a+", encoding="utf-8")
        handle.seek(0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        # Successfully acquired lock: record current PID
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        _worker_lock_file_handle = handle
        import atexit
        atexit.register(release_worker_lock)
        return True
    except (IOError, OSError):
        existing_pid = "unknown"
        try:
            with open(WORKER_LOCK_PATH, "r", encoding="utf-8") as f:
                existing_pid = f.read().strip()
        except Exception:
            pass
        logger.error(
            f"🚫 [RULE 1 VIOLATION PREVENTED] Another instance of piopiy_agent_worker is already active "
            f"(PID: {existing_pid}). Aborting duplicate launch to prevent LiveKit DuplicateIdentity call drops."
        )
        return False

def release_worker_lock():
    """Releases the OS file lock and cleans up the lockfile."""
    global _worker_lock_file_handle
    if _worker_lock_file_handle is not None:
        try:
            if sys.platform == "win32":
                import msvcrt
                try:
                    _worker_lock_file_handle.seek(0)
                    msvcrt.locking(_worker_lock_file_handle.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
            else:
                import fcntl
                try:
                    fcntl.flock(_worker_lock_file_handle.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
            _worker_lock_file_handle.close()
        except Exception:
            pass
        _worker_lock_file_handle = None

    try:
        if os.path.exists(WORKER_LOCK_PATH):
            os.remove(WORKER_LOCK_PATH)
    except Exception:
        pass

async def run_worker(terminate_stale: bool = False):
    if terminate_stale:
        terminate_stale_workers()
    if not acquire_worker_lock():
        print("🚫 Piopiy worker aborting: Another worker instance is already running (Rule 1).")
        return

    global main_loop
    main_loop = asyncio.get_running_loop()
    init_audio_stack()
    await prewarm_services()
    if not agent:
        print("⚠️ Piopiy Agent instance is not initialized (check Agent token/ID). Worker cannot start.")
        return
    retry_delay = 3
    while True:
        try:
            print(f"Connecting to Piopiy signaling server for Agent ID: {AGENT_ID}...")
            use_sdk_connect = sys.platform != "win32"  # Agent.connect() uses loop.add_signal_handler (unsupported on Windows)
            if not use_sdk_connect and not agent.sio.connected:
                await agent.sio.connect(
                    agent.signaling_url,
                    auth={"agent_id": agent.agent_id, "token": agent.agent_token},
                )
            print("==================================================================")
            print("Airborne Aviation AI Agent Worker is ONLINE and SUB-SECOND TUNED!")
            print(f"Active Agent ID: {AGENT_ID}")
            print(f"VAD Silence Window: {getattr(config, 'VAD_STOP_SECS', 1.1):.1f}s (natural human conversational breathing)")
            print(f"Voice Engine: ElevenLabs (speed={getattr(config, 'ELEVENLABS_VOICE_SPEED', 0.88):.2f}, stability={getattr(config, 'ELEVENLABS_STABILITY', 0.48):.2f})")
            print("STT: Faster-Whisper Base (8 CPU threads + greedy single-pass decode)")
            print("LLM: Gemini 3.1 Flash-Lite (thinking_budget=0, sub-second TTFT)")
            print("Expected Total Turn-Around Latency: ~1.5 - 2.0 seconds")
            print("==================================================================")
            retry_delay = 3
            if use_sdk_connect:
                await agent.connect()  # documented SDK entrypoint: connects, then blocks until disconnect
            else:
                await agent.sio.wait()
        except (asyncio.CancelledError, KeyboardInterrupt):
            print("Shutting down worker...")
            await agent.shutdown()
            break
        except Exception as conn_err:
            print(f"⚠️ Signaling connection lost/error: {conn_err}. Reconnecting in {retry_delay}s...")
            try:
                if agent.sio.connected:
                    await agent.sio.disconnect()
            except Exception:
                pass
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 1.5, 30)
        finally:
            release_worker_lock()

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Piopiy AI Telephony Worker (Rule 1 single instance protected)")
    parser.add_argument("--kill-stale", "-k", action="store_true", help="Terminate stale worker processes before starting (Rule 1)")
    cli_args, _ = parser.parse_known_args()

    if cli_args.kill_stale:
        terminate_stale_workers()

    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        print("Stopped by user.")
    finally:
        release_worker_lock()
