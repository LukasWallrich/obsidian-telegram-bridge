#!/usr/bin/env python3
"""Read existing saved notes aloud, newest first.

New notes get their audio when they are saved. This walks the notes that
already existed, and can be stopped and restarted: a note whose audio file
already decodes is skipped, so a re-run only fills the gaps.

The free tier allows 20 requests a minute, and a note takes one request per
2,000 characters, so the pacing below stays well inside it. Notes the free tier
refuses move to the paid voice at about $0.09 each, so use --limit on long runs.

Usage (from the repository root):
    .venv/bin/python local/backfill_audio.py [--limit N] [--dry-run]
"""

import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from config import settings
from poller import invoke_claude
from tts import spoken_script, synthesize
from pages import git_commit_and_push, publish_note

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger("backfill")

SECONDS_BETWEEN_NOTES = 5  # keeps a multi-chunk note under 20 requests a minute


def notes_newest_first(vault: Path) -> list[Path]:
    folder = vault / settings.obsidian_resource_folder
    return sorted(folder.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="stop after N notes")
    parser.add_argument("--dry-run", action="store_true", help="list what would be spoken")
    parser.add_argument("--force", action="store_true", help="redo notes that already have audio")
    args = parser.parse_args()

    vault = Path(settings.obsidian_vault_path)
    attachments = vault / "Attachments"
    done = failed = skipped = 0

    for note_path in notes_newest_first(vault):
        if args.limit is not None and done >= args.limit:
            break

        title = note_path.stem
        audio_path = attachments / f"{title}.mp3"
        embed = f"![[Attachments/{audio_path.name}]]"
        content = note_path.read_text()
        if embed in content and audio_path.exists() and not args.force:
            skipped += 1
            continue

        text = spoken_script(content, invoke_claude, str(vault))
        if not text:
            logger.info("no spoken content: %s", title)
            skipped += 1
            continue

        if args.dry_run:
            print(f"{len(text):6d} characters  {title}")
            done += 1
            continue

        model = synthesize(text, audio_path)
        if model is None:
            logger.warning("no audio for %s", title)
            failed += 1
            continue

        if embed not in content:
            lines = content.split("\n")
            for index, line in enumerate(lines):
                if line.startswith("# "):
                    lines.insert(index + 1, f"\n{embed}")
                    break
            else:
                lines += ["", embed]
            note_path.write_text("\n".join(lines))

        if settings.pages_repo_path and settings.pages_base_url:
            try:
                publish_note(note_path, settings.pages_repo_path,
                             settings.pages_base_url, vault)
            except Exception:
                logger.exception("Pages render failed for %s — continuing", title)

        done += 1
        logger.info("%s → %s (%s)", title, audio_path.name, model)
        time.sleep(SECONDS_BETWEEN_NOTES)

    if done and not args.dry_run and settings.pages_repo_path:
        git_commit_and_push(settings.pages_repo_path, f"Add spoken audio for {done} notes")

    logger.info("done %d, skipped %d, failed %d", done, skipped, failed)


if __name__ == "__main__":
    main()
