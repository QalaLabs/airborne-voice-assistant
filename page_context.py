"""Fetch the Airborne web page a lead came from, so the agent knows what they have already seen.

Safety: only https pages on allow-listed hosts are fetched (no SSRF), with a short timeout,
a response-size cap and an in-memory TTL cache. Any failure returns "" so a call is never blocked.
"""
import json
import os
import re
import threading
import time
from html.parser import HTMLParser
from typing import Any, Mapping, Optional
from urllib.parse import urljoin, urlparse

import requests

ALLOWED_HOSTS = {"airborneaviation.in", "www.airborneaviation.in"}
FETCH_TIMEOUT_SECS = float(os.environ.get("PAGE_CONTEXT_TIMEOUT_SECS", "3.0"))
CACHE_TTL_SECS = int(os.environ.get("PAGE_CONTEXT_TTL_SECS", str(6 * 3600)))
MAX_BYTES = 400_000
MAX_CHARS = int(os.environ.get("PAGE_CONTEXT_MAX_CHARS", "2500"))

# Keys in a lead payload that may carry the page the lead came from.
URL_KEYS = ("page_url", "landing_page", "landing_page_url", "source_url", "page", "url", "referrer")

# keyword (found in course / form / campaign) -> page. Override with PAGE_CONTEXT_COURSE_URLS (JSON).
_DEFAULT_COURSE_URLS = {"webinar": "https://www.airborneaviation.in/webinar"}

_cache: dict = {}
_lock = threading.Lock()


def _course_urls() -> dict:
    raw = os.environ.get("PAGE_CONTEXT_COURSE_URLS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {str(k).lower(): str(v) for k, v in parsed.items()}
        except ValueError:
            pass
    return dict(_DEFAULT_COURSE_URLS)


def is_allowed_url(url: Optional[str]) -> bool:
    try:
        p = urlparse(str(url or "").strip())
    except ValueError:
        return False
    return p.scheme == "https" and (p.hostname or "").lower() in ALLOWED_HOSTS


def resolve_page_url(payload: Mapping[str, Any]) -> Optional[str]:
    """Explicit URL in the payload wins; otherwise map course/form/campaign keywords to a page."""
    lowered = {str(k).strip().lower(): v for k, v in (payload or {}).items()}
    for key in URL_KEYS:
        val = lowered.get(key)
        if val and is_allowed_url(val):
            return str(val).strip()
    haystack = " ".join(
        str(lowered.get(k) or "")
        for k in ("form_name", "form name", "form", "campaign", "campaign_name", "source", "course", "course_interest")
    ).lower()
    for keyword, url in _course_urls().items():
        if keyword in haystack and is_allowed_url(url):
            return url
    return None


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "iframe"}

    def __init__(self):
        super().__init__()
        self._skip_depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if not self._skip_depth:
            text = data.strip()
            if text:
                self.parts.append(text)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(html)
    except Exception:
        pass
    text = re.sub(r"\s+", " ", " ".join(parser.parts)).strip()
    return text[:MAX_CHARS]


def fetch_page_text(url: str) -> str:
    """Return cleaned visible text of an allow-listed page, or "" on any failure."""
    if not is_allowed_url(url):
        return ""
    now = time.time()
    with _lock:
        hit = _cache.get(url)
        if hit and now - hit[0] < CACHE_TTL_SECS:
            return hit[1]
    try:
        target = url
        for _ in range(4):  # follow a few redirects, but only to allow-listed https pages
            resp = requests.get(
                target, timeout=FETCH_TIMEOUT_SECS, allow_redirects=False,
                headers={"User-Agent": "AirborneVoiceAgent/1.0"}, stream=True,
            )
            if resp.status_code in (301, 302, 307, 308):
                target = urljoin(target, resp.headers.get("Location", ""))
                if not is_allowed_url(target):
                    return ""
                continue
            break
        if resp.status_code != 200:
            return ""
        body = resp.raw.read(MAX_BYTES, decode_content=True)
        text = html_to_text(body.decode(resp.encoding or "utf-8", errors="ignore"))
    except Exception as exc:
        print(f"[page_context] fetch failed for {url}: {exc}")
        return ""
    with _lock:
        _cache[url] = (now, text)
    return text


def build_page_context(payload: Mapping[str, Any]) -> dict:
    """Blocking helper: returns {"page_url": ..., "page_context": ...} (empty strings if none)."""
    url = resolve_page_url(payload)
    if not url:
        return {"page_url": "", "page_context": ""}
    return {"page_url": url, "page_context": fetch_page_text(url)}
