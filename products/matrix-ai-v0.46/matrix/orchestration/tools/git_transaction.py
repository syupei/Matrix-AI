"""每笔只启动固定参数的 Git。终核在宿主守卫进程，子进程只转交 Git 的实参和原始输入。"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import time
import subprocess
import sys
import tempfile


class Refusal(ValueError):
    pass


class NotStarted(Refusal):
    pass


def require(ok, reason):
    if not ok:
        raise Refusal(reason)


def digest(value):
    if not isinstance(value, bytes):
        value = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(value).hexdigest()


def environment():
    return {k: v for k, v in os.environ.items() if not k.startswith(('GIT_', 'LD_', 'DYLD_', 'PYTHON'))
            and k not in ('BASH_ENV', 'ENV', 'CDPATH')} | {
                'GIT_OPTIONAL_LOCKS': '0', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1',
                'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C'}


def invoke(folder, *args, data=b'', checked=True, isolated=False):
    env = environment()
    if isolated:
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    result = subprocess.run(['git', *args], cwd=folder, env=env, input=data, capture_output=True)
    require(not checked or not result.returncode, 'Git 无法核实仓库、对象或目的地')
    return result


def read(folder, *args):
    return invoke(folder, '-c', 'core.fsmonitor=false', *args).stdout.decode().removesuffix('\n')


def oid(value, size):
    require(re.fullmatch('[0-9a-f]{%d}' % size, value), '对象号不完整')
    return value


def probe(folder):
    # 能力不足只允许降级提交。探测事务完全在一次性目录里，绝不在业务仓试写。
    test = invoke(folder, 'hook', 'list', 'reference-transaction', checked=False)
    if test.returncode not in (0, 1):
        return dict(commit=False, push=False)
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        def run(*args, **kw):
            return invoke(repo, *args, isolated=True, **kw)
        run('init', '-q')
        blob = run('hash-object', '-w', '--stdin').stdout.decode().strip()
        marker = repo / 'seen'
        flags = ['-c', 'hook.verify.event=reference-transaction',
                 '-c', 'hook.verify.command=if test "$1" = prepared; then echo y >seen; exit 1; fi; :']
        refusal = run(*flags, 'update-ref', 'refs/test/check', blob, checked=False)
        commit = bool(refusal.returncode and marker.exists() and
                      run('show-ref', '--verify', '--quiet', 'refs/test/check', checked=False).returncode == 1)
        run('init', '--bare', '-q', 'target')
        run('update-ref', 'refs/test/send', blob)
        result = run('-c', 'hook.verify.event=pre-push', '-c', 'hook.verify.command=cat >push-seen; exit 1',
                     'push', str(repo / 'target'), blob + ':refs/test/send', checked=False)
        push = bool(result.returncode and (repo / 'push-seen').is_file() and
                    (repo / 'push-seen').read_text().split() == [blob, blob, 'refs/test/send', '0' * len(blob)]
                    and not run('ls-remote', str(repo / 'target')).stdout)
        return dict(commit=commit, push=push)


def program(previous=None, remedy=""):
    path = shutil.which('git')
    require(path, '未找到 Git 程序，请核实安装与 PATH')
    path = Path(path).resolve(strict=True)
    info = path.stat()
    current = dict(path=str(path), file=[info.st_dev, info.st_ino])
    if previous is None or all(previous.get(k) == v for k, v in current.items()):
        version = subprocess.run([str(path), '--version'], env=environment(), capture_output=True)
        require(not version.returncode, 'Git 版本不可核')
        current['version'] = version.stdout.decode().strip()
    require(previous is None or current == previous, f'Git 程序已变，登记为 {previous}，现在为 {current}。' + remedy)
    return current


def fingerprint(folder, guard, executable=None):
    require(folder.is_dir() and not (folder / '.git').is_symlink(), '工作树登记待核')
    top, private, common = [Path(line).resolve() for line in read(
        folder, 'rev-parse', '--path-format=absolute', '--show-toplevel', '--absolute-git-dir',
        '--git-common-dir').splitlines()]
    require(folder.is_relative_to(top), '工作树登记待核')
    fmt = read(folder, 'rev-parse', '--show-object-format')
    require(fmt in ('sha1', 'sha256'), '未知对象格式')
    # 不取凭据项。只留配置和可执行内容的摘要。
    pattern = r'^(core\.|hook\.|filter\.|diff\.|merge\.|gpg\.|commit\.|push\.|remote\.|url\.|protocol\.|include|http\.followredirects)'
    config = invoke(folder, 'config', '-z', '--get-regexp', pattern, checked=False)
    require(config.returncode in (0, 1), '执行型配置不可核')
    hooks = Path(read(folder, 'rev-parse', '--path-format=absolute', '--git-path', 'hooks')).resolve()
    items = [(p.name, p.stat().st_mode, guard.sha(p)) for p in sorted(hooks.glob('*'))
             if p.is_file() and not p.name.endswith('.sample')]
    return dict(identity=digest([(str(p), guard.directory_identity(p)) for p in (folder, top, private, common)]),
                size=40 if fmt == 'sha1' else 64, program=executable or program(),
                config=digest([digest(config.stdout), str(hooks), items])), top, private, common


def branch(top, size):
    ref = invoke(top, 'symbolic-ref', '-q', 'HEAD', checked=False).stdout.decode().strip()
    require(ref.startswith('refs/heads/') and not any(c.isspace() for c in ref), '只代办具名分支')
    current = invoke(top, 'show-ref', '--verify', '--hash', ref, checked=False)
    if current.returncode:
        require(invoke(top, 'show-ref', '--verify', '--quiet', ref, checked=False).returncode == 1,
                '分支旧值不可核')
        return ref, '0' * size
    return ref, oid(current.stdout.decode().strip(), size)


def files(top, tree=None):
    args = ['ls-tree', '-rz', tree] if tree else ['ls-files', '--stage', '-z']
    items = {}
    for row in read(top, *args).split('\0'):
        if not row:
            continue
        head, name = row.split('\t', 1)
        mode, mid, last = head.split()
        require(tree or last == '0', '索引存在冲突')
        require(name not in items, '重复路径')
        items[name] = [mode, last if tree else mid]
    return items


def commit_object(top, obj):
    headers = invoke(top, 'cat-file', 'commit', obj).stdout.split(b'\n\n', 1)[0].splitlines()
    tree, = [line[5:].decode() for line in headers if line.startswith(b'tree ')]
    return tree, [line[7:].decode() for line in headers if line.startswith(b'parent ')]


def changes(guard, root, folder, top, before, after):
    rules = guard.scope_rules(root, {})
    private = guard.load_entry().load('upgrade_precheck').private
    seen, result = {}, []
    for name in sorted(before.keys() | after.keys()):
        key = guard.folded_path(name)
        require(key not in seen or seen[key] == name, '大小写或字符规范化冲突')
        seen[key] = name
        if before.get(name) == after.get(name):
            continue
        path = top / name
        require(path.is_relative_to(folder) and path.resolve() == path and
                (guard.scope(root, path, {}, rules=rules) == 'business' or guard.in_draft_root(root, path, rules=rules)) and
                not any(private(part) or part in {'management', 'tmp', 'temp', '.gitmodules'} or
                        part.endswith('.tmp')
                        for part in key.parts) and not any(ord(c) < 32 for c in name),
                '混入保护项、凭据或范围外路径')
        item = dict(path=path.relative_to(folder).as_posix())
        for field, side in [('before', before), ('after', after)]:
            item[field] = None
            if name in side:
                mode, obj = side[name]
                require(mode in ('100644', '100755'), '符号链接或子模块不可映射')
                item[field] = dict(mode=mode, oid=obj, sha256=digest(invoke(top, 'cat-file', 'blob', obj).stdout))
        result.append(item)
    return result


def staged(guard, root, folder, top, private, size):
    require(not any((private / name).exists() for name in (
        'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'REBASE_HEAD', 'rebase-apply', 'rebase-merge',
        'sequencer', 'BISECT_START')), '合并或改写进行中')
    ref, old = branch(top, size)
    before = files(top, old) if old != '0' * size else {}
    after = files(top)
    diff = changes(guard, root, folder, top, before, after)
    require(diff, '没有暂存变化，请用 git-plan --id view --inspect status 查看分支和暂存状态')
    for item in diff:
        path = folder / item['path']
        target = item['after']
        require((not target and not path.exists()) or
                (target and path.is_file() and path.stat().st_nlink == 1 and guard.sha(path) == target['sha256']
                 and bool(path.stat().st_mode & 0o100) == (target['mode'] == '100755')),
                '暂存与工作文件不符：' + item['path'])
        # 只拦新提交；登记成果目录之前提交过的照旧能推送。
        require(not target or not guard.in_draft_root(root, path) or guard.draft_file(root, path),
                '成果目录里只能提交文稿和证据，请把它移到代码目录，拿写权后写：' + item['path'])
    return dict(ref=ref, old=old, index=digest(after), changes=diff,
                prefix='' if top == folder else folder.relative_to(top).as_posix() + '/')


def index_status(top, size):
    ref, old = branch(top, size)
    before = files(top, old) if old.strip('0') else {}
    after = files(top)
    return dict(ref=ref, parent=old, staged=[p for p in sorted(before.keys() | after.keys())
                                             if before.get(p) != after.get(p)])


def verify_commit(top, plan, obj):
    tree, parents = commit_object(top, obj)
    actual = files(top, tree)
    if parents != ([plan['old']] if plan['old'].strip('0') else []) or digest(actual) != plan['index']:
        # 只列计划中已展示的路径。额外路径只报数量，避免透露私密名称。
        expected = files(top, plan['old']) if plan['old'].strip('0') else {}
        known = set()
        for item in plan['changes']:
            name = plan.get('prefix', '') + item['path']
            known.add(name)
            after = item['after']
            if after:
                expected[name] = [after['mode'], after['oid']]
            else:
                expected.pop(name, None)
        changed = {p for p in expected.keys() | actual.keys() if expected.get(p) != actual.get(p)}
        raise Refusal('拒绝，实际父或树与计划不符。实际父 ' + (','.join(parents) or '无') + '，树 ' + tree +
                      '，差异 ' + '、'.join(sorted(known & changed)) + f'，其他 {len(changed - known)} 项。请核对暂存区后重列计划')
    return tree


def destination(top, name):
    require(re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9._-]*', name), '缺明确目的地')
    urls = read(top, 'remote', 'get-url', '--push', '--all', name).splitlines()
    require(len(urls) == 1, '不代办多地址')
    url = urls[0]
    require((Path(url).is_absolute() and Path(url).resolve().is_dir() or
             re.fullmatch(r'(?:https|ssh)://[A-Za-z0-9.:-]+/[\w./-]+', url))
            and not any(c in url for c in '\n\r\0'), '目的地格式不支持')
    for key, allowed in [('remote.' + name + '.mirror', ('false',)), ('push.followTags', ('false',)),
                         ('push.recurseSubmodules', ('no', 'false'))]:
        result = invoke(top, 'config', '--get', key, checked=False)
        require(result.returncode == 1 or not result.returncode and result.stdout.decode().strip() in allowed,
                '不代办镜像、标签跟随或递归推送')
    require(invoke(top, 'config', '--get-regexp', r'^url\..*\.(pushinsteadof|insteadof)$',
                   checked=False).returncode == 1, '目的地存在改向')
    return url


NETWORK = ['-c', 'http.followRedirects=false', '-c', 'protocol.ext.allow=never']


def destination_id(url):
    if not Path(url).is_absolute():
        return digest(url)
    path = Path(url).resolve(strict=True)
    inode = path.stat()
    return digest([url, str(path), inode.st_dev, inode.st_ino])


def remote_refs(top, url, size):
    refs = {}
    for line in invoke(top, *NETWORK, 'ls-remote', '--refs', '--', url).stdout.decode().splitlines():
        value, ref = line.split('\t')
        require(ref.startswith('refs/') and ref not in refs, '远端引用不明确')
        refs[ref] = oid(value, size)
    return refs


def outgoing(guard, root, folder, top, url, ref, new):
    size = len(new)
    refs = remote_refs(top, url, size)
    old = refs.get(ref, '0' * size)
    require(new.strip('0'), '不代办删除分支')
    if old.strip('0'):
        require(not invoke(top, 'merge-base', '--is-ancestor', old, new, checked=False).returncode,
                '远端已变，不代办强推')
    revisions = [new, '--not', *sorted(set(refs.values()))]
    commits = read(top, 'rev-list', '--reverse', '--topo-order', *revisions).splitlines()
    details = []
    for obj in commits:
        tree, parents = commit_object(top, obj)
        after = files(top, tree)
        details.append(dict(oid=obj, tree=tree, parents=parents, differences=[
            changes(guard, root, folder, top, files(top, parent) if parent else {}, after)
            for parent in parents or [None]]))
    return dict(old=old, ref=ref, new=new, refs=digest(refs), commits=details)


def hooks(top, options, event):
    result = invoke(top, *options, 'hook', 'list', event, checked=False)
    require(not result.returncode or result.returncode == 1 and b'no hooks found' in result.stderr,
            '原钩子无法并存')
    return result.stdout.decode().splitlines()


def relay():
    # 不开票、不读流水。仅本次 Git 进程所持的随机通道能得到本次答复。
    path = Path(sys.argv[1])
    nonce = secrets.token_hex(16)
    request = path / nonce
    args = sys.argv[2:]
    if len(args) == 3:
        args = [args[0], digest(args[1]), digest(args[2])]
    data = sys.stdin.buffer.read(65537)
    if len(data) > 65536:
        return 1
    request.write_bytes(json.dumps([args, data.decode(), str(Path.cwd().resolve())]).encode())
    request.rename(request.with_suffix('.in'))
    end = time.monotonic() + 60
    response = request.with_suffix('.out')
    while path.exists() and time.monotonic() < end:
        if response.exists():
            return 0 if response.read_bytes() == b'1' else 1
        time.sleep(.01)
    return 1


@contextmanager
def prepared(top, push, capability, verify, locks, program_mark):
    owner, process = locks
    if not capability:
        require(not push, '未证推送终核能力')
        yield (verify, owner, process, program_mark, None, None, [])
        return
    event = 'pre-push' if push else 'reference-transaction'
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        name = 'matrix' + secrets.token_hex(16)
        command = shlex.join([sys.executable, '-I', '-B', str(Path(__file__).resolve()), str(path), name])
        options = ['-c', f'hook.{name}.event={event}', '-c', f'hook.{name}.command={command}']
        original = hooks(top, [], event)
        combined = hooks(top, options, event)
        require(name not in original and combined.count(name) == 1 and
                [line for line in combined if line != name] == original, '原钩子无法并存')
        yield (verify, owner, process, program_mark, path, name, options)


# 启动器与业务 Git 是同一进程。先接住执行者的 flock，再取跨 exec、不能跨 fork
# 继承的进程记录锁。业务 Git 不带 flock，钩子的长驻后代也留不住进程记录锁。
_START = """
import fcntl, os, sys
owner, process = map(int, sys.argv[1:3])
fcntl.lockf(process, fcntl.LOCK_EX | fcntl.LOCK_NB)
os.close(owner)
os.execv(sys.argv[3], sys.argv[3:])
"""


def execute(top, plan, url, capability, execution):
    verify, owner, process, program_mark, path, name, options = execution
    push = url is not None
    # 用登记名和完整分支引用保留原钩子语义。终核逐字比对实际源对象和目标旧值。
    args = [*NETWORK, 'push', '--porcelain', '--no-follow-tags', '--recurse-submodules=no',
            '--', plan['remote'], plan['ref'] + ':' + plan['ref']] if push else [
                'commit', '-m', '按已确认任务提交 ' + plan['id']]
    if not capability:
        require(not push, '未证推送终核能力')
        options = []
    refusal = None
    # 仅在内存中分辨本机钩子的明确拒绝，不把 Git 输出、配置或地址写入流水。
    env = environment()
    if push:
        env['GIT_TRACE2_EVENT'] = '2'
    try:
        if push:
            require(destination(top, plan['remote']) == url and destination_id(url) == plan['destination'],
                    '推送目的地已变，请重认并重列计划')
            require(branch(top, len(plan['new'])) == (plan['ref'], plan['new']), '本地分支已变，请重列计划')
        child = subprocess.Popen([sys.executable, '-I', '-B', '-S', '-c', _START, str(owner), str(process),
                                  program_mark['path'], *options, *args], cwd=top, env=env, stdin=subprocess.DEVNULL,
                                 pass_fds=(owner, process), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except Refusal as error:
        raise NotStarted(str(error)) from None
    except OSError:
        raise NotStarted('业务 Git 未启动，请核实程序与仓库后重列计划') from None
    with child:
        while True:
            try:
                output, errors = child.communicate(timeout=.03)
                break
            except subprocess.TimeoutExpired:
                pass
            if not capability:
                continue
            for request in path.glob('*.in'):
                allowed = False
                try:
                    words, data, cwd = json.loads(request.read_bytes())
                    require(cwd == str(top), '回调工作树不符')
                    require(words[0] == name, '回调号不符')
                    verify(words[1:], data.splitlines())
                    allowed = True
                except Refusal as error:
                    refusal = refusal or str(error)
                except Exception:
                    refusal = refusal or '终核依据不可核，请核实原号和引用后重列计划'
                request.unlink()
                request.write_bytes(b'1' if allowed else b'0')
                request.rename(request.with_suffix('.out'))
        result = subprocess.CompletedProcess(args, child.returncode, output)
        result.hook_refused = push and child.returncode and hook_refused(errors)
        result.refusal = refusal
        return result


def hook_refused(errors):
    hooks = set()
    for line in errors.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(row, dict) or not row.get('sid') or '/' in row['sid']:
            continue
        key = (row['sid'], row.get('child_id'))
        if row.get('event') == 'child_start' and row.get('hook_name') == 'pre-push':
            hooks.add(key)
        if row.get('event') == 'child_exit' and key in hooks and row.get('code'):
            return True
    return False


if __name__ == '__main__':
    sys.exit(relay())
