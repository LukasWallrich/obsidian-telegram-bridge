"""Mechanical lint for the vault wiki (see wiki/CLAUDE.md, section 5).

Costs no model calls. Prints one line per issue and exits non-zero if any.

    .venv/bin/python local/wiki_lint.py [--vault PATH]
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

CONTENT_DIRS = ("sources", "concepts", "questions", "judgements")
REQUIRED = ("type", "title", "description", "created", "updated", "sources", "generated", "checked")
SOURCE_REQUIRED = ("kind", "url", "read")
FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")


def split_page(text: str) -> tuple[dict | None, str]:
    m = FRONTMATTER_RE.match(text)
    if not m:
        return None, text
    try:
        fm = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return None, text[m.end():]
    if isinstance(fm, dict) and fm.get("read") is False: fm["read"] = "no"  # YAML 1.1 parses bare no as false
    return (fm if isinstance(fm, dict) else None), text[m.end():]


def strip_section(body: str, heading: str) -> str:
    """Drop a `## heading` section (up to the next heading of the same or higher level)."""
    out, skipping = [], False
    for line in body.splitlines():
        h = HEADING_RE.match(line)
        if h and len(h.group(1)) <= 2:
            skipping = h.group(2).strip().lower() == heading.lower()
        if not skipping:
            out.append(line)
    return "\n".join(out)


def empty_headings(body: str) -> list[str]:
    lines = [l for l in body.splitlines()]
    bad = []
    for i, line in enumerate(lines):
        h = HEADING_RE.match(line)
        if not h:
            continue
        level = len(h.group(1))
        for nxt in lines[i + 1:]:
            if not nxt.strip():
                continue
            n = HEADING_RE.match(nxt)
            if n and len(n.group(1)) <= level:
                bad.append(h.group(2).strip())
            break
        else:
            bad.append(h.group(2).strip())
    return bad


def repair_frontmatter(vault: Path) -> list[str]:
    """Quote title/description values whose colons break the YAML; the commonest writer slip."""
    repaired = []
    for page in sorted((vault / "wiki").rglob("*.md")):
        text = page.read_text(encoding="utf-8")
        m = FRONTMATTER_RE.match(text)
        if not m:
            continue
        try:
            yaml.safe_load(m.group(1))
            continue
        except yaml.YAMLError:
            pass

        def quote(line: re.Match) -> str:
            value = line.group(2).strip()
            if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]  # re-quote: inner quotes are what broke it
            return f'{line.group(1)}"{value.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"'

        fixed = re.sub(r"^((?:title|description):\s*)(.+)$", quote, m.group(1), flags=re.MULTILINE)
        try:
            yaml.safe_load(fixed)
        except yaml.YAMLError:
            continue
        page.write_text(f"---\n{fixed}\n---\n" + text[m.end():], encoding="utf-8")
        repaired.append(page.relative_to(vault).as_posix())
    return repaired


def clear_provisional(vault: Path) -> list[str]:
    """Drop `provisional: true` from concept pages that now cite two or more sources."""
    cleared = []
    for page in sorted((vault / "wiki" / "concepts").glob("*.md")):
        text = page.read_text(encoding="utf-8")
        fm, _ = split_page(text)
        if fm and fm.get("provisional") and len(fm.get("sources") or []) >= 2:
            m = FRONTMATTER_RE.match(text)
            head = re.sub(r"^provisional:.*\n?", "", m.group(0), count=1, flags=re.MULTILINE)
            page.write_text(head + text[m.end():], encoding="utf-8")
            cleared.append(page.relative_to(vault).as_posix())
    return cleared


def lint(vault: Path) -> list[str]:
    from wiki_integrity import canonical_body, hash_matches
    wiki = vault / "wiki"
    issues: list[str] = []
    vault_names = {p.stem for p in vault.rglob("*.md") if ".trash" not in p.parts}
    # Path.rglob does not descend into nested symlinks in a staged query vault.
    for context_dir in ("Resources", "Reflections", "Attachments"):
        vault_names |= {p.stem for p in (vault / context_dir).rglob("*.md") if ".trash" not in p.parts}
    source_slugs = {p.stem for p in (wiki / "sources").glob("*.md")}
    source_folders = {p.name for p in (vault / "Attachments" / "wiki-sources").glob("*") if p.is_dir()}
    index_text = (wiki / "index.md").read_text(encoding="utf-8") if (wiki / "index.md").exists() else ""
    index_links = set(WIKILINK_RE.findall(index_text))
    inbound_from_concepts: set[str] = set()

    pages = [p for d in CONTENT_DIRS for p in sorted((wiki / d).rglob("*.md"))]
    for page in pages:
        rel = page.relative_to(vault).as_posix()
        fm, body = split_page(page.read_text(encoding="utf-8"))
        if fm is None:
            issues.append(f"{rel}: missing or malformed frontmatter")
            continue
        for problem in canonical_body(page.read_text())[1]:
            issues.append(f"{rel}: {problem}")
        checked = fm.get("checked")
        if isinstance(checked, dict) and not hash_matches(page.read_text()):
            issues.append(f"{rel}: body changed since check or missing body hash")
        if fm.get("type") == "source" and fm.get("read") not in ("no", "skimmed", "full"):
            issues.append(f"{rel}: invalid read status")
        missing = [k for k in REQUIRED if k not in fm]
        if fm.get("type") == "source":
            missing += [k for k in SOURCE_REQUIRED if k not in fm]
        if missing:
            issues.append(f"{rel}: frontmatter lacks {', '.join(missing)}")
        archived = page.parent == wiki / "questions" / "archive"
        if archived and (not all(k in fm for k in ("question", "archived_at", "superseded_by")) or fm.get("status") != "superseded" or not (wiki / "questions" / f"{fm.get('superseded_by')}.md").is_file()):
            issues.append(f"{rel}: invalid archive status or current answer")
        if fm.get("status") == "superseded" and not archived: issues.append(f"{rel}: superseded status outside archive")
        if archived:
            expected = f"> Archived on {str(fm.get('archived_at',''))[:10]}. Read the current answer: [[{fm.get('superseded_by')}]]."
            if expected not in body: issues.append(f"{rel}: archive notice does not match metadata")
        if not archived and page.stem not in index_links:
            issues.append(f"{rel}: not listed in index.md")
        for target in set(WIKILINK_RE.findall(body)):
            if target.strip() not in vault_names:
                issues.append(f"{rel}: wikilink [[{target}]] does not resolve")
        for h in empty_headings(body):
            issues.append(f"{rel}: empty heading '{h}'")

        if len(str(fm.get("description", "")).split()) > 40:
            issues.append(f"{rel}: description longer than 40 words")
        if fm.get("provisional") and len(fm.get("sources") or []) >= 2:
            issues.append(f"{rel}: provisional but cites {len(fm['sources'])} sources")

        cited = {t.strip() for t in WIKILINK_RE.findall(strip_section(body, "Cited by"))} & source_slugs
        if fm.get("type") == "concept":
            inbound_from_concepts |= cited
        if fm.get("type") == "source":
            if page.stem not in source_folders:
                issues.append(f"{rel}: no folder Attachments/wiki-sources/{page.stem}/")
            continue
        declared = set(fm.get("sources") or [])
        if declared - cited:
            issues.append(f"{rel}: sources: lists {sorted(declared - cited)} but never cites them")
        if cited - declared:
            issues.append(f"{rel}: cites {sorted(cited - declared)} missing from sources:")

    for slug in sorted(source_slugs - inbound_from_concepts):
        issues.append(f"wiki/sources/{slug}.md: orphan, no concept page cites it")
    page_stems = {p.stem for p in pages}
    for target in sorted(index_links - page_stems):
        issues.append(f"wiki/index.md: lists [[{target}]] which does not exist")
    log = (wiki / "log.md").read_text(encoding="utf-8") if (wiki / "log.md").exists() else ""
    for line in log.splitlines():
        if line.startswith("## ") and not re.match(r"^## \[\d{4}-\d{2}-\d{2}\] (ingest|check|query|lint) \| .+", line):
            issues.append(f"wiki/log.md: malformed entry heading '{line}'")
    import hashlib
    for page in (wiki / "log-archive").glob("*.md"):
        fm, body = split_page(page.read_text())
        if not fm or fm.get("type") != "log-archive" or fm.get("entries_sha256") != hashlib.sha256(body.encode()).hexdigest():
            issues.append(f"{page.relative_to(vault)}: invalid operational log archive hash")
        for line in body.splitlines():
            if line.startswith('## ') and not re.match(r'^## \[\d{4}-\d{2}-\d{2}\] (ingest|check|query|lint) \| .+',line):
                issues.append(f"{page.relative_to(vault)}: malformed archived entry heading")
    return issues


def metrics(vault):
    warnings = []
    for p in (vault / "wiki/concepts").glob("*.md"):
        n = len(split_page(p.read_text())[1].split())
        if n >= 2300: warnings.append(f"{p.stem}: {n} words; split at next relevant ingest (limit 2500)")
    n = len((vault / "wiki/index.md").read_text().split())
    if n >= 15000: warnings.append(f"index: {n} words; review map size")
    return warnings


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vault", type=Path)
    args = ap.parse_args()
    vault = args.vault
    if vault is None:
        from config import settings
        vault = settings.obsidian_vault_path
    issues = lint(vault)
    for i in issues:
        print(i)
    for warning in metrics(vault): print("warning: " + warning)
    print(f"{len(issues)} lint issue(s)")
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
