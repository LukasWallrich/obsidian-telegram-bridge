"""
poller.py — Main polling loop for the Obsidian Telegram Resource Bridge.

Flow:
  1. Acquire lock (exit immediately if another instance is running)
  2. getUpdates from Telegram (offset = last_offset + 1), write each update to
     local/inbox/pending/, then acknowledge it by advancing last_offset
  3. Handle bot commands (/save, /clear, /help) and reflection replies
  4. Group remaining messages into per-sender sessions (5-min gap threshold)
  5. Skip sessions whose last message is <SESSION_TIMEOUT_SECONDS old
  6. For ready sessions: process → invoke Claude CLI → send Telegram reply
  7. Move handled updates to inbox/done/; failed ones stay pending and are retried
     (see the Inbox section)
  8. Release lock
"""

import fcntl
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

# Allow running directly from local/ or from project root
sys.path.insert(0, str(Path(__file__).parent))
from config import settings
from media import extract_pdf, extract_text_document, fetch_url, fetch_youtube_transcript, is_youtube_url, save_image, sha256_of, transcribe_voice
from pages import git_commit_and_push, publish_note
from reflections import (
    check_and_send_reflections,
    drain_parked_reflections,
    handle_reflect_command,
    match_pending_reflection,
    process_reflection_response,
)
from revisit import handle_revisit_command, record_revisit
from search import collect_vault_tags, search_vault
from tts import audio_duration, spoken_script, synthesize, to_telegram_voice

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)
# Telegram requests carry the bot token in the URL.
logging.getLogger("httpx").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent.parent
STATE_FILE = BASE_DIR / "local" / "state.json"
LOCK_FILE = BASE_DIR / "local" / "poller.lock"
PROMPT_TEMPLATE = BASE_DIR / "prompts" / "note_prompt.md"
ASK_PROMPT_TEMPLATE = BASE_DIR / "prompts" / "ask_prompt.md"

TELEGRAM_API = f"https://api.telegram.org/bot{settings.telegram_bot_token}"
SESSION_GAP = 300  # seconds — gap between messages that starts a new session

# Matches voice-todo openers: "todo: …", "to do: …", "to-do: …",
# "add (a) todo: …", "task: …", "reminder: …"
_TODO_RE = re.compile(
    r"^(todo|to[\s\-]do|add (a )?to[\s\-]?do|task|reminder)[:\s]+",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"last_offset": 0}


def save_state(state: dict) -> None:
    # Write then rename, so a full disk cannot leave an empty state file.
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


# ---------------------------------------------------------------------------
# Telegram helpers
# ---------------------------------------------------------------------------


def tg_get(method: str, **params) -> dict:
    r = httpx.get(f"{TELEGRAM_API}/{method}", params=params, timeout=30)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram error: {data}")
    return data["result"]


def tg_post(method: str, **params) -> dict:
    r = httpx.post(f"{TELEGRAM_API}/{method}", json=params, timeout=30)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram error: {data}")
    return data["result"]


def send_voice(chat_id: int, ogg_path: Path, reply_to_message_id: int | None = None) -> dict:
    """Send an OGG/Opus file as a Telegram voice message."""
    seconds = audio_duration(ogg_path)
    with ogg_path.open("rb") as handle:
        data = {"chat_id": str(chat_id)}
        if seconds:
            # Without this Telegram shows the player as 0:00 until it is played.
            data["duration"] = str(int(seconds))
        if reply_to_message_id:
            data["reply_to_message_id"] = str(reply_to_message_id)
        r = httpx.post(
            f"{TELEGRAM_API}/sendVoice",
            data=data,
            files={"voice": (ogg_path.name, handle, "audio/ogg")},
            timeout=120,
        )
    r.raise_for_status()
    payload = r.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram error: {payload}")
    return payload["result"]


def narrate_note(note_path: Path, vault_path: Path, note_title: str) -> Path | None:
    """Speak a saved note, embed the audio under its title, return the MP3 path."""
    text = spoken_script(note_path.read_text(), invoke_claude, str(vault_path))
    if not text:
        return None

    audio_path = vault_path / "Attachments" / f"{note_title}.mp3"
    if synthesize(text, audio_path) is None:
        return None

    content = note_path.read_text()
    embed = f"![[Attachments/{audio_path.name}]]"
    lines = content.split("\n")
    for index, line in enumerate(lines):
        if line.startswith("# "):
            lines.insert(index + 1, f"\n{embed}")
            note_path.write_text("\n".join(lines))
            break
    else:
        note_path.write_text(f"{content.rstrip()}\n\n{embed}\n")
    return audio_path


def send_message(chat_id: int, text: str, reply_to_message_id: int | None = None) -> dict:
    params = {"chat_id": chat_id, "text": text}
    if reply_to_message_id:
        params["reply_to_message_id"] = reply_to_message_id
    return tg_post("sendMessage", **params)


def get_updates(offset: int) -> list[dict]:
    params: dict = {"timeout": 0}
    if offset > 0:
        params["offset"] = offset
    return tg_get("getUpdates", **params)


# ---------------------------------------------------------------------------
# Inbox: every received update is written to disk before Telegram is
# acknowledged, so nothing is lost when processing fails.
#   pending/ — not yet handled (new, waiting for the session timeout, or failed)
#   done/    — handled; kept DONE_RETENTION_SECONDS for manual recovery
#   failed/  — still failing after GIVE_UP_SECONDS; sent back to the user
# ---------------------------------------------------------------------------
INBOX_DIR = BASE_DIR / "local" / "inbox"
PENDING_DIR = INBOX_DIR / "pending"
DONE_DIR = INBOX_DIR / "done"
FAILED_DIR = INBOX_DIR / "failed"
RETRY_SECONDS = 900
GIVE_UP_SECONDS = 48 * 3600
DONE_RETENTION_SECONDS = 7 * 86400
FAILED_RETENTION_SECONDS = 30 * 86400


def _inbox_file(directory: Path, update_id: int) -> Path:
    return directory / f"{update_id}.json"


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def spool_updates(updates: list[dict]) -> None:
    """Write each received update to the inbox (idempotent)."""
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    for upd in updates:
        uid = upd["update_id"]
        if any(_inbox_file(d, uid).exists() for d in (PENDING_DIR, DONE_DIR, FAILED_DIR)):
            continue
        _write_json(_inbox_file(PENDING_DIR, uid), {"update": upd, "received_at": time.time(), "attempts": 0})


def load_pending() -> list[dict]:
    """Inbox records still to be handled, oldest first."""
    records = []
    for path in PENDING_DIR.glob("*.json"):
        try:
            records.append(json.loads(path.read_text()))
        except (OSError, ValueError):
            logger.exception("Unreadable inbox file %s — left in place", path)
    return sorted(records, key=lambda r: r["update"]["update_id"])


def _move(update_ids, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for uid in update_ids:
        src = _inbox_file(PENDING_DIR, uid)
        if src.exists():
            dst = _inbox_file(directory, uid)
            src.replace(dst)
            os.utime(dst)  # retention counts from when it was settled


def mark_done(update_ids) -> None:
    _move(update_ids, DONE_DIR)


def report_failure(updates: list[dict], exc: Exception) -> None:
    """Count a failed attempt; tell the user the first time only."""
    first = False
    for upd in updates:
        path = _inbox_file(PENDING_DIR, upd["update_id"])
        if not path.exists():
            continue
        record = json.loads(path.read_text())
        record["attempts"] = record.get("attempts", 0) + 1
        record.setdefault("first_failed_at", time.time())
        record["last_failed_at"] = time.time()
        record["last_error"] = str(exc)[:500]
        first = first or record["attempts"] == 1
        _write_json(path, record)
    if not first:
        return
    msg = updates[0].get("message") or updates[0].get("edited_message") or {}
    chat_id = msg.get("chat", {}).get("id")
    if chat_id:
        try:
            send_message(
                chat_id,
                f"Could not process this yet: {exc}\n\nIt is saved and will be retried "
                f"automatically every {RETRY_SECONDS // 60} min for up to {GIVE_UP_SECONDS // 3600}h.",
                reply_to_message_id=msg.get("message_id"),
            )
        except Exception:
            logger.exception("Could not send the failure notice")


def _retry_due(record: dict, now: float) -> bool:
    return now - record.get("last_failed_at", 0) >= RETRY_SECONDS


def give_up_stale(records: list[dict], now: float) -> list[dict]:
    """Return records still worth trying; send long-failing ones back to the user."""
    keep = []
    for record in records:
        if now - record.get("first_failed_at", now) < GIVE_UP_SECONDS:
            keep.append(record)
            continue
        upd = record["update"]
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat_id = msg.get("chat", {}).get("id")
        logger.warning("Giving up on update %s after %d attempts", upd["update_id"], record.get("attempts", 0))
        try:
            if chat_id and msg.get("message_id"):
                tg_post("copyMessage", chat_id=chat_id, from_chat_id=chat_id, message_id=msg["message_id"])
                send_message(
                    chat_id,
                    f"Gave up processing the message above after {GIVE_UP_SECONDS // 3600}h "
                    f"(last error: {record.get('last_error', 'unknown')}). Please resend it when fixed. "
                    f"A copy is kept in {FAILED_DIR}.",
                )
        except Exception:
            logger.exception("Could not return update %s — will try again next poll", upd["update_id"])
            keep.append(record)
            continue
        _move([upd["update_id"]], FAILED_DIR)
    return keep


def prune_inbox(now: float) -> None:
    for directory, max_age in ((DONE_DIR, DONE_RETENTION_SECONDS), (FAILED_DIR, FAILED_RETENTION_SECONDS)):
        if not directory.exists():
            continue
        for path in directory.glob("*.json"):
            try:
                if now - path.stat().st_mtime > max_age:
                    path.unlink()
            except OSError:
                logger.exception("Could not prune %s", path)


# ---------------------------------------------------------------------------
# Session grouping
# ---------------------------------------------------------------------------


def group_into_sessions(
    updates: list[dict],
    split_after_update_ids: set[int] | None = None,
) -> list[list[dict]]:
    """
    Group updates from the allowed user into sessions.
    A new session starts when:
      - there is a >SESSION_GAP second gap between messages, OR
      - the previous update_id is in split_after_update_ids (e.g. a /save command
        was between these messages, so they belong to separate sessions).
    Updates from other senders are silently dropped.
    """
    split_ids = split_after_update_ids or set()

    allowed_updates = []
    for upd in updates:
        msg = upd.get("message") or upd.get("edited_message")
        if not msg:
            continue
        sender_id = msg.get("from", {}).get("id")
        if sender_id != settings.telegram_allowed_user_id:
            logger.debug("Ignoring update from user %s", sender_id)
            continue
        allowed_updates.append(upd)

    if not allowed_updates:
        return []

    sessions: list[list[dict]] = []
    current_session: list[dict] = [allowed_updates[0]]

    for upd in allowed_updates[1:]:
        msg = upd.get("message") or upd.get("edited_message") or {}
        prev_msg = current_session[-1].get("message") or current_session[-1].get("edited_message") or {}
        gap = msg.get("date", 0) - prev_msg.get("date", 0)

        # Split on time gap OR if a /save command fell between these two updates
        prev_id = current_session[-1]["update_id"]
        cur_id = upd["update_id"]
        save_between = any(prev_id < sid < cur_id for sid in split_ids)

        if gap > SESSION_GAP or save_between:
            sessions.append(current_session)
            current_session = [upd]
        else:
            current_session.append(upd)

    sessions.append(current_session)
    return sessions


def session_last_message_age(session: list[dict]) -> float:
    """Seconds since the last message in the session was sent."""
    last_msg = session[-1].get("message") or session[-1].get("edited_message") or {}
    ts = last_msg.get("date", 0)
    return time.time() - ts


def session_max_update_id(session: list[dict]) -> int:
    return max(upd["update_id"] for upd in session)


# ---------------------------------------------------------------------------
# Todo inbox
# ---------------------------------------------------------------------------


def process_todo_message(task_text: str, chat_id: int) -> None:
    """Append a checkbox task to the todo inbox note."""
    inbox_path = Path(settings.obsidian_vault_path) / settings.obsidian_todo_inbox
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    task_line = f"- [ ] {task_text}  _(added {date_str})_\n"

    if inbox_path.exists():
        content = inbox_path.read_text()
        inbox_path.write_text(content.rstrip("\n") + "\n" + task_line)
    else:
        inbox_path.write_text(f"# Todo Inbox\n\n{task_line}")

    logger.info("Todo added to %s: %s", inbox_path, task_text[:80])
    send_message(chat_id, f"Added to todo inbox: {task_text}")


def process_image_todo(file_id: str, update_id: int, chat_id: int) -> None:
    """Download image, ask Claude to extract todo items, add them to the inbox."""
    path, _ = save_image(file_id, update_id)
    tmp_path = Path(f"/tmp/bridge_todo_img_{update_id}.md")
    vault_path = str(settings.obsidian_vault_path)
    try:
        prompt = (
            f"Use your Read tool to view the image at {path}.\n\n"
            f"Extract all to-do items, tasks, checklist items, or reminders visible in the image.\n"
            f"Return each item on a separate line starting with '- '.\n"
            f"If there are no to-do items in the image, return exactly: NO_TODOS"
        )
        tmp_path.write_text(prompt)
        env = os.environ.copy()
        env.pop("CLAUDECODE", None)
        with open(tmp_path) as f:
            result = subprocess.run(
                ["claude", "--print", "--dangerously-skip-permissions", "--model", settings.claude_model],
                stdin=f,
                capture_output=True,
                text=True,
                timeout=120,
                cwd=vault_path,
                env=env,
            )

        if result.returncode != 0:
            logger.error("Claude stderr: %s", result.stderr[:500])
            send_message(chat_id, "Failed to extract todos from image.")
            return

        todos = [line[2:].strip() for line in result.stdout.splitlines() if line.startswith("- ")]
        if not todos:
            send_message(chat_id, "No to-do items found in the image.")
            return

        for task_text in todos:
            process_todo_message(task_text, chat_id)

    finally:
        tmp_path.unlink(missing_ok=True)
        Path(f"/tmp/bridge_img_{update_id}.jpg").unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Command handling
# ---------------------------------------------------------------------------


def handle_commands(
    updates: list[dict],
    force_ready_chat_ids: set[int],
    cleared_chat_ids: set[int],
    save_update_ids: set[int],
    state: dict | None = None,
    failed_update_ids: set[int] | None = None,
) -> list[dict]:
    """
    Process bot commands. Returns remaining (non-command) updates.
    Modifies force_ready_chat_ids, cleared_chat_ids, and save_update_ids in place.
    save_update_ids collects update_ids of /save commands so they can be used
    as session split points. Updates whose handling raised are added to
    failed_update_ids and stay in the inbox for a later retry.
    """
    if state is None:
        state = {}
    if failed_update_ids is None:
        failed_update_ids = set()
    remaining = []
    for upd in updates:
        try:
            if _handle_update(upd, force_ready_chat_ids, cleared_chat_ids, save_update_ids, state):
                remaining.append(upd)
        except Exception as exc:
            logger.exception("Handling update %s failed — kept in inbox for retry", upd.get("update_id"))
            failed_update_ids.add(upd["update_id"])
            report_failure([upd], exc)
    return remaining


def _handle_update(
    upd: dict,
    force_ready_chat_ids: set[int],
    cleared_chat_ids: set[int],
    save_update_ids: set[int],
    state: dict,
) -> bool:
    """Handle one update if it is a command or reflection reply. True = not a command."""
    msg = upd.get("message") or upd.get("edited_message")
    if not msg:
        return True

    text = msg.get("text", "")
    chat_id = msg["chat"]["id"]
    sender_id = msg.get("from", {}).get("id")

    if sender_id != settings.telegram_allowed_user_id:
        return False  # silently drop

    # Check for reflection reply (reply-to a pending reflection prompt)
    reply_to = msg.get("reply_to_message", {})
    reply_msg_id = reply_to.get("message_id")
    pending_ids = {
        data.get("message_id"): chain_id
        for chain_id, data in state.get("pending_reflections", {}).items()
    }
    logger.info(
        "Incoming update %s: message_id=%s voice=%s reply_to=%s pending_prompt_ids=%s",
        upd.get("update_id"),
        msg.get("message_id"),
        bool(msg.get("voice")),
        reply_msg_id,
        pending_ids,
    )
    if reply_msg_id:
        pending = match_pending_reflection(state, reply_msg_id, chat_id=chat_id)
    else:
        pending = None

    if pending:
        # Transcribe voice if needed, then process as reflection
        user_text = text
        if msg.get("voice"):
            # A failure here propagates: the reply stays in the inbox and is retried.
            user_text = transcribe_voice(msg["voice"]["file_id"])
        if user_text:
            try:
                process_reflection_response(
                    pending, user_text, chat_id,
                    str(settings.obsidian_vault_path),
                    invoke_claude, send_message, state,
                )
                # Record revisit if this was a revisit reflection
                revisit_filename = pending.get("revisit_note_filename")
                if revisit_filename:
                    record_revisit(state, revisit_filename)
                # Persist now: a parked reply must survive a later failure
                # in this same cycle, which would skip the end-of-poll save.
                save_state(state)
            except Exception as exc:
                raise RuntimeError(f"Reflection response processing failed: {exc}") from exc
        return False

    if text.startswith("/save"):
        force_ready_chat_ids.add(chat_id)
        save_update_ids.add(upd["update_id"])
        send_message(chat_id, "Processing current session immediately...")
    elif text.startswith("/clear"):
        cleared_chat_ids.add(chat_id)
        send_message(chat_id, "Session cleared. Start a new message to begin a fresh session.")
    elif text.startswith("/find"):
        query = text[len("/find"):].strip()
        if not query:
            send_message(chat_id, "Usage: /find <query>\nExample: /find reproducibility")
        else:
            try:
                results = search_vault(query, str(settings.obsidian_vault_path), top_k=5)
                if not results:
                    send_message(chat_id, f'No results for "{query}". Is Smart Connections configured?')
                else:
                    lines = [f'Found {len(results)} notes matching "{query}":\n']
                    for i, r in enumerate(results, 1):
                        lines.append(f"{i}. [[{r['title']}]] ({r['score']:.2f})")
                    send_message(chat_id, "\n".join(lines))
            except Exception as exc:
                logger.exception("Search failed for query: %s", query)
                send_message(chat_id, f"Search error: {exc}")
    elif text.startswith("/ask"):
        query = text[len("/ask"):].strip()
        if not query:
            send_message(chat_id, "Usage: /ask <question>\nExample: /ask What do I know about spaced repetition?")
        else:
            handle_ask_command(query, chat_id, upd["update_id"])
    elif text.startswith("/revisit"):
        state.update(
            handle_revisit_command(text, chat_id, state, send_message, invoke_claude)
        )
    elif text.startswith("/reflect"):
        state.update(
            handle_reflect_command(text, chat_id, state, send_message, invoke_claude)
        )
    elif text.startswith("/help"):
        send_message(
            chat_id,
            "Commands:\n"
            "/save — process current session immediately\n"
            "/clear — discard current session\n"
            "/find <query> — search vault notes by semantic similarity\n"
            "/ask <question> — ask a question across your vault notes\n"
            "/revisit [topic] — revisit a saved note with guided reflection\n"
            "/reflect — manage reflection chains (list, trigger, pause, ...)\n"
            "/help — show this message\n\n"
            "Send a URL, voice note, image, or PDF to save a resource to your Obsidian vault.\n"
            "Start a message with 'todo: ' to add a task directly to your todo inbox.\n"
            "Send a photo with caption starting 'todo' to extract tasks from the image.",
        )
    elif text.lower().startswith("todo:"):
        task_text = text[5:].strip()
        if task_text:
            process_todo_message(task_text, chat_id)
        else:
            send_message(chat_id, "Usage: todo: <task description>")
    elif msg.get("photo") and msg.get("caption", "").lower().startswith("todo"):
        best = max(msg["photo"], key=lambda p: p.get("file_size", 0))
        process_image_todo(best["file_id"], upd["update_id"], chat_id)
    else:
        return True
    return False


# ---------------------------------------------------------------------------
# /ask — RAG question-answering
# ---------------------------------------------------------------------------


def _strip_note_metadata(content: str) -> str:
    """Strip frontmatter, attachment embeds, and footer from a vault note."""
    # Strip YAML frontmatter
    if content.startswith("---"):
        end = content.find("---", 3)
        if end != -1:
            content = content[end + 3:].strip()
    # Strip attachment embeds at the bottom
    lines = content.split("\n")
    while lines and (
        re.match(r"^!\[\[Attachments/", lines[-1])
        or lines[-1].strip() == ""
    ):
        lines.pop()
    # Strip "Saved via Telegram" footer
    while lines and (
        lines[-1].strip().startswith("*Saved via Telegram")
        or lines[-1].strip() == "---"
        or lines[-1].strip() == ""
    ):
        lines.pop()
    return "\n".join(lines)


def handle_ask_command(query: str, chat_id: int, update_id: int) -> None:
    """RAG search: find related notes, read them, ask Claude, send answer."""
    vault_path = str(settings.obsidian_vault_path)

    send_message(chat_id, "Working on it...")

    # Semantic search
    try:
        results = search_vault(query, vault_path, top_k=5)
    except Exception as exc:
        logger.exception("Search failed for /ask query: %s", query)
        send_message(chat_id, f"Search error: {exc}")
        return

    if not results:
        send_message(chat_id, f'No notes found matching "{query}". Is Smart Connections configured?')
        return

    # Read matched notes with token budget
    MAX_CONTEXT_CHARS = 80_000
    notes_parts: list[str] = []
    total_chars = 0
    notes_used = 0

    for r in results:
        note_path = Path(vault_path) / r["path"]
        if not note_path.exists():
            logger.warning("Note file not found: %s", note_path)
            continue
        try:
            content = note_path.read_text(errors="ignore")
        except OSError:
            logger.warning("Could not read note: %s", note_path)
            continue

        cleaned = _strip_note_metadata(content)
        if total_chars + len(cleaned) > MAX_CONTEXT_CHARS and notes_used > 0:
            break

        notes_parts.append(
            f"### [[{r['title']}]] (similarity: {r['score']:.2f})\n\n{cleaned}"
        )
        total_chars += len(cleaned)
        notes_used += 1

    if not notes_parts:
        send_message(chat_id, "Found matching notes but could not read any of them from disk.")
        return

    notes_block = "\n\n---\n\n".join(notes_parts)

    # Build prompt
    template = ASK_PROMPT_TEMPLATE.read_text()
    prompt = (
        template
        .replace("{question}", query)
        .replace("{notes_block}", notes_block)
        .replace("{note_count}", str(notes_used))
    )

    # Invoke Claude
    try:
        answer = invoke_claude(prompt, update_id, vault_path)
    except Exception as exc:
        logger.exception("Claude failed for /ask query: %s", query)
        send_message(chat_id, f"Failed to generate answer: {exc}")
        return

    answer = answer.strip()
    if not answer:
        send_message(chat_id, "Claude returned an empty response. Try rephrasing your question.")
        return

    # Build reply with sources header
    sources = ", ".join(f"[[{r['title']}]]" for r in results[:notes_used])
    header = f"Sources: {sources}\n\n"
    full_reply = header + answer
    if len(full_reply) > 4096:
        full_reply = full_reply[:4093] + "..."

    send_message(chat_id, full_reply)


# ---------------------------------------------------------------------------
# Prompt building
# ---------------------------------------------------------------------------


def build_prompt(
    session: list[dict], resource_folder: str, vault_path: str
) -> tuple[str, list[str], list[tuple[str, bytes]], list[str], bool]:
    template = PROMPT_TEMPLATE.read_text()

    now = datetime.now(timezone.utc)
    date_str = now.strftime("%Y-%m-%d")
    datetime_str = now.strftime("%Y-%m-%d %H:%M")

    urls: list[str] = []
    voice_texts: list[str] = []
    voice_todo_texts: list[str] = []
    plain_texts: list[str] = []
    image_paths: list[str] = []
    pdf_texts: list[str] = []
    fetch_failed = False
    failed_urls: list[str] = []
    content_parts: list[str] = []
    unsupported_docs: list[str] = []
    pending_attachments: list[tuple[str, bytes]] = []  # (extension, raw_bytes) — saved after title is known
    source_url_or_type = "attachment"
    source_id = ""

    for upd in session:
        msg = upd.get("message") or upd.get("edited_message") or {}
        update_id = upd["update_id"]

        # Voice note
        if "voice" in msg:
            logger.info("Transcribing voice note...")
            text = transcribe_voice(msg["voice"]["file_id"])
            m = _TODO_RE.match(text)
            if m:
                voice_todo_texts.append(text[m.end():].strip())
                logger.info("Voice todo detected: %s", text[:80])
            else:
                voice_texts.append(text)

        # Photo / image
        elif "photo" in msg:
            # Telegram sends multiple resolutions; use the largest
            best = max(msg["photo"], key=lambda p: p.get("file_size", 0))
            path, img_bytes = save_image(best["file_id"], update_id)
            image_paths.append(path)
            pending_attachments.append((".jpg", img_bytes))
            caption = msg.get("caption", "")
            if caption:
                plain_texts.append(caption)

        # Document (PDF, text-based, or other)
        elif "document" in msg:
            doc = msg["document"]
            mime = doc.get("mime_type", "")
            original_name = doc.get("file_name", f"attachment_{update_id}")
            if mime == "application/pdf":
                logger.info("Extracting PDF text...")
                text, pdf_bytes = extract_pdf(doc["file_id"])
                if text.strip():
                    pdf_texts.append(text)
                else:
                    logger.warning("PDF attachment contained no readable text")
                pending_attachments.append((".pdf", pdf_bytes))
                source_url_or_type = "pdf"
            else:
                # Try to read as a text document
                logger.info("Attempting text extraction for %s (mime: %s)", original_name, mime)
                text = extract_text_document(doc["file_id"], original_name)
                if text is not None:
                    # Determine file extension; default to .md
                    name_path = Path(original_name)
                    ext = name_path.suffix if name_path.suffix not in ("", ".") else ".md"
                    logger.info("Extracted text from %s (%d chars)", original_name, len(text))
                    if text.strip():
                        pending_attachments.append((ext, text.encode("utf-8")))
                        content_parts.append(f"--- Content of {original_name} ---\n{text}")
                        source_url_or_type = f"document:{original_name}"
                    else:
                        logger.warning("Document %s contained no readable text", original_name)
                        unsupported_docs.append(original_name)
                else:
                    logger.warning("Unsupported document: %s (mime: %s)", original_name, mime)
                    unsupported_docs.append(original_name)

        # Text message — may contain a URL or be plain context
        elif "text" in msg or "caption" in msg:
            text = msg.get("text") or msg.get("caption", "")
            # Detect bare URLs
            url_match = re.search(r"https?://\S+", text)
            if url_match:
                url = url_match.group(0).rstrip(".,;)")
                urls.append(url)
                # Non-URL portion may be additional context
                context_text = text.replace(url, "").strip()
                if context_text:
                    plain_texts.append(context_text)
            else:
                plain_texts.append(text)

    # Fetch URLs
    for url in urls:
        if is_youtube_url(url):
            fetched, failed = fetch_youtube_transcript(url)
            if failed:
                # Fall back to Jina Reader for page title/description
                fetched, failed = fetch_url(url)
        else:
            fetched, failed = fetch_url(url)
        if failed:
            fetch_failed = True
            failed_urls.append(url)
            source_url_or_type = url
        else:
            if fetched and fetched.strip():
                content_parts.append(fetched)
                source_url_or_type = url
                # Save fetched page as a markdown attachment
                pending_attachments.append((".md", fetched.encode("utf-8")))
            else:
                logger.warning("URL fetch returned no content for %s", url)
                fetch_failed = True
                failed_urls.append(url)
                source_url_or_type = url

    # Add PDF texts
    content_parts.extend(pdf_texts)

    # Compute source_id
    if urls:
        source_id = sha256_of(urls[0])
    elif pdf_texts:
        source_id = sha256_of("".join(pdf_texts)[:500])
    elif image_paths:
        source_id = sha256_of(image_paths[0])
    else:
        source_id = sha256_of("".join(plain_texts)[:500])

    # Build content block
    failed_block = ""
    if failed_urls:
        failed_lines = "\n".join(f"  - {u}" for u in failed_urls)
        failed_block = (
            f"[URL FETCH FAILED]\n"
            f"The following URLs could NOT be retrieved:\n{failed_lines}"
        )

    if content_parts and failed_block:
        content_block = failed_block + "\n\n---\n\n" + "\n\n---\n\n".join(content_parts)
    elif failed_block:
        content_block = failed_block
    elif content_parts:
        content_block = "\n\n---\n\n".join(content_parts)
    else:
        content_block = "(No URL or document content — context-only note)"

    # Voice / context
    voice_context = "\n".join(voice_texts + plain_texts) if (voice_texts or plain_texts) else "No context provided"

    # Image line
    image_lines = []
    for p in image_paths:
        image_lines.append(
            f"There is an image at {p}. Use your Read tool to view it. "
            f"Default to a concise description or summary of its content — do NOT transcribe it in full "
            f"unless the user context explicitly requests transcription or text extraction."
        )
    image_line_block = "\n".join(image_lines) if image_lines else ""

    attachment_line_block = ""

    # Semantic search for related notes
    related_notes_block = ""
    try:
        search_query = " ".join(content_parts[:3])[:1000] if content_parts else voice_context
        if search_query and search_query != "No context provided":
            results = search_vault(search_query, vault_path, top_k=10)
            if results:
                lines = ["## Existing vault notes most related to this content (by semantic similarity):"]
                for i, r in enumerate(results, 1):
                    lines.append(f"{i}. {r['path']} ({r['score']:.2f})")
                related_notes_block = "\n".join(lines)
    except Exception:
        logger.exception("Semantic search failed during prompt building — continuing without")

    # Collect existing vault tags for reuse
    existing_tags_block = ""
    try:
        tags = [t for t in collect_vault_tags(vault_path) if t not in ("resource", "reading-list")]
        if tags:
            existing_tags_block = "Existing vault tags: " + ", ".join(tags)
    except Exception:
        logger.exception("Tag collection failed — continuing without")

    filled = (
        template
        .replace("{content_or_fetch_failed_message}", content_block)
        .replace("{voice_context_or_none}", voice_context)
        .replace("{source_url_or_type}", source_url_or_type)
        .replace("{source_id}", source_id)
        .replace("{date}", date_str)
        .replace("{datetime}", datetime_str)
        .replace("{image_line_if_present}", (image_line_block + "\n" + attachment_line_block).strip())
        .replace("{resource_folder}", resource_folder)
        .replace("{related_notes}", related_notes_block)
        .replace("{existing_tags}", existing_tags_block)
    )

    # Voice notes and plain text are context for a resource, not evidence that
    # a resource was retrieved. Requiring actual source content here prevents
    # context-only prompts from becoming fabricated "resource" notes.
    has_source_content = bool(content_parts or pdf_texts or image_paths)
    return filled, unsupported_docs, pending_attachments, voice_todo_texts, has_source_content


# ---------------------------------------------------------------------------
# Claude invocation
# ---------------------------------------------------------------------------


# A note whose source has to be fetched again can take over four minutes.
NOTE_TIMEOUT_SECONDS = 600


def invoke_claude(
    prompt: str, session_id: int, vault_path: str,
    model: str = settings.claude_model, tools: str | None = None, timeout: int = 300,
) -> str:
    """
    Write prompt to /tmp file, pipe to claude CLI, return stdout.

    `tools` maps to `claude --tools`: pass "" to disable all tools (a bounded,
    single-shot completion with no vault scanning); leave None for the default toolset.
    """
    tmp_path = Path(f"/tmp/bridge_prompt_{session_id}.md")
    try:
        tmp_path.write_text(prompt)
        env = os.environ.copy()
        env.pop("CLAUDECODE", None)  # allow nested invocation from within a Claude Code session
        cmd = ["claude", "--print", "--dangerously-skip-permissions", "--model", model]
        if tools is not None:
            cmd += ["--tools", tools]
        with open(tmp_path) as f:
            result = subprocess.run(
                cmd,
                stdin=f,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=vault_path,
                env=env,
            )
        if result.returncode != 0:
            # Auth failures ("OAuth session expired...") are printed on stdout,
            # so log both streams or the cause is invisible.
            logger.error(
                "Claude failed (exit %d). stderr: %s | stdout: %s",
                result.returncode, result.stderr[:1000], result.stdout[:1000],
            )
            detail = (result.stderr.strip() or result.stdout.strip() or "no output")
            raise RuntimeError(f"Claude exited with code {result.returncode}: {detail[:200]}")
        return result.stdout
    finally:
        tmp_path.unlink(missing_ok=True)


def parse_saved_filename(stdout: str) -> str | None:
    for line in stdout.splitlines():
        if line.startswith("SAVED:"):
            return line.split(":", 1)[1].strip()
    return None


_PLACEHOLDER_TITLE_RE = re.compile(
    r"\b(?:untitled|no content retrieved|content unavailable|no source retrieved)\b",
    re.IGNORECASE,
)
_PLACEHOLDER_MARKERS = (
    "no content was available for this resource",
    "no attachment content was available to summarise",
    "key points are entirely missing",
    "surrounding context only",
)


def placeholder_note_reason(note_path: Path) -> str | None:
    """Return a reason if Claude produced a known no-source placeholder note."""
    try:
        content = note_path.read_text(errors="ignore")
    except OSError as exc:
        logger.warning("Could not validate generated note %s: %s", note_path, exc)
        return None

    title_match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else note_path.stem
    if _PLACEHOLDER_TITLE_RE.search(title):
        return f"placeholder title: {title}"

    lower = content.lower()
    hits = [marker for marker in _PLACEHOLDER_MARKERS if marker in lower]
    if len(hits) >= 2:
        return "no-source placeholder markers: " + ", ".join(hits)
    return None


def quarantine_rejected_note(note_path: Path, vault_path: Path) -> Path:
    """Move a rejected generated note to an ignored, recoverable vault trash folder."""
    rejected_dir = vault_path / ".trash" / "bridge-rejected"
    rejected_dir.mkdir(parents=True, exist_ok=True)
    destination = rejected_dir / note_path.name
    if destination.exists():
        destination = rejected_dir / f"{note_path.stem}-{int(time.time())}{note_path.suffix}"
    shutil.move(str(note_path), str(destination))
    return destination


# ---------------------------------------------------------------------------
# Session processing
# ---------------------------------------------------------------------------


def process_session(session: list[dict]) -> None:
    chat_id = (
        (session[0].get("message") or session[0].get("edited_message") or {})
        .get("chat", {})
        .get("id")
    )
    session_id = session_max_update_id(session)
    vault_path = str(settings.obsidian_vault_path)
    resource_folder = settings.obsidian_resource_folder

    logger.info("Processing session %s (%d messages)", session_id, len(session))

    try:
        prompt, unsupported_docs, pending_attachments, todo_texts, has_source_content = build_prompt(
            session, resource_folder, vault_path
        )

        # Handle voice todos immediately, independently of any other content
        for task_text in todo_texts:
            process_todo_message(task_text, chat_id)

        if unsupported_docs:
            names = ", ".join(unsupported_docs)
            send_message(chat_id, f"Skipped unsupported file(s): {names}")

        # Do not ask the LLM to invent a resource when the session contained
        # only context (e.g. a voice prompt) or failed/unreadable sources.
        if not has_source_content:
            if not unsupported_docs and not todo_texts:
                logger.warning("No readable source content for session %s — skipping note", session_id)
                send_message(
                    chat_id,
                    "Nothing saved: no readable resource content was received or retrieved.",
                )
            return

        stdout = invoke_claude(prompt, session_id, vault_path, timeout=NOTE_TIMEOUT_SECONDS)
        filename = parse_saved_filename(stdout)

        if filename is None:
            logger.warning(
                "Claude did not return SAVED: line for session %s. Output: %s",
                session_id,
                stdout[:500],
            )
            send_message(
                chat_id,
                f"Note processing failed — Claude did not save a file. Response:\n{stdout[:300]}",
            )
            return

        note_title = Path(filename).stem
        note_path_for_reply = Path(vault_path) / resource_folder / Path(filename).name

        # Defense in depth: even if the model ignores the prompt, never publish
        # a note that is clearly a no-source placeholder.
        if note_path_for_reply.exists():
            rejection_reason = placeholder_note_reason(note_path_for_reply)
            if rejection_reason:
                try:
                    rejected_path = quarantine_rejected_note(note_path_for_reply, Path(vault_path))
                    logger.warning(
                        "Rejected placeholder note %s (%s); moved to %s",
                        note_title,
                        rejection_reason,
                        rejected_path,
                    )
                except OSError:
                    logger.exception("Could not quarantine rejected note %s", note_path_for_reply)
                send_message(
                    chat_id,
                    "Nothing saved: the generated note contained no usable source content.",
                )
                return

        # Save pending attachments with the note title
        attachments_dir = Path(vault_path) / "Attachments"
        attachments_dir.mkdir(parents=True, exist_ok=True)
        saved_attachment_names: list[str] = []
        for i, (ext, raw_bytes) in enumerate(pending_attachments):
            suffix = f" ({i + 1})" if len(pending_attachments) > 1 else ""
            doc_name = f"{note_title}{suffix}{ext}"
            save_to = attachments_dir / doc_name
            save_to.write_bytes(raw_bytes)
            saved_attachment_names.append(doc_name)
            logger.info("Attachment saved to %s", save_to)

        # Append attachment links to the end of the note
        if saved_attachment_names:
            # Use basename only — Claude sometimes returns the full relative path in SAVED:
            note_path = Path(vault_path) / resource_folder / Path(filename).name
            if not note_path.exists():
                logger.warning(
                    "Note file not found at %s — attachment links not appended", note_path
                )
            if note_path.exists():
                note_content = note_path.read_text()
                embed_lines = "\n".join(f"![[Attachments/{name}]]" for name in saved_attachment_names)
                note_content = note_content.rstrip("\n") + "\n\n" + embed_lines + "\n"
                note_path.write_text(note_content)

        # Count related notes mentioned
        related_count = stdout.count("[[") - stdout.count("[[Note Title]]")
        related_count = max(0, related_count)

        # Read the note aloud and embed the audio under its title, before the
        # Pages publish so the rendered page carries the same player.
        spoken_path = None
        if note_path_for_reply.exists():
            try:
                spoken_path = narrate_note(note_path_for_reply, Path(vault_path), note_title)
            except Exception:
                logger.exception("Speech synthesis failed for %s — continuing", note_title)

        # Publish to GitHub Pages (if configured)
        pages_url = None
        if settings.pages_repo_path and settings.pages_base_url:
            try:
                pages_url = publish_note(
                    note_path_for_reply,
                    settings.pages_repo_path,
                    settings.pages_base_url,
                    Path(vault_path),
                )
                if pages_url:
                    git_commit_and_push(
                        settings.pages_repo_path,
                        f"Publish: {note_title}",
                    )
            except Exception:
                logger.exception("GitHub Pages publish failed for %s — continuing", note_title)

        # Build reply
        reply = f"Saved: [[{note_title}]]"
        if related_count:
            reply += f" — {related_count} related note{'s' if related_count > 1 else ''} linked"

        if pages_url:
            reply += f"\n\n{pages_url}"
            # Add a short preview (first few lines of body, stripped of markup)
            if note_path_for_reply.exists():
                note_body = note_path_for_reply.read_text()
                if note_body.startswith("---"):
                    end = note_body.find("---", 3)
                    if end != -1:
                        note_body = note_body[end + 3:].strip()
                # Grab the first few non-empty, non-heading lines as preview
                preview_lines = []
                for line in note_body.split("\n"):
                    line = line.strip()
                    if not line or line.startswith(("#", ">", "---", "![[")):
                        continue
                    preview_lines.append(line)
                    if len(preview_lines) >= 3:
                        break
                if preview_lines:
                    preview = "\n".join(preview_lines)
                    max_preview = 4096 - len(reply) - 10
                    if len(preview) > max_preview:
                        preview = preview[:max_preview] + "…"
                    reply += f"\n\n{preview}"
        else:
            # Fall back to inline note body (original behaviour)
            note_body = ""
            if note_path_for_reply.exists():
                note_body = note_path_for_reply.read_text()
                if note_body.startswith("---"):
                    end = note_body.find("---", 3)
                    if end != -1:
                        note_body = note_body[end + 3:].strip()
            if note_body:
                max_body = 4096 - len(reply) - 10
                if len(note_body) > max_body:
                    note_body = note_body[:max_body] + "…"
                reply += f"\n\n{note_body}"

        confirmation = send_message(chat_id, reply)

        if spoken_path and spoken_path.exists():
            try:
                voice_path = to_telegram_voice(spoken_path)
                if voice_path:
                    send_voice(chat_id, voice_path, confirmation.get("message_id"))
                    voice_path.unlink(missing_ok=True)
            except Exception:
                logger.exception("Could not send the voice note for %s", note_title)

        logger.info("Session %s → %s", session_id, filename)

    except Exception as exc:
        logger.exception("Failed to process session %s", session_id)
        # The caller tells the user (once) and keeps the session in the inbox for retry.
        # Only backoff on quota/rate-limit or Claude failures — not transient network errors
        exc_str = str(exc).lower()
        is_quota = any(kw in exc_str for kw in ("quota", "rate", "limit", "429", "overloaded", "capacity"))
        is_transient_network = any(h in exc_str for h in ("connection reset", "econnreset", "errno 54", "timed out", "timeout", "connection refused"))
        if is_quota or (not is_transient_network):
            backoff_seconds = 900
            state = load_state()
            state["backoff_until"] = time.time() + backoff_seconds
            save_state(state)
            logger.info("Backoff set for %d seconds (quota-related: %s)", backoff_seconds, is_quota)
        else:
            logger.info("Transient network error — no backoff, will retry on next poll")
        raise

    finally:
        # Clean up any temp image files from this session
        for upd in session:
            update_id = upd["update_id"]
            img_path = Path(f"/tmp/bridge_img_{update_id}.jpg")
            img_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Main poll loop
# ---------------------------------------------------------------------------


def run_poll() -> None:
    state = load_state()
    last_offset = state.get("last_offset", 0)

    # Check backoff — skip this poll if we're still in a cooldown period
    backoff_until = state.get("backoff_until", 0)
    if time.time() < backoff_until:
        remaining = int(backoff_until - time.time())
        logger.info("In backoff period (%d seconds remaining). Skipping poll.", remaining)
        return

    # Retry replies parked while Claude was unreachable
    try:
        state = drain_parked_reflections(
            state, str(settings.obsidian_vault_path), invoke_claude, send_message,
        )
        save_state(state)
    except Exception:
        logger.exception("Parked-reflection retry failed — continuing with normal poll")

    # Check and send due reflection prompts
    try:
        chat_id_for_reflections = settings.telegram_allowed_user_id
        state = check_and_send_reflections(state, chat_id_for_reflections, send_message, invoke_claude)
        save_state(state)
    except Exception:
        logger.exception("Reflection check failed — continuing with normal poll")

    logger.info("Polling with offset=%s", last_offset + 1)
    updates = get_updates(last_offset + 1)

    # Save to the inbox, then acknowledge: from here on the local copy is authoritative.
    if updates:
        spool_updates(updates)
        state["last_offset"] = max(last_offset, max(upd["update_id"] for upd in updates))
        save_state(state)

    now = time.time()
    prune_inbox(now)
    records = give_up_stale(load_pending(), now)
    # Failed updates wait RETRY_SECONDS between attempts.
    records = [r for r in records if _retry_due(r, now)]
    if not records:
        logger.info("No new updates.")
        return
    pending = [r["update"] for r in records]
    previously_failed = {r["update"]["update_id"] for r in records if r.get("attempts")}

    force_ready_chat_ids: set[int] = set()
    cleared_chat_ids: set[int] = set()
    save_update_ids: set[int] = set()
    failed_update_ids: set[int] = set()

    # Handle commands first; get back non-command updates
    remaining = handle_commands(
        pending, force_ready_chat_ids, cleared_chat_ids, save_update_ids,
        state=state, failed_update_ids=failed_update_ids,
    )
    remaining_ids = {upd["update_id"] for upd in remaining}
    mark_done({upd["update_id"] for upd in pending} - remaining_ids - failed_update_ids)
    save_state(state)

    sessions = group_into_sessions(remaining, split_after_update_ids=save_update_ids)
    logger.info("Grouped %d updates into %d session(s)", len(remaining), len(sessions))
    # Updates group_into_sessions ignores (other senders, non-message updates) are done.
    mark_done(remaining_ids - {upd["update_id"] for s in sessions for upd in s})

    for session in sessions:
        chat_id = (
            (session[0].get("message") or session[0].get("edited_message") or {})
            .get("chat", {})
            .get("id")
        )
        session_ids = [upd["update_id"] for upd in session]

        # Drop cleared sessions (but never one that already failed: /clear means "this draft")
        if chat_id in cleared_chat_ids and not previously_failed.intersection(session_ids):
            logger.info("Discarding cleared session for chat %s", chat_id)
            mark_done(session_ids)
            continue

        # Check if session is ready (timeout elapsed or /save issued)
        age = session_last_message_age(session)
        forced = chat_id in force_ready_chat_ids
        if age < settings.session_timeout_seconds and not forced:
            logger.info(
                "Session not ready yet (last message %ds ago, timeout=%ds). Skipping.",
                int(age),
                settings.session_timeout_seconds,
            )
            continue  # stays in the inbox until ready

        try:
            process_session(session)
        except Exception as exc:
            # process_session has logged it and set any backoff; keep it for retry.
            report_failure(session, exc)
            raise
        mark_done(session_ids)

    state = load_state()  # process_session may have saved state itself
    state["backoff_until"] = 0
    save_state(state)
    logger.info("Poll cycle done (last_offset=%s)", state.get("last_offset"))


POLL_INTERVAL_SECONDS = 120

_shutdown = False


def _handle_signal(signum, _frame) -> None:
    global _shutdown
    _shutdown = True
    logger.info("Received signal %d — finishing current cycle then exiting.", signum)


def main() -> None:
    # Long-lived loop by default; `--once` runs a single poll (manual/testing).
    # The daemon stays resident so steady-state polling never depends on launchd
    # repeatedly spawning new processes — which can silently stop after long
    # uptime / heavy sleep cycling, even though the agent is still "loaded".
    once = "--once" in sys.argv
    # Keep this file in place so every instance locks the same inode.
    with LOCK_FILE.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("Another poller holds the lock — exiting.")
            return

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)
        if once:
            run_poll()
            return
        logger.info("Starting long-lived poll loop (interval=%ds).", POLL_INTERVAL_SECONDS)
        while not _shutdown:
            try:
                run_poll()
            except Exception:
                logger.exception("Poll cycle failed — continuing loop.")
            # Sleep in 1s slices so a shutdown signal is acted on promptly.
            for _ in range(POLL_INTERVAL_SECONDS):
                if _shutdown:
                    break
                time.sleep(1)
    logger.info("Poll loop stopped; lock released.")


if __name__ == "__main__":
    main()
