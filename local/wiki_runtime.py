"""Shared locks, retained runs, process supervision and crash-safe publication."""
from __future__ import annotations
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tarfile
import time
import uuid
from pathlib import Path

STATE_ROOT = Path.home() / '.local/state/my-wiki'


def state_dir(vault: Path) -> Path:
    root = STATE_ROOT / hashlib.sha256(str(vault.resolve()).encode()).hexdigest()[:16]
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


@contextlib.contextmanager
def lock(vault: Path, name: str, *, shared=False, blocking=True):
    path = state_dir(vault) / f'{name}.lock'
    with path.open('a') as fd:
        operation = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fd, operation | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


def atomic_write(path: Path, text: str, mode: int | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp-' + uuid.uuid4().hex)
    with temp.open('w', encoding='utf-8') as fd:
        fd.write(text); fd.flush(); os.fsync(fd.fileno())
    if mode is not None:
        temp.chmod(mode)
    os.replace(temp, path)
    fsync_dir(path.parent)


def fsync_dir(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def backup_wiki(vault: Path) -> Path:
    path = Path('/tmp') / f'wiki-backup-{dt.datetime.now():%Y%m%dT%H%M%S%f}.tgz'
    with tarfile.open(path, 'w:gz') as tar: tar.add(vault / 'wiki', arcname='wiki')
    path.chmod(0o600)
    return path


def snapshot(vault: Path) -> dict[str, str]:
    return {p.relative_to(vault).as_posix(): p.read_text(encoding='utf-8')
            for p in (vault / 'wiki').rglob('*.md')}


def digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def recover(vault: Path):
    """Caller holds publish.lock exclusively. Roll prepared writes forward, never guess."""
    journal = state_dir(vault) / 'journal.json'
    if not journal.exists(): return
    info = json.loads(journal.read_text())
    entries = info['files']
    for item in entries:
        rel = Path(item['dest'])
        if rel.is_absolute() or '..' in rel.parts or rel.parts[0] != 'wiki':
            raise RuntimeError('Unsafe publication journal path')
        dest, temp = vault / rel, Path(item['temp'])
        if temp.parent.resolve() != dest.parent.resolve() or not temp.name.startswith(dest.name + '.tmp-'):
            raise RuntimeError('Unsafe publication journal temporary path')
    if info['state'] == 'prepared':
        # Validate every entry first; already replaced entries are valid too.
        for item in entries:
            dest, temp = vault / item['dest'], Path(item['temp'])
            if digest(dest) == item['new']: continue
            if digest(dest) != item['previous'] or digest(temp) != item['new']:
                raise RuntimeError('Publication recovery conflict; retained journal requires repair')
        for item in entries:
            dest, temp = vault / item['dest'], Path(item['temp'])
            if digest(dest) != item['new']:
                os.replace(temp, dest); fsync_dir(dest.parent)
            dest.chmod(item['mode'])
    for item in entries: Path(item['temp']).unlink(missing_ok=True)
    journal.unlink(); fsync_dir(journal.parent)


def publish(vault: Path, before: dict[str, str], writes: dict[str, str], modes: dict[str, int] | None = None):
    """Caller holds job.lock; publish.lock protects the comparison and all replacements."""
    modes = modes or {}
    with lock(vault, 'publish'):
        recover(vault)
        if snapshot(vault) != before:
            raise RuntimeError('Wiki changed during run; retained result is available, live wiki untouched')
        if not writes: return
        backup_wiki(vault)
        run_id = uuid.uuid4().hex
        entries = []
        for rel, text in writes.items():
            path = Path(rel)
            if path.is_absolute() or '..' in path.parts or path.parts[0] != 'wiki':
                raise ValueError('Publication outside wiki is prohibited')
            dest = vault / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            temp = dest.with_name(dest.name + '.tmp-' + run_id)
            entries.append(dict(dest=rel, temp=str(temp), previous=digest(dest),
                                new=hashlib.sha256(text.encode()).hexdigest(),
                                mode=modes.get(rel, dest.stat().st_mode & 0o777 if dest.exists() else 0o644)))
        journal = state_dir(vault) / 'journal.json'
        atomic_write(journal, json.dumps(dict(state='preparing', files=entries)))
        for item in entries:
            temp = Path(item['temp'])
            with temp.open('w', encoding='utf-8') as fd:
                fd.write(writes[item['dest']]); fd.flush(); os.fsync(fd.fileno())
            temp.chmod(item['mode']); fsync_dir(temp.parent)
        atomic_write(journal, json.dumps(dict(state='prepared', files=entries)))
        recover(vault)


class Run:
    def __init__(self, vault: Path, kind: str, metadata: dict | None = None, resume: str | None = None):
        self.vault = vault
        runs = state_dir(vault) / 'runs'; runs.mkdir(exist_ok=True, mode=0o700)
        if resume:
            if not re.fullmatch(r'[a-f0-9]{32}', resume): raise ValueError('Invalid run id')
            self.path = runs / resume
            self.info = json.loads((self.path / 'run.json').read_text())
            if self.info['kind'] != kind: raise ValueError('Wrong run type')
            self.before = json.loads((self.path / 'base.json').read_text())
        else:
            self.path = runs / uuid.uuid4().hex; self.path.mkdir(mode=0o700)
            self.before = snapshot(vault)
            self.info = dict(kind=kind, metadata=metadata or {}, state='created', created=time.time())
            atomic_write(self.path / 'base.json', json.dumps(self.before))
            self.stage.mkdir()
            for name in ('sources','concepts','questions','judgements'):
                (self.stage/'wiki'/name).mkdir(parents=True)
            for rel, text in self.before.items():
                if '/questions/archive/' in rel or '/log-archive/' in rel: continue
                atomic_write(self.stage / rel, '# Wiki log\n' if rel == 'wiki/log.md' else text)
            for name in ('Attachments', 'Resources', 'Reflections'):
                (self.stage / name).symlink_to(vault / name, target_is_directory=True)
            self.save()
        # Never prune an unfinished run: its expensive results may need recovery.
        completed = sorted((p for p in runs.iterdir() if (p / 'run.json').exists() and
                            json.loads((p / 'run.json').read_text()).get('state') == 'published'),
                           key=lambda p: p.stat().st_mtime, reverse=True)
        for p in completed:
            if p not in completed[:20] or time.time() - p.stat().st_mtime > 30*86400:
                shutil.rmtree(p)

    @property
    def stage(self): return self.path / 'stage'
    @property
    def id(self): return self.path.name
    def save(self): atomic_write(self.path / 'run.json', json.dumps(self.info))
    def restore_history(self):
        for rel, text in self.before.items():
            if '/questions/archive/' in rel or '/log-archive/' in rel:
                atomic_write(self.stage / rel, text)
        atomic_write(self.stage / 'wiki/log.md', self.before.get('wiki/log.md', '# Wiki log\n'))
    def publish(self):
        ready = json.loads((self.path / 'publication.json').read_text())
        publish(self.vault, self.before, ready['writes'], ready.get('modes'))
        self.info['state'] = 'published'; self.save()
    def prepare(self, modes: dict | None = None):
        after = snapshot(self.stage)
        if set(self.before) - set(after): raise ValueError('Deleting wiki files is prohibited')
        writes = {p:t for p,t in after.items() if t != self.before.get(p)}
        atomic_write(self.path / 'publication.json', json.dumps(dict(writes=writes, modes=modes or {})))
        self.info['state'] = 'ready'; self.save()


def clean_environment() -> dict:
    names = ('HOME','PATH','LANG','LC_ALL','TERM','XDG_CACHE_HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','XDG_STATE_HOME')
    env = {k:os.environ[k] for k in names if k in os.environ}
    env['PATH'] = str(Path.home() / '.local/bin') + ':' + env.get('PATH', '/usr/local/bin:/usr/bin:/bin')
    return env


def run_process(command: list[str], *, cwd: Path, timeout: int, input: str | None = None,
                stdout=None, stderr=None, env: dict | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.Popen(command, cwd=cwd, env=env or clean_environment(),
                            stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                            stdout=stdout if stdout is not None else subprocess.PIPE,
                            stderr=stderr if stderr is not None else subprocess.PIPE,
                            text=True, start_new_session=True)
    try:
        out, err = proc.communicate(input, timeout=timeout)
        return subprocess.CompletedProcess(command, proc.returncode, out, err)
    finally:
        # Kill descendants on failure AND success (the CLI might have left helpers running).
        try: os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError: pass
        if proc.poll() is None:
            try: proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try: os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                proc.wait()
        else:
            # Already exited parent does not imply that its descendants exited.
            try: os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError: pass
        for stream in (proc.stdin,proc.stdout,proc.stderr):
            if stream is not None: stream.close()


def sandbox_available() -> bool:
    if not shutil.which('bwrap'): return False
    result = subprocess.run(['bwrap','--ro-bind','/','/','--unshare-user','--unshare-pid',
                             '--proc','/proc','--dev','/dev','/usr/bin/true'], capture_output=True, timeout=10)
    return result.returncode == 0


def sandbox_command(command: list[str], stage: Path, vault: Path) -> list[str]:
    """Hide the account home; expose only context, stage and necessary Claude state."""
    home = Path.home()
    args = ['bwrap','--die-with-parent','--unshare-user','--unshare-pid','--ro-bind','/','/',
            '--tmpfs','/home','--tmpfs','/tmp','--proc','/proc','--dev','/dev',
            '--dir', str(home), '--bind',str(stage),str(stage)]
    if Path('/run/user').exists(): args += ['--tmpfs','/run/user']
    for name in ('CLAUDE.md','AGENTS.md'):
        source=stage/'wiki'/name
        if source.exists(): args += ['--ro-bind',str(source),str(source)]
    for name in ('Attachments','Resources','Reflections'):
        source = (vault / name).resolve()
        if source.exists(): args += ['--ro-bind',str(source),str(source)]
    for name in ('.claude',):
        source=home / name
        if source.exists(): args += ['--bind',str(source),str(source)]
    # This file holds CLI account/preferences; it must be available for plan login.
    source=home / '.claude.json'
    if source.exists(): args += ['--ro-bind',str(source),str(source)]
    executable=Path(shutil.which(command[0]) or command[0]).resolve()
    if str(executable).startswith(str(home)):
        args += ['--ro-bind',str(executable),str(executable)]
        command=[str(executable),*command[1:]]
    args += ['--chdir',str(stage),*command]
    return args


def tree_stamp(path: Path):
    return sorted((str(p.relative_to(path)),p.stat().st_size,p.stat().st_mtime_ns)
                  for p in path.rglob('*') if p.is_file()) if path.exists() else []


def claude_run(stage: Path, model: str, prompt: str, timeout: int, *, writer=True, vault: Path | None = None):
    vault = vault or stage
    settings = {'permissions':{'deny':[
        f'Read(//{str(Path.home()).lstrip("/")}/{name}/**)' for name in
        ('.ssh','.config','.codex','.claude','.aws','obsidian-bridge')
    ] + [f'Read(//{str(Path.home()).lstrip("/")}/.claude.json)', 'Read(//**/.env*)']}}
    tools='Read,Glob,Grep,Write,Edit' if writer else ''
    allowed=f'Read,Glob,Grep,Edit(/{stage.as_posix()}/wiki/**)' if writer else ''
    command=['claude','-p','--output-format','json','--model',model,'--safe-mode',
             '--strict-mcp-config','--no-chrome','--disable-slash-commands',
             '--permission-mode','dontAsk','--permission-prompts','none',
             '--settings',json.dumps(settings),'--tools',tools]
    if writer:
        command += ['--allowedTools',allowed]
        for name in ('Attachments','Resources','Reflections'):
            if (vault/name).exists(): command += ['--add-dir',str((vault/name).resolve())]
    for name in ('CLAUDE.md','AGENTS.md'):
        if writer: settings['permissions']['deny'].append(f'Edit(/{stage.as_posix()}/wiki/{name})')
    # Re-serialise after the immutable schema denies are added.
    command[command.index('--settings')+1]=json.dumps(settings)
    use_sandbox=sandbox_available()
    if use_sandbox: command=sandbox_command(command,stage,vault)
    stamps={n:tree_stamp(vault/n) for n in ('Attachments/wiki-sources','Reflections','Resources/Saved')}
    result=run_process(command,cwd=stage,timeout=timeout,input=prompt)
    for name,before in stamps.items():
        if tree_stamp(vault/name)!=before:
            if name=='Resources/Saved': print('warning: capture notes changed concurrently',flush=True)
            else: raise RuntimeError(f'Protected context changed during writer run: {name}')
    return result
