"""Bring the vault wiki up to date: stage new capture notes, then ingest them one at a time.

wiki_fetch.py adds new sources to a queue in the wiki's state folder, and each source
leaves it once wiki_ingest.py has published its page. A source that fails stays queued
for the next run, behind the new ones. Two failures in a row end the run, since that
usually means a usage limit.

    PATH="$HOME/.local/bin:$PATH" .venv/bin/python local/wiki_update.py [--notify]

--notify sends a Telegram message if anything was added or went wrong.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import traceback
from pathlib import Path

from wiki_runtime import atomic_write, lock, state_dir

HERE = Path(__file__).parent
MAX_FAILURES = 2


def step(script: str, *args) -> tuple[bool, str]:
    proc = subprocess.run([sys.executable, str(HERE / script), *map(str, args)],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    print(proc.stdout, flush=True)
    return proc.returncode == 0, proc.stdout


def last_line(output: str) -> str:
    return next((line.strip() for line in reversed(output.splitlines()) if line.strip()), "no output")[:300]


def update(vault: Path) -> tuple[str, bool]:
    """Run both stages; return what to tell the user ('' if nothing happened) and whether all went well."""
    queue = state_dir(vault) / "queue.txt"
    read = lambda: queue.read_text(encoding="utf-8").splitlines() if queue.exists() else []
    earlier = read()
    ok, output = step("wiki_fetch.py", "--batch", queue, "--vault", vault)
    if not ok:
        return f"Wiki update failed while looking for new sources: {last_line(output)}", False
    unclassified = output.count(": classification failed (")
    waiting = [line for line in read() if line not in earlier] + earlier

    added, failed, in_a_row = [], [], 0
    for line in list(waiting):
        slug, note = line.split("|", 1)
        page = vault / "wiki" / "sources" / f"{slug}.md"
        if not page.exists():
            ok, output = step("wiki_ingest.py", slug, "--capture", note, "--vault", vault)
            if not ok or not page.exists():
                failed.append(f"{note}: {last_line(output)}")
                waiting.remove(line)
                waiting.append(line)
                atomic_write(queue, "\n".join(waiting) + "\n")
                in_a_row += 1
                if in_a_row == MAX_FAILURES:
                    break
                continue
            added.append(note)
        in_a_row = 0
        waiting.remove(line)
        atomic_write(queue, "".join(f"{item}\n" for item in waiting))

    parts = []
    if added:
        parts.append(f"Wiki updated with {len(added)} new source(s):\n" + "\n".join(f"- {n}" for n in added))
    if failed:
        parts.append(f"{len(failed)} source(s) failed:\n" + "\n".join(f"- {f}" for f in failed))
    if waiting:
        parts.append(f"{len(waiting)} source(s) are waiting for the next run.")
    if unclassified:
        parts.append(f"{unclassified} note(s) could not be classified and will be tried again next time.")
    return "\n\n".join(parts), not failed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", action="store_true", help="send the summary to Telegram")
    ap.add_argument("--vault", type=Path)
    args = ap.parse_args()
    from config import settings
    vault = args.vault or settings.obsidian_vault_path
    try:
        with lock(vault, "update", blocking=False):
            message, ok = update(vault)
    except BlockingIOError:
        raise SystemExit("Another wiki update is running")
    except Exception as exc:
        traceback.print_exc()
        message, ok = f"Wiki update stopped: {type(exc).__name__}: {exc}", False
    print(message or "Nothing new for the wiki.")
    if message and args.notify:
        from poller import send_message
        send_message(settings.telegram_allowed_user_id, message[:4000])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
