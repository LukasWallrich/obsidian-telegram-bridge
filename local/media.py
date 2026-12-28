"""
media.py — Download and process Telegram media attachments.

Handlers:
  - Voice (.ogg): download → Cohere Transcribe 2 via OpenRouter → transcribed text
  - URL: Jina Reader fetch → Markdown text (or fetch_failed flag)
  - PDF: download → pdfplumber text extraction
  - Image: download → save to /tmp/bridge_img_{update_id}.jpg → local path
  - Text documents (.md, .txt, etc.): download → validate text → content string
  - Plain text: pass through
"""

import hashlib
import email
import email.policy
import json
import logging
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pdfplumber
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api.formatters import TextFormatter

from config import settings

logger = logging.getLogger(__name__)

JINA_BASE = "https://r.jina.ai/"
JINA_MIN_LENGTH = 200  # chars below this = treat as failed


_TRANSIENT_HINTS = ("connection reset", "econnreset", "errno 54", "timed out", "timeout")


def _is_transient(exc: Exception) -> bool:
    lower = str(exc).lower()
    return any(h in lower for h in _TRANSIENT_HINTS)


def _telegram_file_url(file_path: str) -> str:
    return f"https://api.telegram.org/file/bot{settings.telegram_bot_token}/{file_path}"


def _get_telegram_file_path(file_id: str) -> str:
    """Resolve a Telegram file_id to a downloadable path."""
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/getFile"
    r = httpx.get(url, params={"file_id": file_id}, timeout=30)
    r.raise_for_status()
    return r.json()["result"]["file_path"]


def _download_bytes(file_id: str, *, attempts: int = 3) -> bytes:
    file_path = _get_telegram_file_path(file_id)
    url = _telegram_file_url(file_path)
    delay = 2.0
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            r = httpx.get(url, timeout=60, follow_redirects=True)
            r.raise_for_status()
            return r.content
        except Exception as exc:
            if _is_transient(exc) and attempt < attempts - 1:
                logger.warning("Download attempt %d/%d failed (%s) — retrying in %.0fs", attempt + 1, attempts, exc, delay)
                time.sleep(delay)
                delay *= 2
                last_exc = exc
                continue
            raise
    raise last_exc  # type: ignore[misc]


def _describe_network_error(exc: Exception) -> str:
    """Translate a low-level network exception into a readable description."""
    msg = str(exc)
    lower = msg.lower()
    if "54" in msg or "connection reset" in lower or "econnreset" in lower:
        return "connection was reset by the remote server — this is usually temporary, please try again"
    if "timeout" in lower or "timed out" in lower:
        return "request timed out — please try again"
    if "refused" in lower or "[errno 111]" in lower:
        return "connection refused by the server"
    if "getaddrinfo" in lower or "name or service not known" in lower:
        return "DNS resolution failed — check your network connection"
    return msg


TRANSCRIBE_URL = "https://openrouter.ai/api/v1/audio/transcriptions"
# The 2B model: about half the Nano model's errors when English and German mix.
TRANSCRIBE_MODEL = "cohere/transcribe-2"


def transcribe_voice(file_id: str) -> str:
    """Download a Telegram voice note and transcribe it (language auto-detected)."""
    try:
        audio_bytes = _download_bytes(file_id)
    except Exception as exc:
        raise RuntimeError(
            f"Could not download voice note from Telegram: {_describe_network_error(exc)}"
        ) from exc
    return transcribe_audio(audio_bytes)


def transcribe_audio(audio_bytes: bytes, filename: str = "voice.ogg") -> str:
    if not settings.openrouter_api_key:
        raise RuntimeError("Transcription failed: OPENROUTER_API_KEY is not set")

    delay = 2.0
    for attempt in range(3):
        try:
            r = httpx.post(
                TRANSCRIBE_URL,
                headers={"Authorization": f"Bearer {settings.openrouter_api_key}"},
                data={"model": TRANSCRIBE_MODEL},
                files={"file": (filename, audio_bytes, "audio/ogg")},
                timeout=120,
            )
        except httpx.TransportError as exc:
            error, retryable = _describe_network_error(exc), True
        else:
            if r.status_code == 200:
                text = (r.json().get("text") or "").strip()
                if not text:
                    raise RuntimeError("Transcription failed: no speech recognised")
                return text
            error = f"HTTP {r.status_code}: {r.text[:300]}"
            retryable = r.status_code == 429 or r.status_code >= 500
        if retryable and attempt < 2:
            logger.warning("Transcription attempt %d/3 failed (%s) — retrying in %.0fs", attempt + 1, error, delay)
            time.sleep(delay)
            delay *= 2
            continue
        raise RuntimeError(f"Transcription failed ({TRANSCRIBE_MODEL}): {error}")
    raise AssertionError("unreachable")


def _looks_like_blocked_content(text: str) -> bool:
    """Detect common signs that a page blocked scraping / returned no real content."""
    lower = text.lower()
    # Common anti-scraping / paywall / cookie-wall indicators
    blocked_phrases = [
        "enable javascript",
        "javascript is required",
        "access denied",
        "403 forbidden",
        "just a moment",  # Cloudflare
        "checking your browser",
        "please verify you are a human",
        "making sure you're not a bot",
        "making sure you&#39;re not a bot",
        "protected by anubis",
        "captcha",
        "we use cookies",  # cookie-only pages
        "subscribe to continue reading",
        "this content is available to subscribers",
        "sign in to view",
        "log in to continue",
    ]
    for phrase in blocked_phrases:
        if phrase in lower:
            return True
    # Very short content relative to boilerplate (title + nav but no body)
    # If there's very little actual paragraph text, it's likely blocked
    lines = [l.strip() for l in text.splitlines() if len(l.strip()) > 40]
    if len(lines) < 3:
        return True
    return False


def _fetch_anubis_raw(url: str) -> str | None:
    """Fetch a public-inbox message behind an Anubis proof-of-work gate.

    lore.kernel.org exposes the original message at ``/<message-id>/raw``.
    The normal HTML and Jina Reader routes are protected by Anubis, but its
    challenge is deliberately a small SHA-256 Hashcash-style computation.
    Keep this fallback narrowly scoped to lore.kernel.org rather than trying
    to bypass arbitrary anti-bot systems.
    """
    parsed = urlsplit(url)
    if parsed.hostname != "lore.kernel.org":
        return None

    origin = f"{parsed.scheme}://{parsed.netloc}"
    with httpx.Client(
        headers={"User-Agent": "Mozilla/5.0 (compatible; ObsidianBridge/1.0)"},
        follow_redirects=True,
        timeout=30,
    ) as client:
        challenge_page = client.get(url)
        match = re.search(
            r'<script id="anubis_challenge" type="application/json">(.*?)</script>',
            challenge_page.text,
            re.DOTALL,
        )
        if not match:
            return None

        try:
            challenge = json.loads(match.group(1))["challenge"]
            difficulty = int(challenge["difficulty"])
            random_data = challenge["randomData"]
            challenge_id = challenge["id"]
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("Could not parse Anubis challenge for %s: %s", url, exc)
            return None

        started = time.monotonic()
        nonce = 0
        prefix = "0" * difficulty
        while True:
            response = hashlib.sha256(f"{random_data}{nonce}".encode()).hexdigest()
            if response.startswith(prefix):
                break
            nonce += 1

        client.get(
            f"{origin}/.within.website/x/cmd/anubis/api/pass-challenge",
            params={
                "id": challenge_id,
                "response": response,
                "nonce": nonce,
                "redir": url,
                "elapsedTime": int((time.monotonic() - started) * 1000),
            },
        )
        raw = client.get(url.rstrip("/") + "/raw")
        raw.raise_for_status()
        if not raw.text.startswith("From ") and "Message-ID:" not in raw.text:
            return None

        message = email.message_from_bytes(raw.content, policy=email.policy.default)
        body = message.get_body(preferencelist=("plain", "html"))
        if body is None:
            return None
        content = body.get_content().strip()
        headers = [
            f"Subject: {message.get('Subject', '').strip()}",
            f"From: {message.get('From', '').strip()}",
            f"Date: {message.get('Date', '').strip()}",
        ]
        return "[Linux kernel mailing-list message]\n" + "\n".join(headers) + "\n\n" + content


def fetch_url(url: str) -> tuple[str | None, bool]:
    """
    Fetch URL content via Jina Reader.

    Returns:
        (content, fetch_failed)
        content is None when fetch_failed is True.
    """
    jina_url = f"{JINA_BASE}{url}"
    headers = {}
    if settings.jina_api_key:
        headers["Authorization"] = f"Bearer {settings.jina_api_key}"

    try:
        r = httpx.get(jina_url, headers=headers, timeout=30, follow_redirects=True)
        r.raise_for_status()
        text = r.text.strip()
        if len(text) < JINA_MIN_LENGTH:
            logger.warning("Jina returned <200 chars for %s — marking fetch_failed", url)
            return None, True
        if _looks_like_blocked_content(text):
            logger.warning("Jina returned blocked/paywall content for %s", url)
            fallback = _fetch_anubis_raw(url)
            if fallback and len(fallback) >= JINA_MIN_LENGTH:
                logger.info("Fetched %s through its lore.kernel.org raw message endpoint", url)
                return fallback, False
            logger.warning("No unblocked fallback available for %s — marking fetch_failed", url)
            return None, True
        return text, False
    except Exception as exc:
        logger.warning("Jina fetch failed for %s: %s", url, exc)
        try:
            fallback = _fetch_anubis_raw(url)
        except Exception as fallback_exc:
            logger.warning("Direct fallback failed for %s: %s", url, fallback_exc)
            fallback = None
        if fallback and len(fallback) >= JINA_MIN_LENGTH:
            return fallback, False
        return None, True


_YOUTUBE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?(?:youtube\.com/(?:watch|shorts|live|embed)|youtu\.be/)",
)

_VIDEO_ID_RE = re.compile(
    r"(?:v=|youtu\.be/|shorts/|live/|embed/)([A-Za-z0-9_-]{11})",
)

YOUTUBE_MIN_LENGTH = 50  # shorter than Jina; short videos can have brief valid transcripts


def is_youtube_url(url: str) -> bool:
    """Return True if *url* points to a YouTube video page."""
    return bool(_YOUTUBE_URL_RE.search(url))


def extract_video_id(url: str) -> str | None:
    """Extract the 11-char video ID from any YouTube URL format."""
    m = _VIDEO_ID_RE.search(url)
    return m.group(1) if m else None


def _video_title(video_id: str) -> str:
    """Title and channel lines: automatic captions garble names that the title usually spells out."""
    try:
        r = httpx.get("https://www.youtube.com/oembed", timeout=15,
                      params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"})
        r.raise_for_status()
        return f"Title: {r.json()['title']}\nChannel: {r.json()['author_name']}\n"
    except Exception as exc:
        logger.warning("No YouTube title for %s: %s", video_id, exc)
        return ""


def fetch_youtube_transcript(url: str) -> tuple[str | None, bool]:
    """
    Fetch the transcript for a YouTube video.

    Returns the same (content, fetch_failed) signature as fetch_url().
    """
    video_id = extract_video_id(url)
    if not video_id:
        logger.warning("Could not extract video ID from %s", url)
        return None, True

    try:
        ytt = YouTubeTranscriptApi()
        transcript = ytt.fetch(video_id)
        text = TextFormatter().format_transcript(transcript)
        if len(text) < YOUTUBE_MIN_LENGTH:
            logger.warning("YouTube transcript too short (%d chars) for %s", len(text), url)
            return None, True

        language = transcript.language
        header = (
            f"[YouTube Video Transcript]\n"
            f"{_video_title(video_id)}"
            f"URL: {url}\n"
            f"Language: {language}\n\n"
        )
        return header + text, False
    except Exception as exc:
        logger.warning("YouTube transcript fetch failed for %s: %s", url, exc)
        return None, True


MAX_PDF_PAGES = 35  # hard limit to avoid oversized prompts


def extract_pdf(file_id: str) -> tuple[str, bytes]:
    """
    Download a Telegram PDF and extract its text with pdfplumber.
    Returns (extracted_text, raw_pdf_bytes).
    Text extraction is limited to the first MAX_PDF_PAGES pages.
    """
    pdf_bytes = _download_bytes(file_id)

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(pdf_bytes)
        tmp_path = Path(tmp.name)

    try:
        pages = []
        with pdfplumber.open(tmp_path) as pdf:
            total_pages = len(pdf.pages)
            pages_to_read = pdf.pages[:MAX_PDF_PAGES]
            if total_pages > MAX_PDF_PAGES:
                logger.warning(
                    "PDF has %d pages — extracting only first %d",
                    total_pages,
                    MAX_PDF_PAGES,
                )
            for page in pages_to_read:
                text = page.extract_text()
                if text:
                    pages.append(text)
        text = "\n\n".join(pages)
        if total_pages > MAX_PDF_PAGES:
            text += f"\n\n[Note: PDF has {total_pages} pages; only the first {MAX_PDF_PAGES} were extracted.]"
        return text, pdf_bytes
    finally:
        tmp_path.unlink(missing_ok=True)


def extract_text_document(file_id: str, filename: str) -> str | None:
    """
    Download a Telegram document and try to read it as text.
    Returns the text content, or None if the file doesn't appear to be text.
    """
    raw = _download_bytes(file_id)

    # Quick binary check: if >10% of the first 1024 bytes are non-text
    # control characters, it's probably not a text file.
    sample = raw[:1024]
    if not sample:
        return None
    non_text = sum(
        1 for b in sample
        if b < 0x09 or (0x0E <= b < 0x20 and b != 0x1B)
    )
    if non_text / len(sample) > 0.10:
        logger.info("File %s looks binary (%d%% control chars), skipping", filename, int(non_text / len(sample) * 100))
        return None

    # Try to decode as UTF-8, fall back to latin-1
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = raw.decode("latin-1")
        except UnicodeDecodeError:
            logger.info("File %s could not be decoded as text", filename)
            return None

    return text


def save_image(file_id: str, update_id: int) -> tuple[str, bytes]:
    """Download a Telegram image and save it to /tmp. Returns (local_path, image_bytes)."""
    img_bytes = _download_bytes(file_id)
    dest = Path(f"/tmp/bridge_img_{update_id}.jpg")
    dest.write_bytes(img_bytes)
    logger.info("Image saved to %s", dest)
    return str(dest), img_bytes


def sha256_of(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()
