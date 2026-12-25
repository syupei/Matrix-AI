#!/usr/bin/env python3
"""Reference macOS write boundary. Kernel policy applies to every descendant/tool.

Tracked runs may write their receipt channels and an isolated temporary cache.
Standalone boundary diagnostics use the instance workspace. Other operating
systems need an equivalent runner and conformance evidence.
"""
import argparse
from contextlib import contextmanager, ExitStack, suppress
import errno
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import uuid
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata


RUNNER_PERMISSION = '待接入：运行器无权访问工作区或已登记的宿主程序'


@contextmanager
def runner_permissions():
    try:
        yield
    except PermissionError as error:
        raise PermissionError(RUNNER_PERMISSION) from error


def directory_status(path):
    """Return lstat for a real directory, or None if the entry is absent."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError('workspace links rejected: real directory required')
    return info


def ensure_directory(path):
    if directory_status(path) is None:
        path.mkdir(parents=True, exist_ok=True)
        directory_status(path)
    return path


def instance_directory(root, iid):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', iid):
        raise ValueError('simple instance id required')
    path = root
    for name in ('management', 'instances', iid):
        path = ensure_directory(path / name)
    if not path.resolve(strict=True).is_relative_to(root):
        raise ValueError('workspace escapes project')
    return path


def clear_finished_group(record):
    """Under the instance lock, discard a record only for a known dead group."""
    try:
        fd = os.open(record, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return True
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 512:
            return False
        try:
            data = json.loads(os.read(fd, 512))
        except ValueError:
            return False
    finally:
        os.close(fd)
    if not isinstance(data, dict) or any(type(data.get(key)) is not int or data[key] <= 0
                                         for key in ('pgid', 'started_at_ns')):
        return False
    try:
        os.killpg(data['pgid'], 0)
    except ProcessLookupError:
        record.unlink()
        return True
    except (PermissionError, OverflowError):
        pass  # Unknown liveness must preserve the workspace too.
    return False


def only_dead_members(pgid):
    """Whether the process table shows this group with nothing but exited members. Any doubt is False."""
    try:
        listing = subprocess.run(['/bin/ps', '-A', '-o', 'pid=,pgid=,stat='], stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=2)
        rows = [re.fullmatch(r' *(\d+) +(\d+) +([A-Z?][^ ]*) *', line, re.ASCII) for line in listing.stdout.splitlines()]
        table = {int(row[1]): (int(row[2]), row[3]) for row in rows}
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return False
    if listing.returncode or listing.stderr or len(table) != len(rows):
        return False
    group, state = table.get(os.getpid(), (None, 'Z'))
    if group != os.getpgrp() or state[0] in 'Z?':
        return False  # A table without this very process, running, is incomplete.
    members = [state for group, state in table.values() if group == pgid]
    return bool(members) and all(re.fullmatch(r'Z[+<NLs]*', state) for state in members)


def group_ended(pgid):
    """After EPERM from a kill: has the group in fact ended?

    macOS answers EPERM for a group whose members have all exited but are not
    yet collected. EPERM alone proves nothing, so require the group to vanish
    or the process table to show only exited members. This check only probes and
    sends no signal of its own. Takes at most about five seconds.
    """
    if sys.platform != 'darwin':
        return False  # Elsewhere EPERM means a live member of another user.
    end = time.monotonic() + 3
    for _ in range(20):
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            if only_dead_members(pgid):
                return True
        if time.monotonic() >= end:
            break
        time.sleep(0.05)
    return False


@contextmanager
def instance_lock(root, iid):
    import fcntl

    path = instance_directory(root, iid) / '.runner.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('invalid instance lock file')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('instance busy') from error
        record = path.with_name('.runner-process.json')
        if not clear_finished_group(record):
            raise ValueError(f'instance busy: verify the previous host group has exited before removing {record}')
        try:
            yield record
        finally:
            clear_finished_group(record)
    finally:
        # Keep the directory entry so all contenders lock the same inode.
        os.close(fd)


@contextmanager
def directory(workspace, path, create=False):
    # management/instances/<iid>/workspace, relative to the resolved project root.
    root = workspace.parents[3]
    with ExitStack() as stack:
        fd = None
        try:
            for depth, name in enumerate((root, *path.relative_to(root).parts)):
                if name == '..':
                    raise ValueError('workspace links rejected')
                if create and (depth > 4 or depth == 4 and path == workspace):
                    with suppress(FileExistsError):
                        os.mkdir(name, dir_fd=fd)
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                stack.callback(os.close, fd)
                if not stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise ValueError('workspace links rejected')
        except OSError as error:
            if error.errno not in (errno.ELOOP, errno.ENOTDIR):
                raise
            raise ValueError('workspace links rejected') from error
        yield fd


def check_candidate(workspace, path):
    path.relative_to(workspace / 'public')
    with directory(workspace, path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('invalid candidate')
            digest = hashlib.sha256()
            while chunk := os.read(fd, 1024 * 1024):
                digest.update(chunk)
            return digest.hexdigest()
        finally:
            os.close(fd)


def walk_error(error):
    raise error


def walk_workspace(workspace):
    with directory(workspace, workspace) as fd:
        for parent, dirs, files, here in os.fwalk('.', dir_fd=fd, follow_symlinks=False, onerror=walk_error):
            links = {n for n in dirs if stat.S_ISLNK(os.lstat(n, dir_fd=here).st_mode)}
            if links:
                dirs[:] = [n for n in dirs if n not in links]
                files.extend(links)
            yield parent, dirs, files, here


def safe_workspace(root, iid, *, fresh_state=False):
    if type(fresh_state) is not bool:
        raise ValueError('invalid state configuration')
    if not ({os.open, os.mkdir, os.rename, os.stat, os.unlink, os.rmdir} <= getattr(os, 'supports_dir_fd', set())
            and {os.scandir, os.listdir} <= getattr(os, 'supports_fd', set()) and hasattr(os, 'fwalk')):
        raise ValueError('reference write isolation unsupported on this system')
    root = root.resolve()
    path = instance_directory(root, iid) / 'workspace'
    with directory(path, path, create=True):
        pass
    if not path.resolve(strict=True).is_relative_to(root):
        raise ValueError('workspace escapes project')
    private = path / 'private'
    directory_status(private)
    state = directory_status(private / 'runner-state')

    # Only links strictly inside the real state directory can be discarded.
    disposable = None
    for parent, dirs, files, fd in walk_workspace(path):
        if state and os.path.samestat(os.fstat(fd), state):
            disposable = Path(parent)
        in_state = fresh_state and disposable and Path(parent).is_relative_to(disposable)
        for name in dirs + files:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (stat.S_ISLNK(info.st_mode) and not in_state or
                    stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
                raise ValueError('workspace links rejected')
    for name in ('private', 'public'):
        with directory(path, path / name, create=True):
            pass
    return path


def _unsupported(text):
    return any(c in '"\\' or unicodedata.category(c) in {'Cc', 'Cf', 'Zl', 'Zp'} for c in text)


def path_pattern(text):
    """Spell a path as a regex Python always reads; policy() refuses any spelling sandbox-exec cannot take."""
    return ''.join(c if not c.isascii() or c.isalnum() or c in '/_-' else
                   re.escape(c) if c in '^[\\' or ord(c) < 32 or ord(c) == 127 else '[' + c + ']' for c in text)


def _sb(text):
    if _unsupported(str(text)):
        raise ValueError('path contains a character write isolation does not support: ' + repr(str(text)))
    return json.dumps(str(text), ensure_ascii=False)


def run_channels(workspace, rid, *, write_request=False):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', rid):
        raise ValueError('invalid run id for writable channels')
    public = workspace / 'public'
    literal = [public / (rid + suffix) for suffix in ('-received.json', '-handoff.json')]
    if write_request:
        literal.append(public / (rid + '-write.json'))
    review = path_pattern(str(public / (rid + '-review'))) + '(-[-A-Za-z0-9_.]+)?[.](md|json|txt)'
    return literal, review


def policy(workspace, rid=None, cache=None, write_request=False, review=False):
    if platform.system() != 'Darwin' or not Path('/usr/bin/sandbox-exec').exists():
        raise ValueError('reference write isolation unsupported on this system')
    if rid is None:
        allowed = '(subpath ' + _sb(workspace) + ')'
    else:
        paths, pattern = run_channels(workspace, rid, write_request=write_request)
        if review and '\\' in pattern:  # only a pattern that is written into the policy must be spellable
            raise ValueError('path contains a character write isolation does not support: ' + repr(str(workspace)))
        allowed = ' '.join(['(subpath ' + _sb(cache) + ')',
                            *('(literal ' + _sb(path) + ')' for path in paths),
                            *(['(regex #' + _sb('^' + pattern + '$') + ')'] if review else [])])
    return ('(version 1)\n(allow default)\n(deny file-write*)\n'
            '(allow file-write* ' + allowed + ')\n'
            '(allow file-write-data (literal "/dev/null") (literal "/dev/tty"))\n'
            '(deny file-link)\n')


def reject_state_links(path, state):
    """Check each component before it is followed, including indirect host aliases."""
    if state is None:
        return
    current = Path(path.anchor)
    pending = list(reversed(path.parts[1:]))
    hops = 0
    while pending:
        part = pending.pop()
        if part == '..':
            current = current.parent
            continue
        entry = current / part
        try:
            info = entry.lstat()
        except (FileNotFoundError, NotADirectoryError):
            # Preserve later .. components; the caller checks actual existence.
            current = entry
            continue
        if not stat.S_ISLNK(info.st_mode):
            current = entry
            continue
        if any(os.path.samestat(parent.stat(), state) for parent in (current, *current.parents)):
            raise ValueError('runner path uses a disposable state link')
        hops += 1
        if hops > 40:
            raise ValueError('too many links in runner path')
        target = entry.readlink()
        if target.is_absolute():
            current = Path(target.anchor)
            pending.extend(reversed(target.parts[1:]))
        else:
            pending.extend(reversed(target.parts))


def runner_executable(name, cwd, unset, state):
    if os.path.dirname(name):
        # Path would strip a trailing slash or '/.' before the kernel sees it.
        candidate = os.path.join(cwd, name)
        reject_state_links(Path(candidate), state)
        os.stat(candidate)
        return shutil.which(candidate)
    path = os.defpath if 'PATH' in unset else os.environ.get('PATH', os.defpath)
    # Subprocess searches relative PATH entries from the child's working directory.
    for directory in path.split(os.pathsep):
        candidate = cwd / directory / name
        reject_state_links(candidate, state)
        executable = shutil.which(str(candidate))
        if executable:
            return executable
    return None


def executable_snapshot(name, cwd, unset, state):
    path = runner_executable(name, cwd, unset, state)
    if path is None:
        return None

    def identity(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode):
            return None
        stamp = identity(info)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except PermissionError:
            # Some registered programs are executable but not readable.
            return path, stamp, None
        with os.fdopen(fd, 'rb') as stream:
            if identity(os.fstat(fd)) != stamp:
                raise ValueError('runner executable changed')
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        if identity(os.stat(path)) != stamp:
            raise ValueError('runner executable changed')
    except (FileNotFoundError, NotADirectoryError):
        return None
    return path, stamp, digest.digest()


def command_template(root, workspace, argv, template, model=None, effort=None):
    """Expand only trusted controller configuration; no shell or task-supplied argv."""
    cfg = template or {}
    args = cfg.get('argv', argv)
    if not isinstance(args, list) or not args or not all(isinstance(x, str) for x in args) or not args[0]:
        raise ValueError('registered runner argv required')
    values = {'project': str(root), 'workspace': str(workspace), 'instance': workspace.parent.name,
              'state': str(workspace / 'private/runner-state'), 'log': str(workspace / 'private/runner-log'),
              'model': model, 'effort': effort}
    def expand(text):
        if not isinstance(text, str):
            raise ValueError('template values must be strings')
        def replace(match):
            key = match[1]
            if key not in values or not isinstance(values[key], str) or not values[key]:
                raise ValueError('missing or unknown template value: ' + key)
            return values[key]
        return re.sub(r'\{([A-Za-z_][A-Za-z0-9_]*)\}', replace, text)
    cwd = Path(expand(cfg.get('cwd', '{project}')))
    if not cwd.is_absolute():
        cwd = root / cwd
    if cfg.get('fresh_state') is True:
        reject_state_links(cwd, directory_status(workspace / 'private/runner-state'))
    cwd = cwd.resolve()
    if not cwd.is_dir() or not cwd.is_relative_to(root):
        raise ValueError('runner cwd must be an existing project directory')
    unset = cfg.get('unset_env', [])
    if not isinstance(unset, list) or not all(isinstance(x, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', x) for x in unset):
        raise ValueError('unset_env must contain environment variable names')
    validate_env(cfg, unset)
    prefix = cfg.get('prepend_paths', False)
    if type(prefix) is not bool:
        raise ValueError('prepend_paths must be boolean')
    return [expand(x) for x in args], cwd, unset, prefix


def check_forbidden(directory, names):
    if not names or directory_status(directory) is None:
        return
    def folded(name):
        return unicodedata.normalize('NFD', unicodedata.normalize('NFD', name).casefold())

    forbidden = {folded(name) for name in names}
    for parent, dirs, files, _ in walk_workspace(directory):
        for name in dirs + files:
            if folded(name) in forbidden:
                raise ValueError('forbidden state file present in workspace: ' + str(Path(parent) / name))


def overlaps_state(source, state, state_info):
    source = source.resolve(strict=True)
    state = state.resolve()
    if source.is_relative_to(state) or state.is_relative_to(source):
        return True
    # resolve() can retain a different spelling for the same directory.
    source_info = source.stat()
    if any(os.path.samestat(parent.stat(), source_info) for parent in state.parents):
        return True
    return state_info is not None and any(os.path.samestat(parent.stat(), state_info)
                                           for parent in (source, *source.parents))


def validate_env(cfg, unset):
    settings = cfg.get('set_env', {})
    reserved = set(unset) | {'TMPDIR', 'TMP', 'TEMP', 'HOME', 'PATH'}
    if not isinstance(settings, dict) or any(
            not isinstance(key, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key)
            or key in reserved or not isinstance(value, str) or value not in {'{state}', '{log}', '{workspace}'}
            for key, value in settings.items()):
        raise ValueError('invalid set_env')
    blocked = ('PYTHONPATH PYTHONHOME PYTHONSTARTUP PYTHONUSERBASE PYTHONEXECUTABLE NODE_PATH NODE_OPTIONS '
               'PERL5LIB PERLLIB PERL5OPT RUBYLIB RUBYOPT GEM_PATH GEM_HOME CLASSPATH JAVA_TOOL_OPTIONS '
               '_JAVA_OPTIONS JDK_JAVA_OPTIONS BASH_ENV ENV ZDOTDIR LUA_PATH LUA_CPATH GIT_EXEC_PATH '
               'GIT_CONFIG_GLOBAL GIT_CONFIG_SYSTEM').split()
    for key in settings:
        if key.startswith(('DYLD_', 'LD_')) or key in blocked:
            raise ValueError('set_env names a loader or interpreter injection variable: ' + key)
    return settings


def remove_tree(name, dir_fd):
    if sys.version_info >= (3, 11):
        return shutil.rmtree(name, dir_fd=dir_fd)
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        with os.scandir(fd) as scan:
            entries = list(scan)
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                remove_tree(entry.name, fd)
            else:
                os.unlink(entry.name, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=dir_fd)


def prepare_state(workspace, cfg, unset, run_id):
    state = workspace / 'private/runner-state'
    dirs = {'{state}': state, '{log}': workspace / 'private/runner-log', '{workspace}': workspace}
    settings = validate_env(cfg, unset)
    fresh = cfg.get('fresh_state', False)
    names = cfg.get('forbidden_state_files', [])
    if type(fresh) is not bool or not isinstance(names, list) or not all(
            isinstance(n, str) and n not in {'', '.', '..'} and Path(n).name == n for n in names):
        raise ValueError('invalid state configuration')
    paths = cfg.get('quarantine_paths', [])
    if not isinstance(paths, list) or not all(isinstance(p, str) and Path(p).parts
            and not Path(p).is_absolute() and '..' not in Path(p).parts
            and Path(p) not in (Path('private'), Path('public'))
            and Path(p).parts[:2] not in {('private', 'quarantine'), ('private', 'runner-state'),
                                          ('private', 'runner-log')} for p in paths):
        raise ValueError('invalid quarantine_paths')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', run_id):
        raise ValueError('invalid quarantine run id')
    check_forbidden(workspace, names)
    state_info = directory_status(state)
    targets = []
    for name in paths:
        source = workspace / name
        reject_state_links(source, state_info)
        if source.exists():
            if overlaps_state(source, state, state_info):
                raise ValueError('quarantine directory overlaps runner state')
            targets.append(source)
    dest = workspace / 'private/quarantine' / run_id
    if targets and (dest.exists() or len(set(targets)) != len(targets)
                    or any(not p.is_dir() or set(p.parents).intersection(targets) for p in targets)):
        raise ValueError('ambiguous quarantine directories')
    moved = []
    for path in targets:
        target = dest / path.relative_to(workspace)
        with directory(workspace, path.parent) as src, directory(workspace, target.parent, create=True) as dst:
            if not stat.S_ISDIR(os.stat(path.name, dir_fd=src, follow_symlinks=False).st_mode):
                raise ValueError('workspace links rejected')
            os.rename(path.name, target.name, src_dir_fd=src, dst_dir_fd=dst)
        moved.append(str(target.relative_to(workspace)))
    if fresh:
        if not shutil.rmtree.avoids_symlink_attacks:
            raise ValueError('symlink-safe state removal unavailable')
        if directory_status(state.parent) is None:
            raise ValueError('private directory missing')
        exists = directory_status(state) is not None
        with directory(workspace, state.parent) as fd:
            if exists:
                remove_tree(state.name, fd)
            os.mkdir(state.name, dir_fd=fd)
    for value in settings.values():
        with directory(workspace, dirs[value], create=dirs[value] != workspace):
            pass
    return {key: str(dirs[value]) for key, value in settings.items()}, set(names), moved


class UnverifiedHost(ValueError):
    def __init__(self, proc):
        super().__init__('runner executable changed')
        self.process = proc


def run(project, iid, argv, prompt='', timeout=180, stdout=None, stderr=None, started=None, cancelled=None,
        adapter='kernel', model=None, effort=None, template=None, run_id=None, prepared=None, poll=None,
        write_request=False, review=False, *, expected_sha256=None):
    root = Path(project).resolve()
    import importlib.util
    spec = importlib.util.spec_from_file_location('runner_evidence', Path(__file__).resolve().parents[2] / 'base/tools/review_evidence.py')
    evidence = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(evidence)
    evidence.maintenance(root)
    if adapter not in {'kernel', 'command-template'}:
        raise ValueError('unknown isolation adapter')
    if adapter == 'command-template' and not isinstance(template, dict):
        raise ValueError('command-template adapter requires trusted runner configuration')
    cfg = template or {}
    fresh = cfg.get('fresh_state', False)
    with runner_permissions(), instance_lock(root, iid) as process_record:
        workspace = safe_workspace(root, iid, fresh_state=fresh)
        command, cwd, unset, _ = command_template(root, workspace, argv, template, model, effort)
        state = directory_status(workspace / 'private/runner-state') if fresh else None
        selected = executable_snapshot(command[0], cwd, unset, state)
        if selected is None:
            raise FileNotFoundError('runner executable not found: ' + command[0])
        if expected_sha256 is not None and (selected[2] is None or selected[2].hex() != expected_sha256):
            raise ValueError('runner executable changed')
        env_values, forbidden, moved = prepare_state(workspace, template or {}, unset, run_id or uuid.uuid4().hex)
        if moved and prepared:
            prepared(moved)
        command, cwd, unset, prefix = command_template(root, workspace, argv, template, model, effort)
        safe_workspace(root, iid)
        state = directory_status(workspace / 'private/runner-state') if fresh else None
        try:
            current = executable_snapshot(command[0], cwd, unset, state)
        except PermissionError:
            raise
        except OSError as error:
            raise ValueError('runner executable changed') from error
        if current != selected:
            raise ValueError('runner executable changed')
        if not os.path.dirname(command[0]):
            command[0] = selected[0]
        if prefix:
            prompt = 'Project root for reading and project-relative evidence paths: ' + str(root) + '\nInstance workspace: ' + str(workspace) + '\n' + prompt
        strict = adapter == 'kernel' and run_id is not None
        with tempfile.TemporaryDirectory(prefix='.runtime-', dir=None if strict else workspace / 'private') as cache:
            if adapter == 'kernel':
                profile = Path(cache) / 'boundary.sb'
                profile.write_text(policy(workspace, run_id, Path(cache).resolve(), write_request, review), encoding='utf-8')
                command = ['/usr/bin/sandbox-exec', '-f', str(profile), *command]
            # A command-template adapter relies on the configured host's tested native boundary.
            env = dict(os.environ, TMPDIR=cache, TMP=cache, TEMP=cache)
            for name in unset:
                env.pop(name, None)
            env.update(env_values)
            # An empty reservation survives controller death between spawn and recording the pgid.
            with process_record.open('x', encoding='ascii') as record:
                started_at = time.time_ns()
                try:
                    proc = subprocess.Popen(command, cwd=cwd,
                                            stdin=subprocess.PIPE,stdout=stdout or subprocess.PIPE,stderr=stderr or subprocess.PIPE,
                                            text=True,env=env,start_new_session=True)
                except OSError:
                    process_record.unlink()  # Popen failed to start the host.
                    raise
                refused = False
                try:
                    json.dump({'pgid': proc.pid, 'started_at_ns': started_at}, record)
                    record.flush()
                    try:
                        info = os.stat(selected[0])
                    except OSError as error:
                        raise UnverifiedHost(proc) from error
                    if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != selected[1]:
                        raise UnverifiedHost(proc)
                    if started:
                        started(proc.pid)
                    end = time.monotonic() + timeout
                    first = True
                    while True:
                        if cancelled and cancelled():
                            raise subprocess.TimeoutExpired(argv, timeout)
                        if end - time.monotonic() <= 0:  # the deadline wins over a request waiting in this round
                            raise subprocess.TimeoutExpired(argv, timeout)
                        if poll and poll():
                            raise subprocess.TimeoutExpired(argv, timeout)
                        try:
                            out,err=proc.communicate(prompt if first else None,timeout=max(0.01,min(end-time.monotonic(),0.5)))
                            break
                        except subprocess.TimeoutExpired:
                            first = False
                    try:
                        os.killpg(proc.pid,signal.SIGKILL)  # descendants cannot outlive the reported exit
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        refused = True  # From here on this number is probed, never signalled.
                        if not group_ended(proc.pid):
                            raise
                    check_forbidden(workspace, forbidden)
                    return {'exit_code':proc.returncode,'stdout':out,'stderr':err,'pid':proc.pid,'stopped':True,'timed_out':False}
                except (subprocess.TimeoutExpired,KeyboardInterrupt):
                    if refused:
                        raise  # Interrupted while checking a finished run: not a timeout.
                    try:
                        os.killpg(proc.pid,signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        out,err=proc.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid,signal.SIGKILL)
                        out,err=proc.communicate()
                    # The parent may exit promptly while a descendant ignores TERM
                    # and closes its inherited pipes. Reap that group before declaring
                    # the run stopped, even when communicate() has already returned.
                    try:
                        os.killpg(proc.pid,signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    check_forbidden(workspace, forbidden)
                    return {'exit_code':proc.returncode,'stdout':out,'stderr':err,'pid':proc.pid,'stopped':True,'timed_out':True}
                except BaseException as error:
                    try:
                        if not refused:
                            os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.communicate()
                    if isinstance(error, Exception) and not hasattr(error, 'process'):
                        error.process = proc
                    raise


def main():
    p=argparse.ArgumentParser();p.add_argument('--project',required=True);p.add_argument('--instance',required=True)
    p.add_argument('--timeout',type=int,default=180);p.add_argument('argv',nargs=argparse.REMAINDER)
    a=p.parse_args()
    import sys
    argv=a.argv[1:] if a.argv[:1]==['--'] else a.argv
    if not argv:p.error('runner argv required')
    result=run(a.project,a.instance,argv,sys.stdin.read(),a.timeout)
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result['exit_code']==0 else 1


if __name__=='__main__':raise SystemExit(main())
