"""Speech synthesis for saved notes.

Reads a note's takeaways and summary aloud so a new note can be listened to on
the phone. Fish Audio S3 Pro serves the audio through OpenRouter, on the free
tier while that lasts and then at about $0.09 a note in the same voice. Kokoro
82M in bm_george, at under a cent a note, is the last resort.

Every response is checked with ffprobe before it is used: these endpoints answer
HTTP 200 with an error body or raw PCM often enough that trusting the status
code produces silent files.
"""

import logging
import re
import subprocess
import tempfile
import textwrap
from pathlib import Path

import httpx

from config import settings

logger = logging.getLogger(__name__)

SPEECH_URL = "https://openrouter.ai/api/v1/audio/speech"

# "Briony" in Fish Audio's own voice library: lively British female, for science communication.
# Any voice ID from https://fish.audio works here.
FISH_VOICE = "10b2254869cf4340bdb801928e2fc88e"

# Tried in order; the first that returns real audio wins.
VOICES = [
    ("fish-audio/s3-pro:free", FISH_VOICE),
    ("fish-audio/s3-pro", FISH_VOICE),
    ("hexgrad/kokoro-82m", "bm_george"),
]

MAX_CHUNK_CHARACTERS = 2000  # the smallest per-request limit seen across providers
MIN_SECONDS_PER_CHUNK = 1.0

_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def spoken_text(note_markdown: str) -> str:
    """The part of a note worth reading aloud: its title, takeaways and summary.

    Everything up to the related notes counts, in case the summary runs on under a
    heading of its own. Headings and bullets stay, so that the rewrite can tell the
    sections apart.
    """
    body = note_markdown
    if body.startswith("---"):
        end = body.find("---", 3)
        if end != -1:
            body = body[end + 3:]

    title, wanted, keeping = "", [], False
    for line in body.split("\n"):
        heading = line.strip().lower()
        if heading.startswith("## "):
            keeping = heading in ("## key takeaways", "## summary") or (
                keeping and heading != "## related notes")
            if keeping:
                wanted.append(f"\n{line.strip()}\n")
            continue
        if heading.startswith("# ") and not title:
            title = line.strip()
        if keeping and not heading.startswith(">"):
            wanted.append(line)

    if not any(line.strip() and not line.strip().startswith("#") for line in wanted):
        return ""

    text = "\n".join([title, *wanted])
    text = _WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text)
    text = _MARKDOWN_LINK_RE.sub(r"\1", text)
    text = re.sub(r"^\s*\*\s+", "- ", text, flags=re.MULTILINE)
    text = re.sub(r"[*_`]", "", text)
    return re.sub(r"\n{2,}", "\n\n", text).strip()


def spoken_script(note_markdown: str, invoke_claude_fn, vault_path: str) -> str:
    """Rewrite a note as something worth hearing, not the page read out.

    A note is written for the eye: bullet lists, headings, links. Read verbatim
    those become a run-on list, so the rewrite is the feature rather than a
    nicety. When it fails — a Claude session limit is the usual reason — this
    returns nothing and the note is left without audio. A later backfill run
    fills the gap, which is better than a permanent recording of the bullets.
    """
    extracted = spoken_text(note_markdown)
    if not extracted:
        return ""

    prompt_path = Path(__file__).parent.parent / "prompts" / "spoken_script_prompt.md"
    try:
        prompt = prompt_path.read_text().replace("{note}", extracted)
        script = invoke_claude_fn(
            prompt, abs(hash(extracted)) & 0xFFFFFFFF, vault_path, tools=""
        ).strip()
    except Exception as exc:
        logger.warning("Spoken-script rewrite failed, leaving the note silent: %s", exc)
        return ""

    if len(script) < 200:
        logger.warning("Rewrite returned only %d characters — leaving the note silent",
                       len(script))
        return ""
    return script


def _chunks(text: str) -> list[str]:
    """Split so that no request exceeds the smallest provider limit.

    Each request is spoken on its own, so a cut in mid-paragraph is audible. Cuts
    therefore fall between paragraphs, and the blank lines that the voice reads as
    pauses are kept. Only a paragraph over the limit is split at sentence ends, and
    only a sentence over the limit between words.
    """
    pieces: list[tuple[str, str]] = []  # (text, what joins it to the piece before)
    for paragraph in re.split(r"\n\s*\n", text.strip()):
        if len(paragraph) <= MAX_CHUNK_CHARACTERS:
            pieces.append((paragraph, "\n\n"))
        else:
            sentences = re.split(r"(?<=[.!?])\s+|(?<=[.!?][\"'”’)])\s+", paragraph)
            parts = [p for s in sentences for p in textwrap.wrap(s, MAX_CHUNK_CHARACTERS)]
            pieces += [(p, " " if i else "\n\n") for i, p in enumerate(parts)]

    chunks: list[str] = []
    for piece, joiner in pieces:
        if chunks and len(chunks[-1]) + len(joiner) + len(piece) <= MAX_CHUNK_CHARACTERS:
            chunks[-1] += joiner + piece
        else:
            chunks.append(piece)
    return chunks


def audio_duration(path: Path) -> float | None:
    """Seconds of audio in a file, or None if it does not decode."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    try:
        return float(result.stdout.strip())
    except ValueError:
        return None


def _speak_chunk(client: httpx.Client, model: str, voice: str, text: str, destination: Path) -> bool:
    try:
        response = client.post(
            SPEECH_URL,
            headers={"Authorization": f"Bearer {settings.openrouter_api_key}"},
            json={"model": model, "input": text, "voice": voice, "response_format": "mp3"},
        )
    except httpx.HTTPError as exc:
        logger.warning("%s could not be reached: %r", model, exc)
        return False
    if response.status_code != 200:
        logger.warning("%s returned HTTP %s: %s", model, response.status_code, response.text[:200])
        return False
    destination.write_bytes(response.content)
    seconds = audio_duration(destination)
    # A closing paragraph of a few words is a chunk of its own and can be this short.
    if seconds is None or seconds < min(MIN_SECONDS_PER_CHUNK, len(text) / 60):
        logger.warning("%s returned %s that is not usable audio", model, seconds)
        return False
    return True


def _concatenate(parts: list[Path], destination: Path) -> bool:
    """Join the chunks and re-encode to mono 32 kbps.

    Providers return whatever bitrate they like — 128 kbps stereo from Fish
    Audio makes an 8 MB file out of one note, and the vault is synced to two
    machines. Re-encoding also normalises the chunks, which a stream copy of
    mixed formats does not.
    """
    listing = destination.with_suffix(".ffconcat")
    listing.write_text("".join(f"file '{part}'\n" for part in parts))
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0",
         "-i", str(listing), "-ac", "1", "-ar", "24000", "-b:a", "32k", str(destination)],
        capture_output=True, text=True,
    )
    listing.unlink(missing_ok=True)
    if result.returncode != 0:
        logger.warning("Could not join speech chunks: %s", result.stderr.strip()[:200])
        return False
    return True


def synthesize(text: str, destination: Path) -> str | None:
    """Write spoken audio for `text` to `destination`; return the model used."""
    if not settings.openrouter_api_key:
        logger.info("OPENROUTER_API_KEY is not set — skipping speech synthesis")
        return None
    text = text.strip()
    if not text:
        return None

    pieces = _chunks(text)
    with httpx.Client(timeout=300) as client:
        for model, voice in VOICES:
            with tempfile.TemporaryDirectory() as tmp:
                parts = []
                for index, piece in enumerate(pieces):
                    part = Path(tmp) / f"{index:03d}.mp3"
                    if not _speak_chunk(client, model, voice, piece, part):
                        break
                    parts.append(part)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    if _concatenate(parts, destination):
                        logger.info("Spoke %d characters with %s (%s)", len(text), model, voice)
                        return model
            logger.info("Falling back from %s", model)
    logger.warning("No speech provider produced audio for %d characters", len(text))
    return None


def to_telegram_voice(mp3_path: Path) -> Path | None:
    """Convert to the OGG/Opus that Telegram plays as a voice message."""
    ogg_path = mp3_path.with_suffix(".ogg")
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(mp3_path),
         "-c:a", "libopus", "-b:a", "32k", "-ac", "1", str(ogg_path)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        logger.warning("Opus conversion failed: %s", result.stderr.strip()[:200])
        return None
    return ogg_path
