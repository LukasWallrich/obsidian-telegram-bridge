"""Deterministic body identity and constrained navigation exclusions."""
import hashlib
import re
from wiki_lint import split_page

LINK_LINE = re.compile(r'^\s*- \[\[[^\]\n]+\]\]\s*$')
NOTICE = re.compile(r'\A\n?> \[!info\] Superseded answer\n> Archived on \d{4}-\d{2}-\d{2}\. Read the current answer: \[\[[a-z0-9-]+\]\]\.\n')

def canonical_body(text):
    fm, body = split_page(text.replace('\r\n', '\n'))
    if (fm or {}).get('status') == 'superseded': body = NOTICE.sub('', body)
    lines = body.splitlines(keepends=True)
    out, problems, i = [], [], 0
    while i < len(lines):
        if lines[i].strip() in ('## Cited by', '## Earlier versions'):
            heading = lines[i].strip()[3:]; end = i + 1
            while end < len(lines) and not re.match(r'^#{1,2} ', lines[end]): end += 1
            section = lines[i+1:end]
            if all(not line.strip() or LINK_LINE.fullmatch(line.rstrip('\n')) for line in section):
                i = end; continue
            problems.append(f'{heading} contains prose; only wikilink bullets are permitted')
        out.append(lines[i]); i += 1
    return ''.join(out).rstrip(), problems

def body_hash(text):
    return hashlib.sha256(canonical_body(text)[0].encode()).hexdigest()

def hash_matches(text):
    fm, _ = split_page(text)
    checked = (fm or {}).get('checked')
    return isinstance(checked, dict) and checked.get('body_sha256') == body_hash(text)

def safe_line(text):
    return ' '.join(str(text).split()).replace('<', '&lt;').replace('>', '&gt;')
