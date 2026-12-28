"""One-time hash baseline and deterministic monthly operational-log rotation. No models."""
import datetime as dt
import hashlib
import re
from pathlib import Path
import yaml
from wiki_runtime import Run, lock, recover, atomic_write
from wiki_integrity import body_hash
from wiki_lint import split_page
from wiki_query import with_metadata
from wiki_ingest import prepend_log


def baseline(stage):
    n=0
    for p in (stage/'wiki').rglob('*.md'):
        text=p.read_text(); fm,_=split_page(text)
        checked=(fm or {}).get('checked')
        if not isinstance(checked,dict) or checked.get('body_sha256'): continue
        checked=dict(checked,body_sha256=body_hash(text),hash_basis='legacy-baseline-2026-10-02')
        atomic_write(p,with_metadata(text,checked=checked));n+=1
    return n


def rotate(stage, today=None):
    today=today or dt.date.today()
    log=stage/'wiki/log.md'; text=log.read_text()
    matches=list(re.finditer(r'^## \[(\d{4}-\d{2}-\d{2})\] (?:ingest|check|query|lint) \| .+$',text,re.M))
    groups={}; current=[]
    for i,m in enumerate(matches):
        block=text[m.start():matches[i+1].start() if i+1<len(matches) else len(text)]
        period=m[1][:7]
        if period<today.strftime('%Y-%m'): groups.setdefault(period,[]).append(block)
        else: current.append(block)
    modes={}
    for period,blocks in groups.items():
        p=stage/f'wiki/log-archive/log-{period}.md'
        body=''.join(blocks)
        if p.exists(): body+=split_page(p.read_text())[1]
        fm=dict(type='log-archive',title=f'Wiki log {period}',period=period,entries_sha256=hashlib.sha256(body.encode()).hexdigest())
        atomic_write(p,'---\n'+yaml.safe_dump(fm,sort_keys=False)+'---\n'+body)
        modes[p.relative_to(stage).as_posix()]=0o444
    if groups:
        archives=sorted((stage/'wiki/log-archive').glob('*.md'),reverse=True)
        links='\n'.join(f'- [[{p.stem}|Operational log {p.stem.removeprefix("log-")}]]' for p in archives)
        atomic_write(log,'# Wiki log\n\n'+links+'\n\n'+''.join(current))
    return modes


def main():
    vault=Path.home()/'obsidian_rag'
    with lock(vault,'job'):
        with lock(vault,'publish'): recover(vault)
        run=Run(vault,'maintenance');run.restore_history()
        n=baseline(run.stage)
        prepend_log(run.stage,f'## [{dt.date.today()}] lint | body-hash baseline\n\nRecorded body hashes on {n} legacy checked pages. This attests unchanged text since this baseline, not that these precise historical bodies were checked. No model recheck.\n')
        modes=rotate(run.stage)
        for p in (run.stage/'wiki/questions/archive').glob('*.md'):modes[p.relative_to(run.stage).as_posix()]=0o444
        run.prepare(modes);run.publish();print(f'Baselined {n} pages; rotated {len(modes)} read-only files')

if __name__=='__main__':main()
