"""Stage capture notes as wiki sources: find their full text, name them, skip what doesn't belong.

For every capture note in Resources/Saved/ that no wiki source page links to yet:

1. Text: every .md/.pdf the note embeds from Attachments/ (a capture made from several
   links has one numbered attachment per link); failing that, the note's URL through the
   bridge's own fetchers (Jina with the API key and blocked-page detection, or YouTube
   transcripts). Pages fetchable at capture time may not be now, which is why saved
   attachments come first. An arXiv abstract page is swapped for its PDF, and a page
   saved with too little text is fetched again.
2. Duplicates (same URL or same text as an ingested or already staged source) are dropped.
3. A cheap model call classifies each text: is it a knowledge source at all (not a receipt,
   promo or empty page), and what is its slug (first-author surname or organisation + year).
   Texts it turns down are remembered, so later runs don't ask again.
4. Kept texts are copied to Attachments/wiki-sources/<slug>/ and listed, one per line, as
   `<slug>|<capture note name>` in the batch file, oldest capture first. An existing batch
   file is added to, and the notes in it are left alone; wiki_update.py uses it as a queue.

    PATH="$HOME/.local/bin:$PATH" .venv/bin/python local/wiki_fetch.py --batch /tmp/batch.txt
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from config import settings
from media import fetch_url, fetch_youtube_transcript, is_youtube_url
from wiki_lint import split_page
from wiki_runtime import atomic_write, run_process, state_dir

CLASSIFIER_MODEL = "sonnet"
MIN_WORDS = 300
EMBED_RE = re.compile(r"!\[\[(Attachments/[^\]|]+\.(?:md|pdf))\]\]")

CLASSIFY_PROMPT = """Below is the start of a document saved to a personal knowledge vault about research, AI and academia. Decide whether it is a knowledge source worth adding to a wiki (an article, paper, report, essay, blog post, talk transcript, podcast transcript, tool documentation), or something that is not (a receipt, invoice, advert or promo, personal or administrative document, an error, login or paywall page, near-empty text, or only the abstract or first page of a longer paper).

Reply with JSON only, no prose:
{{"include": true or false, "reason": "<at most 12 words>", "slug": "<surname of the first author, speaker or blogger, or the organisation if no person is named, lower-case ASCII, hyphenated, then the publication year, e.g. guest-2025 or hbr-2026>"}}

Capture note title: {title}
URL: {url}

Document start:
{head}

Document end:
{tail}"""


def text_of(path: Path) -> str:
    if path.suffix == ".pdf":
        out = subprocess.run(["pdftotext", str(path), "-"], capture_output=True, text=True)
        return out.stdout
    return path.read_text(encoding="utf-8", errors="ignore")


def candidate_texts(vault: Path, note: Path) -> list[tuple[str, str, Path | None]]:
    """(text, url, pdf_or_None) for each document the capture holds."""
    raw = note.read_text(encoding="utf-8")
    fm, _ = split_page(raw)
    url = str((fm or {}).get("source") or "")
    found = []
    for rel in dict.fromkeys(EMBED_RE.findall(raw)):
        path = vault / rel
        if path.exists():
            text = text_of(path)
            m = re.search(r"^URL Source:\s*(\S+)", text, re.MULTILINE)
            found.append((text, m.group(1) if m else url, path if path.suffix == ".pdf" else None))
    if not found and url.startswith("http"):
        found.append(("", url, None))
    return [(fuller_text(text, link) if pdf is None else text, link, pdf) for text, link, pdf in found]


def fuller_text(text: str, url: str) -> str:
    """Fetch `url` when `text` is too short or an arXiv abstract page; keep the longer version."""
    full = re.sub(r"^(https?://(?:www\.)?arxiv\.org)/abs/", r"\1/pdf/", url)
    if not url.startswith("http") or (full == url and len(text.split()) >= MIN_WORDS):
        return text
    fetched, failed = fetch_youtube_transcript(url) if is_youtube_url(url) else fetch_url(full)
    return fetched if fetched and not failed and len(fetched.split()) > len(text.split()) else text


def classify(title: str, url: str, text: str) -> dict:
    prompt = CLASSIFY_PROMPT.format(title=title, url=url, head=text[:4000], tail=text[4000:][-1500:])
    proc = run_process(["claude", "-p", "--output-format", "json", "--model", CLASSIFIER_MODEL,
                        "--safe-mode", "--strict-mcp-config", "--tools", "", "--permission-mode", "dontAsk"],
                        cwd=Path('/tmp'), input=prompt, timeout=300)
    out = json.loads(proc.stdout)
    if proc.returncode or out.get('is_error'): raise ValueError('Classifier failed')
    result = re.sub(r'^```(?:json)?\s*|\s*```$', '', out['result'].strip())
    verdict, end = json.JSONDecoder().raw_decode(result)
    if result[end:].strip() or not isinstance(verdict, dict) or type(verdict.get('include')) is not bool or not isinstance(verdict.get('reason'),str) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*-\d{4}', str(verdict.get('slug',''))):
        raise ValueError('Invalid classifier JSON')
    return verdict


def fingerprint(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text).strip().encode()).hexdigest()


def norm_url(url: str) -> str:
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
    u = urlsplit(url.strip())
    host = u.netloc.lower()
    path = u.path.rstrip('/')
    if host in ('doi.org','dx.doi.org'): path = path.lower()
    query = [(k,v) for k,v in parse_qsl(u.query,keep_blank_values=True)
             if not k.lower().startswith('utm_') and k.lower() not in ('fbclid','gclid','mc_cid','mc_eid')]
    return urlunsplit(('https' if u.scheme in ('http','https') else u.scheme.lower(),host,path,urlencode(query),'') )


def unique_slug(base, taken):
    if base not in taken: return base
    n = 1
    while True:
        value, suffix = n, ''
        while value:
            value, digit = divmod(value-1,26); suffix = chr(97+digit)+suffix
        slug = base+suffix
        if slug not in taken: return slug
        n += 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", type=Path, required=True)
    ap.add_argument("--vault", type=Path, default=None)
    args = ap.parse_args()
    vault = args.vault or settings.obsidian_vault_path
    sources_dir = vault / "Attachments" / "wiki-sources"

    linked, seen_urls, seen_texts = set(), set(), set()
    staged = {}
    seen_prefixes = set()
    ingested = {p.stem for p in (vault/"wiki/sources").glob("*.md")}
    for page in (vault / "wiki" / "sources").glob("*.md"):
        fm, _ = split_page(page.read_text(encoding="utf-8"))
        fm = fm or {}
        m = re.search(r"\[\[(.+?)\]\]", str(fm.get("capture") or ""))
        if m:
            linked.add(m.group(1))
        if fm.get("url"):
            seen_urls.add(norm_url(str(fm["url"])))
    for folder in sources_dir.iterdir():
        md = folder / f"{folder.name}.md"
        if md.exists():
            fp = fingerprint(md.read_text(encoding="utf-8", errors="ignore"))
            seen_texts.add(fp)
            seen_prefixes.add(hashlib.sha256(re.sub(r"\W+", "", md.read_text().lower())[:20000].encode()).hexdigest())
            if folder.name not in ingested: staged[fp] = folder.name
    taken = {p.name for p in sources_dir.iterdir()}

    lines = args.batch.read_text(encoding="utf-8").splitlines() if args.batch.exists() else []
    linked |= {line.split("|", 1)[1] for line in lines}
    rejected_file = state_dir(vault) / "rejected.json"
    rejected = json.loads(rejected_file.read_text()) if rejected_file.exists() else {}
    skipped = []
    for note in sorted((vault / "Resources" / "Saved").glob("*.md")):
        if note.stem in linked:
            continue
        docs = [doc for doc in candidate_texts(vault, note) if doc[0]]
        if not docs:
            skipped.append(f"{note.stem}: no saved text and the URL could not be fetched")
            continue
        for text, url, pdf in docs:
            if len(text.split()) < MIN_WORDS:
                skipped.append(f"{note.stem}: text under {MIN_WORDS} words ({url or 'attachment'})")
                continue
            fp = fingerprint(text)
            prefix = hashlib.sha256(re.sub(r"\W+", "", text.lower())[:20000].encode()).hexdigest()
            if prefix in seen_prefixes and fp not in seen_texts:
                print(f"warning: {note.stem} shares a long source prefix but differs in full text; retained as a candidate", flush=True)
            if fp in staged:
                line = f"{staged[fp]}|{note.stem}"
                if line not in lines: lines.append(line)
                print(f"requeued staged source {staged[fp]} <- {note.stem}", flush=True)
                continue
            if fp in seen_texts or (url.startswith("http") and norm_url(url) in seen_urls):
                skipped.append(f"{note.stem}: duplicate of a source already in the wiki or staged ({url})")
                continue
            if fp in rejected:
                skipped.append(f"{note.stem}: turned down earlier ({rejected[fp]})")
                continue
            try:
                verdict = classify(note.stem, url, text)
            except Exception as exc:
                skipped.append(f"{note.stem}: classification failed ({exc})")
                continue
            if not verdict.get("include"):
                skipped.append(f"{note.stem}: not a knowledge source ({verdict.get('reason')})")
                rejected[fp] = verdict["reason"]
                atomic_write(rejected_file, json.dumps(rejected, indent=1, ensure_ascii=False))
                continue
            base = re.sub(r"[^a-z0-9-]", "", str(verdict["slug"]).lower()) or "source"
            slug = unique_slug(base, taken)
            taken.add(slug)
            seen_texts.add(fp)
            seen_prefixes.add(prefix)
            if url.startswith("http"):
                seen_urls.add(norm_url(url))
            dest = sources_dir / slug
            dest.mkdir(parents=True)
            (dest / f"{slug}.md").write_text(text, encoding="utf-8")
            if pdf:
                shutil.copy(pdf, dest / f"{slug}.pdf")
            lines.append(f"{slug}|{note.stem}")
            print(f"staged {slug} <- {note.stem}", flush=True)

    args.batch.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    print(f"\n{len(lines)} source(s) waiting in {args.batch}")
    print(f"{len(skipped)} skipped:")
    for s in skipped:
        print(f"- {s}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
