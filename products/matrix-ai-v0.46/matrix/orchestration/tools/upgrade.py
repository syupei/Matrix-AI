"""Run from an independent distribution. Switching requires the maintenance provider."""
import os
import sys

if (__name__ == '__main__' and sys._getframe().f_back is None
        and not (sys.flags.isolated and sys.flags.dont_write_bytecode)):
    os.execv(sys.executable, [sys.executable, '-I', '-B', os.path.abspath(__file__), *sys.argv[1:]])

import argparse
from contextlib import suppress, closing, nullcontext, contextmanager, ExitStack
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile


def sibling(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


U = sibling('upgrade_precheck')
replay = sibling('upgrade_replay')
PACKAGE = Path(__file__).resolve().parents[3]
class Maintenance:
    """Only the terminal operator supplies actual stop and decision statements."""
    def __init__(self, person=None, stopped=None, quote=None, configs=()):
        self.person, self.stop, self.quote = person, stopped, quote
        self.configs = configs
        self.guard = sibling('write_guard')
        self.inst = U.load(PACKAGE / 'install.py')
        self.tx = None
        self.transaction = None
        self.untouched = None  # 只说项目内容；锁文件和数据库旁件不算

    @contextmanager
    def exclusive(self, target, transaction):
        require(self.stop == '已停' and self.person, '须由项目决定人确认旧会话、调度和外部进程已停')
        require(self.tx is None, '已有事务占锁')
        self.transaction = transaction
        with ExitStack() as stack:
            lock = self.inst.safe(target, 'management/runtime/scheduler.lock')
            if lock.exists():
                import fcntl
                require(lock.stat().st_nlink == 1, '调度锁路径异常')
                held = stack.enter_context(lock.open('rb'))
                fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            stack.enter_context(self.guard.ledger_evidence().project_lock(target))
            scheduler = self.inst.safe(target, 'management/runtime/scheduler.json')
            if scheduler.exists():
                last = U.read(scheduler).get('pm') or {}
                require(not last.get('starting') and not last.get('pid'), '旧 PM 尚未交回，先由原调度器收尾')
            self.root, self.tx = target, transaction
            try:
                self.folder = target / 'management/upgrade' / transaction.name
                require(self.folder.resolve() == self.folder and not any(
                    p.parent != self.folder for p in self.folder.parent.glob('*/active.json')), '另有维护事务或目录异常')
                pm = sibling('pm_tasks')
                pm.authorized(self.person, [None], {}, pm.roster(target))
                for name in self.guard.LEDGERS:
                    path = target / name
                    if path.exists():
                        require(path.resolve() == path and path.stat().st_nlink == 1, '台账路径异常')
                        for suffix in U.SIDECARS:
                            side = Path(str(path) + suffix)
                            require(not side.is_symlink() and (not side.exists() or
                                    side.is_file() and side.stat().st_nlink == 1), '旁件异常')
                        with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0)) as db:
                            db.execute('BEGIN IMMEDIATE')
                            db.rollback()
                yield
            finally:
                self.tx = None

    def stopped(self, plan):
        require(self.tx and not plan['in_flight'] and plan['eligible'], '未排空')
        require(not (self.root / self.guard.STOP).exists(), '守卫停工待核，先处理异常')
        pause = None
        if plan['task_database'] == '已发现':
            pm = sibling('pm_tasks')
            with pm.session(self.root, readonly=True) as db:
                pause = pm.platform.paused(pm.api(), db)
            require(pause and pause['quote'] and pause['person'], '缺暂停原话')
        previous = plan['guard']
        configs = sorted(set(previous.get('configs', [])) | set(self.configs))
        changes, report = self.inst.guard_plan(self.root, self.guard, configs, previous,
                                                external_driver=previous.get('external_driver'))
        require(not report['disabled'], '钩子冲突，先核宿主配置')
        git = self.guard.git_control()
        require(not any(row['status'] in git.PENDING for row in git.book(self.guard, self.root).values()),
                '请先按原号核实在途 Git 操作')
        report['git'] = git.registration(self.guard, self.root, bool(configs), previous.get('git', {}))
        report['disabled'] = {k: v for k, v in previous.get('disabled', {}).items() if k not in configs}
        changed = {name: data for name, _, data in changes}
        hosts = {}
        for name in self.guard.HOST_CONFIG.values():
            path = self.inst.safe(self.root, name)
            raw = read_file(path)
            data = changed.get(name, raw)
            hosts[name] = dict(before=hash_bytes(raw), after=hash_bytes(data),
                               mode=stat.S_IMODE(path.stat().st_mode) if raw is not None else 0o600)
        return dict(paused=True, exclusive=True, person=self.person, quote=self.stop, pause=pause,
                    guard=report, hosts=hosts, control=(self.root / self.guard.STATE).exists())

    def approve(self, final_digest):
        require(self.tx and self.quote == '按清单升级', '缺项目决定人确认')
        return dict(person=self.person, quote=self.quote, digest=final_digest)

    def credential_vault(self, tx):
        require(tx == self.tx, '事务不符')
        vault = self.root.parent / ('.matrix-private-' + tx.name)
        vault.mkdir(mode=0o700)
        return vault

    def permit(self, tx, ledger):
        owner = self
        class Permit:
            used = False

            def authorize(self, transaction, kind, reverse):
                if self.used or tx != transaction or owner.tx != tx or kind != ledger:
                    return False
                self.used = True
                last = journal(tx)[0][-1]
                return (last['event'] == 'migrating' and last['kind'] == kind
                        and last['reverse'] == reverse and (owner.folder / 'active.json').is_file())
        return Permit()

    def enter(self, plan, tx, head):
        require(self.tx == tx, '缺独占')
        rows = journal(tx)[0]
        if any(r['event'] == 'restoring' for r in rows):
            return
        require(head == U.digest(rows[-1]), '进维护前日志发生变化')
        state = dict(generation=tx.name, mode='maintenance', journal=U.digest(rows[0]), impact=plan['impact'])
        active = self.folder / 'active.json'
        if not active.exists():
            log(tx, 'entering', digest=U.digest(state))
            self.untouched = False
            write(active, encode(state))
        require(U.read(active)['generation'] == tx.name, '维护代次不符')

    def register(self, tx, step):
        require(self.tx == tx and U.safe(step['path']), '登记路径或事务不符')
        path = self.root / step['path']
        digest = (self.guard.ledger_schema(path) if step['phase'] == 'ledger'
                  else self.guard.protected_file_digest(self.root, path))
        if step['phase'] != 'host':
            if step['phase'] == 'retire':
                require(path == self.folder / 'active.json', '只能撤维护标记')
                digest = None
            require(digest == step['after'], '登记时现场变化：' + step['path'])
        line = encode(dict(file=step['path'], sha256=digest, tool='upgrade', generation=tx.name,
                           phase=step['phase'])) + b'\n'
        dest = self.root / U.WRITES
        require(dest.resolve() == dest, '留底路径异常')
        before = read_file(dest) or b''
        stamp = hash_bytes(line)
        if stamp in self.seals:
            row = self.seals[stamp]
            if hash_bytes(before) == row['after'] or len(before) > row['length'] + len(line):
                require(before[row['length']:][:len(line)] == line, '重复登记不一致')
                return
            require(hash_bytes(before) == row['before'], '追加前留底不符')
        else:
            require(hash_bytes(before) == self.tail and (not before or before.endswith(b'\n')), '留底被改动')
            row = dict(length=len(before), before=self.tail, after=hash_bytes(before + line), stamp=stamp)
            log(tx, 'seal', **row)
            self.seals[stamp] = row
        write(dest, before + line, self.mode)
        self.tail = row['after']

    def hosts(self, tx, reverse):
        doc = U.transaction_plan(tx)
        settings = doc['stopped']
        backup = tx / 'private-hosts'
        if not reverse:
            changes, report = self.inst.guard_plan(self.root, self.guard, settings['guard']['configs'], settings['guard'],
                                                   external_driver=settings['guard']['external_driver'])
            require(not report['disabled'], '守卫配置冲突')
            changed = {n: data for n, _, data in changes}
        if not reverse:
            known = self.guard.protected_writes(self.root)
            receipt = next(step for step in doc['steps'] if step['phase'] == 'receipt')
            inventory = json.loads(U.transaction_bytes(tx, 'objects/' + receipt['after']))['managed']
            for item in inventory['files']:
                if item['path'] not in known:
                    self.register(tx, dict(path=item['path'], phase='inventory', after=item['sha256']))
        for name, item in settings['hosts'].items():
            if item['before'] == item['after']:
                continue
            dest = self.inst.safe(self.root, name)
            raw = read_file(dest)
            old, new = item['before'], item['after']
            require(hash_bytes(raw) in (old, new), '宿主配置变化')
            if reverse:
                old, new = new, old
            if hash_bytes(raw) == old:
                if reverse:
                    data = U.transaction_bytes(tx, 'private-hosts/' + name) if new else None
                else:
                    if raw is not None:
                        saved = backup / name
                        require(saved.resolve() == saved, '私有保全路径经过链接')
                        if saved.exists():
                            require(U.transaction_bytes(tx, 'private-hosts/' + name) == raw, '保全原件被改动')
                        else:
                            write(saved, raw)
                        require(U.transaction_bytes(tx, 'private-hosts/' + name) == raw, '宿主保全复核失败')
                    data = changed[name]
                require(hash_bytes(data) == new, '配置保全摘要不符')
                log(tx, 'host', path=name, reverse=reverse, before=old, after=new)
                if data is None:
                    dest.unlink()
                    sync(dest.parent)
                else:
                    write(dest, data, item['mode'])
                log(tx, 'host_done', path=name, reverse=reverse)
            if not reverse:
                self.register(tx, dict(path=name, phase='host'))

    def reconcile(self, tx, journal, reverse):
        require(tx == self.tx, '事务未独占')
        doc = U.transaction_plan(tx)
        settings = doc['stopped']
        require(doc['approval']['digest'] == U.digest([doc['plan']['plan_digest'], settings]), '最终确认摘要不符')
        for name, item in settings['hosts'].items():
            require(name in self.guard.HOST_CONFIG.values(), '未知宿主')
            path = self.inst.safe(self.root, name)
            allowed = {item['before']}
            for row in journal:
                if row.get('path') == name:
                    if row['event'] == 'host':
                        allowed.add(row['after'])
                    elif row['event'] == 'host_done':
                        allowed = {item['before' if row['reverse'] else 'after']}
            if item['before'] and any(r['event'] == 'host' and r['path'] == name for r in journal):
                require(hash_bytes(U.transaction_bytes(tx, 'private-hosts/' + name)) == item['before'],
                        '宿主保全原件失信：' + name)
            require(hash_bytes(read_file(path)) in allowed and (not path.exists() or
                    stat.S_IMODE(path.stat().st_mode) == item['mode']), '宿主配置发生变化：' + name)
        dest = self.root / U.WRITES
        require(dest.resolve() == dest, '留底路径异常')
        raw = read_file(dest)
        self.mode = doc['backup']['modes'].get(U.WRITES, 0o600)
        require(raw is None or stat.S_IMODE(dest.stat().st_mode) == self.mode, '留底权限变化')
        self.original = U.transaction_bytes(tx, 'backup/' + U.WRITES) if U.WRITES in doc['backup']['files'] else None
        self.seals = {}
        self.tail = hash_bytes(self.original or b'')
        allowed = {hash_bytes(self.original)}
        states = {'active.json': {None}, 'released.json': {None}}
        for row in journal:
            if row['event'] == 'seal':
                require(row['before'] == self.tail and row['stamp'] not in self.seals, '留底日志不连续')
                previous = self.tail if self.seals else hash_bytes(self.original)
                self.seals[row['stamp']] = row
                self.tail = row['after']
                allowed = {previous, self.tail}
            elif row['event'] == 'business':
                require(not reverse, '已有业务写入，不能整退')
                self.tail = row['after']
                allowed = {self.tail}
            elif row['event'] in ('entering', 'choice'):
                states[row.get('name', 'active.json')].add(row['digest'])
            elif row['event'] == 'restoring':
                allowed.add(hash_bytes(self.original))
                for values in states.values():
                    values.add(None)
            elif row['event'] == 'released':
                states['active.json'].add(None)
                states['released.json'].discard(None)
                allowed = {self.tail}
            elif row['event'] == 'done' or row['event'] == 'verified':
                allowed = {self.tail if self.seals else hash_bytes(self.original)}
                states['active.json'].discard(None)
        self.increment = None
        if not reverse and hash_bytes(raw) not in allowed and any(
                r['event'] == 'choice' and r.get('option') == '乙' for r in journal):
            # 先留作候选，只有逐件复核和现场全验均通过后才写入事务日志。
            require(raw and raw.endswith(b'\n'), '补件留底不完整')
            offset = len(raw)
            while offset and hash_bytes(raw[:offset]) != self.tail:
                offset = raw.rfind(b'\n', 0, offset-1) + 1
            require(offset and hash_bytes(raw[:offset]) == self.tail, '补件前留底前缀被改动')
            self.increment = raw[offset:]
            allowed = {hash_bytes(raw)}
        require(hash_bytes(raw) in allowed, '留底有计划外写入')
        for name in ('active.json', 'released.json'):
            path = self.folder / name
            data = read_file(path)
            require(hash_bytes(data) in states[name], '维护附件变化')
            if data is not None:
                require(stat.S_IMODE(path.stat().st_mode) == 0o600, '维护附件权限变化')
        return {U.WRITES, *(str((self.folder / n).relative_to(self.root)) for n in ('active.json','released.json'))}

    def choose(self, tx, option=None, confirmation=None):
        doc = U.transaction_plan(tx)
        rows, head = journal(tx)
        require(tx == self.tx and rows and rows[0]['digest'] == U.digest(doc)
                and doc['plan']['target'] == str(self.root) and head == journal(tx, 'recovery.jsonl')[1]
                and any(r['event'] == 'verified' for r in rows)
                and not any(r['event'] in ('rollback', 'restoring') for r in rows), '须先验过本事务')
        impact = doc['plan']['impact']
        items = impact['items']
        active = self.folder / 'active.json'
        released = self.folder / 'released.json'
        evidence = self.guard.ledger_evidence()
        def record_baseline():
            baseline = doc['plan']['ledgers'].get('tasks', {}).get('incident_baseline')
            if baseline is not None:
                pm = sibling('pm_tasks')
                pm.projects.persist_incident_baseline(pm, self.root, baseline)

        if not active.exists():
            current = evidence.maintenance(self.root)
            require(released.is_file() and current.get('generation') == tx.name, '缺解除记录')
            record_baseline()
            return dict(released=True, remaining=[i for i in items if i['id'] not in current.get('references', {})])
        inspect_boundary(self.root, PACKAGE, tx, doc, self, False, final=True)
        require(self.verify(tx, False)['passed'], '解除前核验失败')
        if any(r['event'] == 'choice' and r.get('option') == '乙' for r in rows):
            for proof in evidence.supplement_proofs(self.root, tx.name):
                if proof['action'] == 'review':
                    item = next((i for i in items if i['id'] == proof['item']), None)
                    require(item, '复核条目不符')
                    replay.recheck(self.root, item, evidence.proof_ref(proof))
        remaining = evidence.remaining(self.root, tx.name, items)
        if self.increment:
            raw = read_file(self.root / U.WRITES)
            require(raw.endswith(self.increment) and hash_bytes(raw[:-len(self.increment)]) == self.tail,
                    '补件留底再次变化')
            self.tail = hash_bytes(raw)
            log(tx, 'business', after=self.tail, entries=[json.loads(line) for line in self.increment.splitlines()])
        if not remaining:
            require(option is None, '没有要补的')
        elif option is None:
            page = []
            for item in remaining:
                context = evidence.supplement_context(tx.name, item)
                display, response = evidence.supplement_paths(context)
                page.append(dict(item, display=display, response=response, content=context,
                                 procedure='团队由前台办 human_attention 和 human_review，受管项目用 tasks.command'
                                 if 'tasks' in doc['plan']['ledgers'] else '单对话用 upgrade_evidence 和 upgrade_review',
                                 limit='原用途须重过关。缺原任务、需改业务或重授写权，改甲后另办，不自动解禁'))
            return dict(question='098', items=page, count=len(remaining), stopped='全部普通任务',
                        command="python3 matrix/orchestration/tools/pm_tasks.py --project . --supplement '<单项 JSON>'",
                        platform='受管团队只经授权前台。预检前须保留 upgrade_only=true、operations=["tasks.command"]、'
                                 'task_ops=["human_attention","human_review"] 的专用主体，否则先选甲，恢复前台后再补。',
                        instructions='乙人审中断后，先原请求重试，再改甲。把 content 存为 display，展示并封存。之后在 response 的 messages 数组保存原消息，'
                                     '含 id、person、text、request_id（取 content.attention_id）和 display_sha256（展示文件摘要）。',
                        cost='可能重做，等人时间待定', choices=['甲 用到时补', '乙 现在全补'])
        require(option in (None, '甲', '乙'), '098 只选甲或乙')
        if option == '乙':
            require(confirmation == '同意全部停工并补件', '乙须看过影响后二次明确同意')
        name = 'active.json' if option == '乙' else 'released.json'
        state = dict(generation=tx.name, mode='supplement' if option == '乙' else 'released',
                     impact=impact, journal=U.digest(rows[0]), option=option, resolved=bool(items and not remaining))
        dest = self.folder / name
        if read_file(dest) != encode(state):
            log(tx, 'choice', person=self.person, option=option, confirmation=confirmation,
                name=name, digest=U.digest(state))
            write(dest, encode(state))
        self.register(tx, dict(path=dest.relative_to(self.root).as_posix(), phase='choice', after=U.digest(state)))
        if option != '乙':
            if any(r['event'] == 'choice' and r['option'] == '乙' for r in rows):
                self.register(tx, dict(path=active.relative_to(self.root).as_posix(), phase='retire', after=None))
            log(tx, 'released')
            active.unlink(missing_ok=True)
            sync(self.folder)
            record_baseline()
        return dict(released=option != '乙', option=option, count=len(remaining), transaction=tx.name)

    def restore(self, tx):
        self.reconcile(tx, journal(tx)[0], True)
        log(tx, 'restoring')
        dest = self.root / U.WRITES
        raw = read_file(dest)
        if raw != self.original:
            require(raw is not None and raw.startswith(self.original or b'') and hash_bytes(raw) == self.tail,
                    '撤销前留底变化')
            if self.original is None:
                dest.unlink()
            else:
                require(raw.startswith(self.original), '原留底前缀变化')
                with dest.open('r+b') as out:
                    out.truncate(len(self.original))
                    os.fsync(out.fileno())
            sync(dest.parent)
        if not U.transaction_plan(tx)['stopped']['control'] and dest.parent.exists():
            dest.parent.rmdir()
        for name in ('released.json', 'active.json'):
            (self.folder / name).unlink(missing_ok=True)
        if self.folder.exists():
            self.folder.rmdir()
            sync(self.folder.parent)

    def verify(self, tx, reverse):
        doc = U.transaction_plan(tx)
        settings = doc['stopped']
        controls = {}
        for host, name in self.guard.HOST_CONFIG.items():
            item = settings['hosts'][name]
            path = self.inst.safe(self.root, name)
            require(hash_bytes(read_file(path)) == item['before' if reverse else 'after'], '宿主未切换：' + name)
            if not reverse and name in settings['guard']['configs']:
                changes, report = self.inst.guard_plan(self.root, self.guard, [name], {})
                require(not changes and not report['disabled'], '守卫未切换：' + name)
                controls[host] = '待你信任钩子，未受控' if 'resume_marker' not in self.guard.adapter(host).CAPABILITIES else '待新会话自检，未受控'
        if not reverse:
            receipt = U.read(self.root / U.RECEIPT)
            require(receipt['guard'] == settings['guard'] and receipt['upgrade']['transaction'] == tx.name
                    and receipt['upgrade']['restrictions'] == U.digest(doc['plan']['impact']), '守卫选择或限制摘要不符')
            for step in doc['steps']:
                if step['phase'] == 'entry':
                    require(self.guard.sha(self.root / step['path']) == step['after'], '入口未切换：' + step['path'])
            known = self.guard.protected_writes(self.root)
            # 索引归项目维护，直接改过、没有登记的也照旧留着。
            own = {p for p in doc['plan']['changes']['preserve'] if p.endswith('/GUIDANCE-INDEX.md')}
            for item in receipt['managed']['files']:
                require(self.guard.sha(self.root / item['path']) == item['sha256']
                        and (item['path'] in own or known.get(item['path']) == item['sha256']),
                        '技能或规则变化：' + item['path'])
            require(known.get(U.RECEIPT) == self.guard.sha(self.root / U.RECEIPT), '回执留底不符')
        return dict(passed=True, hosts=controls, entries=doc['plan']['entry_map'], transaction=tx.name)


def legacy(transaction, kind, state, permit, reverse):
    """A4-2: idempotent per-ledger forward/inverse or 0.38 archive. Return verified post-state."""
    return sibling('upgrade_legacy').migrate(transaction, kind, state, permit, reverse)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()


def hash_bytes(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def sync(folder):
    fd = os.open(folder, U.DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write(path, data, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        try:
            os.fchmod(out.fileno(), mode)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
            sync(path.parent)
        finally:
            Path(out.name).unlink(missing_ok=True)


def read_file(path):
    if not path.exists() and not path.is_symlink():
        return None
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, '异常文件：' + str(path))
    return path.read_bytes()


def external(target, package, base):
    require(not base.is_symlink(), '事务目录不能是链接')
    base = base.resolve()
    require(not U.inside(base, target) and not U.inside(base, package), '请指定项目与发行包外的位置')
    return base


def journal(tx, name=None):
    if name is None:
        name = 'rollback.jsonl' if (tx / 'rollback.jsonl').exists() else 'journal.jsonl'
    raw = U.transaction_bytes(tx, name, optional=True)
    rows = []
    head = None
    for line in (raw or b'').splitlines(keepends=True):
        require(line.endswith(b'\n'), '日志尾行不完整')
        record = json.loads(line)
        require(isinstance(record, dict) and record.get('hash'), '日志格式无效')
        expected = record.pop('hash')
        require(record.get('previous') == head and record.get('seq') == len(rows), '日志不连续')
        head = U.digest(record)
        require(expected == head, '日志摘要不符')
        rows.append(record)
    return rows, head


_append_cursor = None


def log(tx, event, **values):
    # Only reuse a cursor for a file we just appended. Recovery always parses the whole chain.
    global _append_cursor
    path = tx / ('rollback.jsonl' if (tx / 'rollback.jsonl').exists() else 'journal.jsonl')
    if _append_cursor and path == _append_cursor[0] and path.exists() and U.stamp(path.lstat()) == _append_cursor[1]:
        seq, head = _append_cursor[2:]
    else:
        rows, head = journal(tx)
        seq = len(rows)
    row = dict(seq=seq, previous=head, event=event, **values)
    data = encode(dict(row, hash=U.digest(row))) + b'\n'
    # Flush an independent recovery copy before a project operation can start.
    names = ['rollback.jsonl'] if (tx / 'rollback.jsonl').exists() else ['recovery.jsonl', 'journal.jsonl']
    for name in names:
        fd = os.open(tx / name, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'ab') as out:
            out.write(data)
            out.flush()
            os.fsync(fd)
    sync(tx)
    _append_cursor = (path, U.stamp(path.lstat()), seq + 1, U.digest(row))
    return U.digest(row)


def recovery_log(tx, doc, reverse, differences, provider):
    if (tx / 'rollback.jsonl').exists():
        return journal(tx)
    try:
        rows, head = journal(tx)
        if (tx / 'recovery.jsonl').exists():
            require(journal(tx, 'recovery.jsonl')[1] == head, '日志与恢复记录不符')
        require(rows and rows[0].get('digest') == U.digest(doc), '日志缺起点')
        return rows, head
    except (ValueError, OSError) as error:
        require(not differences, '日志与备份均失信，保留现场：' + '、'.join(differences))
        require(reverse, '日志异常，仅可明确选择退回：' + str(error))
        rows, head = journal(tx, 'recovery.jsonl')
        require(rows and rows[0]['digest'] == U.digest(doc), '恢复记录无法验证')
        provider.reconcile(tx, rows, True)
        # Never truncate or replace the damaged authoritative log.
        write(tx / 'rollback.jsonl', U.transaction_bytes(tx, 'recovery.jsonl'))
        log(tx, 'rollback', recovery=True)
        return journal(tx)


def snapshot(target, package, dest):
    """Copy via pinned descriptors. SQLite never receives a path into the live project."""
    result = dict(read_only=dict(skip_reasons={}), repositories=[], entry_map={}, full_snapshot=True,
                  refusals=[], unverifiable=[])
    dest.mkdir(mode=0o700)
    project = U.Project(target, dest, package, result, U.load(package / 'install.py'), None)
    try:
        project.collect()
        project.validate()
        _, errors, hardlinks = project.link_policy()
        errors.extend(hardlinks)
        require(not errors, '；'.join(errors))
        modes = {p: stat.S_IMODE(project.meta[p].st_mode) for p in project.copied}
        for rel in project.dbs.intersection(project.copied):
            path = dest / rel
            with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
                saved = Path(tmp) / 'copy'
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as source, closing(sqlite3.connect(saved)) as backup:
                    source.execute('PRAGMA trusted_schema=OFF')
                    source.backup(backup)
                    # Make the copy independently readable without the original WAL or SHM.
                    backup.execute('PRAGMA journal_mode=DELETE').fetchone()
                    require(backup.execute('PRAGMA integrity_check').fetchone() == ('ok',), '备份库损坏')
                os.replace(saved, path)
            for ext in U.SIDECARS:
                (dest / (rel + ext)).unlink(missing_ok=True)
                modes.pop(rel + ext, None)
        project.validate()
        return modes
    finally:
        os.close(project.fd)


def ledger_state(root, plan, guard=None, supplement_rows=()):
    result = {}
    for kind, before in plan['ledgers'].items():
        path = root / before['path']
        require(path.is_file(), '备份缺库 ' + kind)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            if before['state'] == 'protected':
                guard = guard or U.load(PACKAGE / U.TOOLS / 'write_guard.py')
                require(guard.schema_digest(guard.schema_rows(db)) == before['schema'], '台账结构变化：' + kind)
            if kind == 'tasks' and 'retained_incident_rows' in plan:
                require(U.fingerprint(db, supplement_rows)['pm_records'] == plan['retained_incident_rows'],
                        '重升前的任务记录或事故基线已变化')
            rows = U.fingerprint(db, supplement_rows if kind == 'tasks' else (), before.get('incident_baseline'))
            # Sequence counters are rows too. New migration tables must remain empty.
            require(all(rows.get(t) == stamp for t, stamp in before['rows'].items())
                    and not any(v['count'] for k, v in rows.items() if k not in before['rows']),
                    '台账有新增业务或行、序列发生变化：' + kind)
            result[kind] = rows
    return result


def verify_copy(root, package, plan, original, supplement_rows=()):
    """Authenticate the whole code closure again before loading a restored tree."""
    version = plan['installed' if original else 'candidate']
    if original:
        manifest = U.read(package / 'matrix/orchestration/upgrade/releases' / (version.split('/')[-1] + '.json'))
        require(manifest['manifest_sha256'] == plan['old_manifest'], '原包标识不符')
    else:
        manifest = U.read(package / 'MANIFEST.json')
    require(manifest['package'] == version, '包版本不符')
    files = replay.tree(root)
    # 选装的部分只核装了的；核升级前的样子时，按当时装了哪些算。
    inst, selection = U.load(package / 'install.py'), plan['builtin_experts']
    chosen = inst.chosen_experts(selection['rows'])
    if original:
        chosen = (chosen - set(selection['added'])) | set(selection['dropped'])
    for name, expected in inst.selected_files(manifest['files'], chosen).items():
        if name.startswith('matrix/') and name.endswith(('.py', '.json')):
            require(files.get(name) == expected, '代码或登记变化：' + name)
    for name in files:
        if name.startswith('matrix/') and name.lower().endswith(('.py', '.pyc', '.so', '.pth', '.pyd', '.dylib')):
            require(files[name] == manifest['files'].get(name), '额外可加载代码：' + name)
    ledger_state(root, plan, supplement_rows=supplement_rows)
    replay.run(root, version, {})


def backup_files(tx, restore=None):
    """摘要、试恢复和续做从相同的受检流读取，目录枚举也不跟随链接。"""
    files = {}
    if restore is None:
        with U.transaction_directory(tx, ()) as directory:
            if 'backup' not in os.listdir(directory):
                return files  # 整份备份丢失也交给原有逆操作核验，禁止续升。

    def destination(name):
        if restore is None:
            return nullcontext()
        path = restore / name
        path.parent.mkdir(parents=True, exist_ok=True)
        return path.open('xb')

    def visit(parts):
        with U.transaction_directory(tx, ('backup', *parts)) as directory:
            for leaf in sorted(os.listdir(directory)):
                child = (*parts, leaf)
                name = '/'.join(child)
                require(U.safe(name), '非法备份文件名')
                info = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    visit(child)
                    continue
                with U.transaction_stream(tx, 'backup/' + name) as stream, destination(name) as out:
                    digest = hashlib.sha256()
                    while chunk := stream.read(1024 * 1024):
                        digest.update(chunk)
                        if out is not None:
                            out.write(chunk)
                    files[name] = digest.hexdigest()
    visit(())
    return files


def backup(target, package, tx, report):
    require(shutil.disk_usage(tx).free >= report['required_bytes'], '备份空间不足')
    # SQLite 只打开独立临时副本，整库整理好后才移入事务。
    with tempfile.TemporaryDirectory(dir=tx.parent) as tmp:
        staging = Path(tmp) / 'snapshot'
        modes = snapshot(target, package, staging)
        staging.rename(tx / 'backup')
        restore = Path(tmp) / 'restore'
        files = backup_files(tx, restore)
        require(files.keys() == modes.keys(), '备份成员变化')
        require(replay.tree(restore) == files, '试恢复摘要不符')
        verify_copy(restore, package, report, True)
    write(tx / 'restore.txt', ('保留项目和事务目录。用项目外发行包运行下面这一行：\n' + command(target, package, tx, 'rollback')
                               + '\n人恢复或业务写入后仅可向前修复。\n').encode())
    return dict(files=files, modes=modes)


def command(target, package, tx, action, person='<决定人>'):
    import shlex
    return shlex.join(['python3', '-I', '-B', str(package / U.TOOLS / 'upgrade.py'), '--target', str(target),
                       '--backup-dir', str(tx.parent), '--' + action, tx.name,
                       '--person', person, '--stopped', '已停'])


def block(inst, data, text):
    content = data.decode()
    require(content.count(inst.BEGIN) == content.count(inst.END) == 1, '入口不完整')
    part = content.split(inst.BEGIN)[1].split(inst.END)[0]
    newline = '\r\n' if '\r\n' in part else '\n'
    return inst.update_entry(content, text.replace('\n', newline).rstrip('\r\n')).encode()


def plan_steps(target, package, tx, plan, saved, merges, approval, stopped=None):
    inst = U.load(package / 'install.py')
    manifest = U.read(package / 'MANIFEST.json')
    files = saved['files'].copy()
    steps = []
    def add(name, data, phase, mode=0o644):
        before, after = files.get(name), hash_bytes(data)
        if before == after:
            return
        if before and not (tx / 'objects' / before).exists():
            prior = U.transaction_bytes(tx, 'backup/' + name)
            require(hash_bytes(prior) == before, '逆操作原件不符：' + name)
            write(tx / 'objects' / before, prior)
        if data is not None:
            write(tx / 'objects' / after, data)
        steps.append(dict(path=name, before=before, after=after, phase=phase,
                          mode=saved['modes'].get(name, mode)))
        files[name] = after
    pause = '\n'.join([inst.BEGIN, '正在升级，先别开工。', command(target, package, tx, 'resume'),
                       command(target, package, tx, 'rollback'), inst.END])
    for name in plan['entry_map']:
        add(name, block(inst, U.transaction_bytes(tx, 'backup/' + name), pause), 'pause')
    managed = {}
    experts = plan['builtin_experts']['rows']
    chosen = inst.chosen_experts(experts)
    for rel, expected in sorted(inst.selected_files(manifest['files'], chosen).items()):
        if not inst.managed(rel):
            continue
        data = (package / rel).read_bytes()
        require(hash_bytes(data) == expected, '目标包变更 ' + rel)
        for directory in sorted(set(plan['entry_map'].values())):
            name = inst.target_path(rel, directory)
            if name not in plan['changes']['preserve']:
                add(name, merges.get(name, data), 'managed')
            managed[name] = files[name]
    for name in plan['changes']['remove']:
        if name not in merges:
            add(name, None, 'managed')
    for name in sorted(merges.keys() - managed.keys()):
        add(name, merges[name], 'managed')
    if plan.get('draft_roots'):
        # 按备份件重算，与清单页确认的名单一致才写。
        registry = 'management/output-roots.json'
        current = json.loads(U.transaction_bytes(tx, 'backup/' + registry)) if registry in saved['files'] else {'roots': []}
        value = dict(current, roots=[*current['roots'], *(row['name'] for row in plan['draft_roots'])])
        add(registry, (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode(), 'managed')
    archive = None
    if plan['category'] == 'large' and plan.get('archive'):
        archive = sibling('upgrade_legacy').archive_steps(tx, plan, saved, add)
    receipt = json.loads(U.transaction_bytes(tx, 'backup/' + U.RECEIPT))
    final = {p: block(inst, U.transaction_bytes(tx, 'backup/' + p), inst.block(plan['candidate'], d, chosen))
             for p, d in plan['entry_map'].items()}
    written = [dict(path=p, before=saved['files'].get(p), after=h)
               for p, h in {**managed, **{p: hash_bytes(b) for p, b in final.items()}}.items()
               if saved['files'].get(p) != h]
    receipt.update(package=plan['candidate'], entries=list(final), written=written, experts=experts,
                   managed=dict(skills_dirs=sorted(set(plan['entry_map'].values())),
                                files=[dict(path=p, sha256=h) for p, h in sorted(managed.items())]),
                   upgrade=dict(transaction=tx.name, source=plan['installed'], target=plan['candidate'],
                                backup=U.digest(saved), merges=plan['merges'], approval=approval,
                                restrictions=U.digest(plan['impact']), archive=archive))
    if stopped and plan.get('held_runs'):
        receipt['upgrade']['confirmed_stops'] = dict(person=stopped['person'], quote=stopped['quote'], runs=plan['held_runs'])
    if stopped and 'guard' in stopped:
        receipt['guard'] = stopped['guard']
    add(U.RECEIPT, encode(receipt), 'receipt')
    for p, data in final.items():
        add(p, data, 'entry')
    return steps


def apply_step(target, tx, step, reverse, provider):
    name = step['path']
    require(U.safe(name), '非法事务路径')
    path = target / name
    require(path.resolve() == path, '路径经过链接')
    before, after = step['before'], step['after']
    if reverse:
        before, after = after, before
    current = hash_bytes(read_file(path))
    require(current in (before, after), '第三态，保全现场：' + name)
    if current == before:
        if after is None:
            path.unlink()
            sync(path.parent)
        else:
            data = U.transaction_bytes(tx, 'objects/' + after, optional=True)
            if data is None:
                data = U.transaction_bytes(tx, 'backup/' + name)
            require(hash_bytes(data) == after, '恢复件摘要不符：' + name)
            write(path, data, step['mode'])
    require(hash_bytes(read_file(path)) == after, '落盘后变化：' + name)
    if not reverse:
        provider.register(tx, step)


def boundary(saved, steps, rows, observed, modes, excluded):
    """Replay completed intents. Only the last, interrupted operation may have two states."""
    expected = saved['files'].copy()
    planned_modes = {s['path']: s['mode'] for s in steps} | saved['modes']
    pending = {}
    for row in rows:
        if row['event'] not in ('intent', 'done'):
            continue
        step = steps[row['index']]
        name = step['path']
        value = step['before' if row['reverse'] else 'after']
        if row['event'] == 'done':
            expected[name] = value
            pending.pop(name, None)
        else:
            pending[name] = (step['before'], step['after'])
    changed = []
    for name in sorted((observed.keys() | expected.keys() | pending.keys()) - set(excluded)):
        allowed = pending.get(name, (expected.get(name),))
        if observed.get(name) not in allowed or (name in observed and modes[name] != planned_modes.get(name, 0o644)):
            changed.append(name)
    hint = '若乙人审中断，先原请求重试，再改甲。' if any(
        r['event'] == 'choice' and r.get('option') == '乙' for r in rows) else ''
    require(not changed, '发现业务写入或第三态，停止并向前修复。' + hint + '涉及路径：' + '、'.join(changed))


def supplement_delta(root, tx, doc, provider, observed):
    """只从已验过的 098 证据推导新增文件和记录，不排除整个目录或整本库。"""
    ev = provider.guard.ledger_evidence()
    original = doc['backup']['files']
    items = {i['id']: i for i in doc['plan']['impact']['items']}
    chain = ev.project_chain(root) if (root / ev.IDENTITY_PATH).exists() else []
    by_ref = {r['ref']['path']: r for r in chain if r['kind'] == 'bundle'}
    files, records = {}, {}
    def add(name, sha):
        if name in original:
            require(original[name] == sha, '原件被覆盖：' + name)
        else:
            require(observed.get(name) == sha, '补件实物不符：' + name)
            files[name] = sha

    def immutable(name, sha):
        add(name, sha)
        path = Path(name)
        lock = (path.parent / ('.' + path.name + '.publish.lock')).as_posix()
        if lock in observed:
            add(lock, hash_bytes(b''))

    for item in items.values():
        context = ev.supplement_context(tx.name, item)
        for path in ev.supplement_paths(context):
            if path in observed:
                require(path not in original, '补件路径在切换前已存在')
                add(path, observed[path])
    proofs = list(ev.supplement_proofs(root, tx.name))
    allowed = []
    if ev.IDENTITY_PATH not in original and not any(s['path'] == ev.IDENTITY_PATH for s in doc['steps']) and chain:
        immutable(ev.IDENTITY_PATH, observed[ev.IDENTITY_PATH])
        value = U.read(root / ev.IDENTITY_PATH)
        require(value['created_by'] == 'review_evidence.py' and proofs, '新增身份缺补件')
        allowed.append(dict(tool='project_identity', generation=tx.name, file=ev.IDENTITY_PATH,
                            sha256=observed[ev.IDENTITY_PATH]))
    seen = set()
    for proof in proofs:
        item = items.get(proof['item'])
        action, name = proof['action'], proof['file']
        require(set(proof) == {'file','sha256','generation','item','tool','records','action'} |
                ({'gate'} if action == 'review' else set()), '未知补件留底字段')
        require(item and action in ('display','answer','submitted','review') and (item['id'], action) not in seen
                and name not in original and re.fullmatch('management/evidence/[0-9a-f]{64}/manifest.json', name)
                and name in by_ref and by_ref[name]['ref'] == ev.proof_ref(proof), '补件留底缺登记或重复')
        seen.add((item['id'], action))
        context = ev.supplement_context(tx.name, item)
        display, response = ev.supplement_paths(context)
        value = ev.proof_ref(proof)
        view, manifest = ev.verify_bundle(root, value)
        require(Path(name).parent.name == ev.digest(manifest), '补件包地址不符')
        members = {f['logical_path']: f['sha256'] for f in manifest['files']}
        require(set(members) == {'display': {display}, 'answer': {response}, 'submitted': {display, response},
                                'review': {display, response}}[action],
                '补件成员不符')
        if action == 'display':
            ev.verified_display(root, context)
        if action == 'answer':
            require(manifest['context'].get('source') == response and
                    ev.response_sender(view, response, manifest['context'].get('response_id')) == context['authority'],
                    '补件答复来源不符')
        if action in ('submitted', 'review'):
            binding = ev.verified_review(root, context, value)
            identity = ev.response_identity(root, binding['response'])
            bound = ev.response_registrations(root, identity)[0]
            immutable(bound, observed[bound])
            if proof['records']:
                for path, sha in members.items():
                    immutable('management/review-sources/' + context['attention_id'] + '/' + path, sha)
        for path, sha in members.items():
            add(path, sha)
            add(str((view / path).relative_to(root)), sha)
        add(name, value['sha256'])
        seq = 'management/project-chain/%06d.json' % by_ref[name]['seq']
        immutable(seq, observed[seq])
        kinds = [record[0] for record in proof['records']]
        require(kinds in (['human_attention'], ['human_attention','api_request','api_event'])
                if 'tasks' in doc['plan']['ledgers'] else kinds == [], '补件登记种类不符')
        for kind, key, stamp in proof['records']:
            require((kind == 'human_attention' and key == context['attention_id'])
                    or kind in ('api_request','api_event'), '非补件台账行')
            records[kind, key] = stamp
        allowed.append(proof)
    if provider.increment:
        for event in journal(tx)[0]:
            if event['event'] == 'business':
                for old in event['entries']:
                    row = dict(old)
                    if row.get('tool') == 'project_identity':
                        row.pop('at')
                    require(row in allowed, '已登记补件变化')
                    allowed.remove(row)
        for raw in provider.increment.splitlines():
            row = json.loads(raw)
            require(isinstance(row, dict) and json.dumps(row, ensure_ascii=False).encode() == raw, '未知补件留底')
            if row.get('tool') == 'project_identity':
                require(isinstance(row.pop('at', None), int), '身份留底损坏')
            require(row in allowed, '未知补件留底')
            allowed.remove(row)
        require(not allowed, '补件缺留底')
    # 从临时副本精确扣除新登记，原有行、序列和触发器仍按原指纹核对。
    rowids = set()
    if records:
        path = root / provider.guard.TASK_DB
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            for (kind, key), stamp in records.items():
                row = db.execute('SELECT data,rowid FROM pm_records WHERE kind=? AND id=?', (kind, key)).fetchone()
                require(row and ev.digest(json.loads(row[0])) == stamp, '补件台账实物不符')
                rowids.add(row[1])
    return files, rowids


def inspect_boundary(target, package, tx, doc, provider, reverse, final=False):
    rows, _ = journal(tx)
    excluded = set(provider.reconcile(tx, rows, reverse))
    require(excluded <= {U.WRITES, *(f'management/upgrade/{tx.name}/{name}.json'
                                    for name in ('active', 'released'))}, '不允许排除业务路径')
    with tempfile.TemporaryDirectory(dir=tx.parent) as temp:
        root = Path(temp) / 'check'
        modes = snapshot(target, package, root)
        plan = doc['plan']
        observed = replay.tree(root)
        rowids = ()
        if not reverse and any(r['event'] == 'choice' and r.get('option') == '乙' for r in rows):
            additions, rowids = supplement_delta(root, tx, doc, provider, observed)
            for name in additions:
                observed.pop(name)
        ledger_state(root, plan, supplement_rows=rowids)
        sibling('upgrade_legacy').boundary(target, root, doc, rows, reverse, final, rowids)
        # Never decide rollback from a whole SQLite file hash or checkpoint timing.
        ledger_paths = {v['path'] for v in plan['ledgers'].values()}
        for name in ledger_paths:
            require(modes[name] == doc['backup']['modes'][name], '台账权限变化：' + name)
        boundary(doc['backup'], doc['steps'], rows, observed, modes, set(excluded) | ledger_paths)
        if final:
            verify_copy(root, package, plan, reverse, rowids)
            if not reverse:
                receipt = U.read(root / U.RECEIPT)
                require(receipt['upgrade']['restrictions'] == U.digest(plan['impact'])
                        and receipt['upgrade']['backup'] == U.digest(doc['backup']), '回执与计划不一致')
                inst = U.load(package / 'install.py')
                for name, directory in plan['entry_map'].items():
                    expected = block(inst, U.transaction_bytes(tx, 'backup/' + name), inst.block(
                        plan['candidate'], directory, inst.chosen_experts(plan['builtin_experts']['rows'])))
                    require((root / name).read_bytes() == expected, '入口未切换：' + name)
                for item in receipt['managed']['files']:
                    require(observed.get(item['path']) == item['sha256'], '受管文件未切换：' + item['path'])
                store = U.load(package / U.TOOLS / 'ledger_store.py')
                for kind in plan['ledgers']:
                    require(not store.missing(store.open_store(root, kind)), '存储能力不足：' + kind)


def migration(tx, doc, provider, reverse):
    plan = doc['plan']
    if plan['category'] != 'large':
        return
    needs = sibling('upgrade_legacy').needs(doc)
    for kind in reversed(needs) if reverse else needs:
        rows = journal(tx)[0]
        events = [r for r in rows if r.get('kind') == kind]
        if reverse and not any(r['event'] == 'migrating' and not r['reverse'] for r in events):
            continue
        history = {r['event']: r for r in events if r['reverse'] == reverse}
        if 'migrated' not in history:
            if 'migrating' not in history:
                log(tx, 'migrating', kind=kind, before=needs[kind], reverse=reverse)
            state = legacy(tx, kind, needs[kind], provider.permit(tx, kind), reverse)
            log(tx, 'migrated', kind=kind, after=state, reverse=reverse)
        else:
            state = history['migrated']['after']
        if not reverse and kind != 'archive' and 'registered' not in history:
            if 'registering' not in history:
                log(tx, 'registering', kind=kind, reverse=False, schema=state['schema'])
            store = U.load(PACKAGE / U.TOOLS / 'ledger_store.py')
            provider.register(tx, dict(phase='ledger', path=store.KINDS[kind][0],
                                       before=state['original'], after=state['schema']))
            log(tx, 'registered', kind=kind, reverse=False)


def proceed(target, package, tx, provider, reverse=False):
    doc = U.transaction_plan(tx)
    plan, steps = doc['plan'], doc['steps']
    if isinstance(provider, Maintenance):
        provider.plan = plan
    require(plan['target'] == str(target)
            and doc['transaction'] == tx.name and plan['new_manifest'] == U.sha(package / 'MANIFEST.json'),
            '事务、包或计划不符')
    verify_package(package)
    actual = backup_files(tx)
    expected = doc['backup']['files']
    differences = [p for p in sorted(actual.keys() | expected.keys()) if actual.get(p) != expected.get(p)]
    rows, head = recovery_log(tx, doc, reverse, differences, provider)
    require(rows and rows[0]['digest'] == U.digest(doc), '计划摘要失信')
    reverse |= any(r['event'] == 'rollback' for r in rows)
    if differences:
        require(reverse and not (tx / 'rollback.jsonl').exists(),
                '备份失信，仅可凭已核逆操作退回：' + '、'.join(differences))
        for step in steps:
            if step['before']:
                require(hash_bytes(U.transaction_bytes(tx, 'objects/' + step['before'])) == step['before'],
                        '逆操作缺件：' + step['path'])
    if rows[-1]['event'] == 'restored':
        return rows[-1]
    verified = next((r for r in rows if r['event'] == 'verified'), None)
    if verified and not reverse:
        if hasattr(provider, 'choose'):
            verified['followup'] = provider.choose(tx)
        return verified
    inspect_boundary(target, package, tx, doc, provider, reverse)
    provider.enter(plan, tx, head)
    if reverse and not any(r['event'] == 'rollback' for r in rows):
        log(tx, 'rollback')
    done = {r['index'] for r in rows if r['event'] == 'done' and r['reverse'] == reverse}
    started = {r['index'] for r in rows if r['event'] == 'intent' and not r['reverse']}
    order = sorted(started, reverse=True) if reverse else range(len(steps))
    for phase in (('entry', 'receipt', 'archive', 'managed', 'pause') if reverse else ('pause', 'managed', 'archive', 'receipt', 'entry')):
        if phase == 'archive':
            if reverse:
                provider.hosts(tx, True)
            migration(tx, doc, provider, reverse)
            if not reverse:
                provider.hosts(tx, False)
        for index in order:
            step = steps[index]
            if step['phase'] != phase or index in done:
                continue
            if not any(r['event'] == 'intent' and r['reverse'] == reverse and r['index'] == index for r in rows):
                log(tx, 'intent', index=index, reverse=reverse, step=step)
            apply_step(target, tx, step, reverse, provider)
            log(tx, 'done', index=index, reverse=reverse)
    if reverse:
        # Keep both hosts stopped until the restored installation has passed the original replay.
        if isinstance(provider, Maintenance):
            inspect_boundary(target, package, tx, doc, provider, reverse, final=True)
            require(provider.verify(tx, True)['passed'], '原安装核验失败')
        provider.restore(tx)
    inspect_boundary(target, package, tx, doc, provider, reverse, final=True)
    result = provider.verify(tx, reverse)
    require(result['passed'], '验收未过，保持停工')
    log(tx, 'restored' if reverse else 'verified', controls=result, paused=True)
    outcome = journal(tx)[0][-1]
    if not reverse and hasattr(provider, 'choose'):
        outcome['followup'] = provider.choose(tx)
    return outcome


def verify_package(package):
    inst = U.load(package / 'install.py')
    for name, expected in U.read(package / 'MANIFEST.json')['files'].items():
        require(U.safe(name) and hash_bytes(read_file(inst.safe(package, name))) == expected, '发行件变化：' + name)


def execute(args, provider):
    target = args.target.resolve()
    require(not args.target.is_symlink() and target.is_dir() and (args.status or (
            not U.inside(target, PACKAGE) and not U.inside(PACKAGE, target))), '请选择独立项目目录')
    base = external(target, PACKAGE, args.backup_dir or target.parent / (target.name + '.matrix-upgrade'))
    if args.status:
        states = {}
        for tx in base.glob('*'):
            if not re.fullmatch('[a-f0-9]{32}', tx.name):
                continue
            try:
                doc = U.transaction_plan(tx)
                rows, _ = journal(tx)
                require(rows and rows[0]['digest'] == U.digest(doc) and doc['transaction'] == tx.name,
                        '事务摘要不符')
                if doc['plan']['target'] == str(target):
                    states[tx.name] = rows[-1]['event']
            except (OSError, *U.INVALID):
                states[tx.name] = '异常事务，已隔离'
        return states
    number = args.resume or args.rollback
    if number:
        require(re.fullmatch('[a-f0-9]{32}', number) and not (base / number).is_symlink(), '事务号无效')
        with provider.exclusive(target, base / number):
            if args.resume and isinstance(provider, Maintenance):
                plan = U.transaction_plan(base / number)['plan']
                provider.guard.ledger_evidence().check_impact(plan['impact'])
            if getattr(args, 'choice', None):
                require(args.resume, '选择须指定续做事务')
                if isinstance(provider, Maintenance):
                    provider.plan = plan
                return provider.choose(base / number, args.choice, args.confirm)
            return proceed(target, PACKAGE, base / number, provider, bool(args.rollback))
    if args.old_package:
        old = args.old_package.resolve()
        require(old.is_dir() and not U.inside(old, target) and not U.inside(target, old)
                and not (old / 'MANIFEST.json').is_symlink(), '原包须在项目外')
    merges = {}
    for arg in args.merged:
        name, _, source = arg.partition('=')
        require(U.safe(name) and name not in merges and source and not U.inside(Path(source), target),
                '合并稿须为项目外独立文件')
        merges[name] = read_file(Path(source))
        require(merges[name] is not None, '找不到合并稿')
    def preflight():
        report = U.check(target, PACKAGE, args.old_package, merges=merges, recovery=base,
                         include=getattr(args, 'include', ()), exclude=getattr(args, 'exclude', ()))
        if report['transactions'] and isinstance(provider, Maintenance):
            provider.untouched = False
        if getattr(provider, 'person', None):
            for item in report['impact']['items']:
                if item.get('authority') is None:
                    item['authority'] = provider.person
            provider.guard.ledger_evidence().check_impact(report['impact'])
            report['plan_digest'] = U.plan_digest(report)
        return report
    if args.apply is not None and isinstance(provider, Maintenance):
        provider.untouched = True
    plan = preflight()
    if args.apply is None:
        return plan
    verify_package(PACKAGE)
    require(plan['eligible'], '；'.join(plan['blockers']))
    tx = base / secrets.token_hex(16)
    with provider.exclusive(target, tx):
        plan = preflight()
        require(plan['eligible'], '；'.join(plan['blockers']))
        require(plan['task_database'] != '已发现' or plan['paused'], '先排空并按本人原话暂停')
        stopped = provider.stopped(plan)
        require(stopped['paused'] and stopped['exclusive'], '未证实独占')
        if plan.get('trusted_review_required'):
            stopped['credentials'] = sibling('upgrade_legacy').credentials(target, plan['installed'])
        final = U.digest([plan['plan_digest'], stopped])
        if args.apply != final:
            return dict(final=final, stopped=stopped, page=U.page(plan))
        review = stopped.get('credentials') if plan.get('trusted_review_required') else None
        if review:
            require(not review['active'] and not review['pending'], '请先撤销活动会话并对账未决调用。用 --stop 停过或被强行结束的运行会留下活动会话，'
                    '确认已停后在项目根目录逐个执行：python3 -B -c "import sys; sys.path.insert(0, \'matrix/orchestration/tools\'); '
                    'import platform_api; platform_api.revoke_run(\'.\', \'<运行号>\')"')
        approval = provider.approve(final)
        require(approval['digest'] == final and approval['quote'] == '按清单升级' and approval['person'], '缺项目决定人确认')
        tx.mkdir(mode=0o700, parents=True)
        if review:
            vault = provider.credential_vault(tx)
            require(not U.inside(vault, base) and not U.inside(vault, PACKAGE), '凭据库须独立保全')
            sibling('tool_gateway').review_ledger(target, before=review, vault=vault)
        try:
            saved = backup(target, PACKAGE, tx, plan)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            # Only discard an empty transaction. Never remove a staged backup.
            with suppress(OSError):
                tx.rmdir()
            raise
        current = preflight()
        require(current['eligible'], '；'.join(current['blockers']))
        require(current['plan_digest'] == plan['plan_digest'], '停点变化，重取最终页')
        steps = plan_steps(target, PACKAGE, tx, plan, saved, merges, approval, stopped)
        doc = dict(transaction=tx.name, plan=plan, stopped=stopped, approval=approval, backup=saved, steps=steps)
        write(tx / 'plan.json', encode(doc))
        log(tx, 'prepared', digest=U.digest(doc))
        return proceed(target, PACKAGE, tx, provider)


def summary(provider, result):
    tx = provider.transaction
    plan = provider.plan
    reverse = result.get('event') == 'restored'
    version = plan.get('installed' if reverse else 'candidate')
    current = None
    with suppress(OSError, *U.INVALID):
        current = U.read(provider.root / U.RECEIPT)['package']
    if current and version and current != version:  # 对早已退回的事务再退一次，不能照旧计划报版本
        return '这次没有改动，项目现在是 ' + current + '。'
    lines = [('已退回 ' if reverse else '已升到 ') + version + '。'] if version else []
    follow = result.get('followup', result)
    if not reverse:
        count = follow.get('count')
        if 'remaining' in follow:
            count = len(follow['remaining'])
        if count is not None:
            lines.append(f'补件 {count} 件。')
    if follow.get('stopped'):
        lines.append('项目仍暂停，请先选择补件方式。')
    elif 'tasks' in plan.get('ledgers', {}):
        with suppress(OSError, RuntimeError, sqlite3.Error, *U.INVALID):
            pm = sibling('pm_tasks')
            with pm.session(provider.root, readonly=True) as db:
                paused = pm.platform.paused(pm.api(), db)
            lines.append('项目仍暂停，需由人手动恢复。' if paused else '项目未暂停，无需手动恢复。')
    elif reverse or follow.get('released'):
        lines.append('项目未暂停，无需手动恢复。')
    if not reverse:
        lines.append('请开新会话，重读入口。')
    if (tx / 'backup').is_dir():
        lines.append('备份在 ' + str(tx / 'backup'))
    return '\n'.join(lines)


def stop_message(args, provider):
    import shlex
    target = args.target.resolve()
    base = args.backup_dir or target.parent / (target.name + '.matrix-upgrade')
    tx = provider.transaction
    if tx:
        try:
            rows, _ = journal(tx)
            doc = U.transaction_plan(tx)
            if (rows and rows[0]['digest'] == U.digest(doc) and doc['plan']['target'] == str(target)
                    and doc['transaction'] == tx.name and rows[-1]['event'] not in ('restored', 'released')
                    and (any(row['event'] in ('intent', 'done', 'migrating', 'host') for row in rows)
                         or (target / 'management/upgrade' / tx.name / 'active.json').is_file())):
                state = '新版已经装好，项目还没放开' if rows[-1]['event'] in ('verified', 'choice') else '项目停在半路'
                return state + '。续做或退回可用以下命令：\n' + '\n'.join(
                    command(target, PACKAGE, tx, action, args.person)
                    for action in ('resume', 'rollback'))
        except (OSError, *U.INVALID):
            pass
    if provider.untouched:
        return '项目内容没有改动，还是原来的版本。'
    return '没能核实项目有没有改动，请查看状态：\n' + shlex.join([
        'python3', '-I', '-B', str(PACKAGE / U.TOOLS / 'upgrade.py'), '--target', str(target),
        '--backup-dir', str(base), '--status'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', type=Path, required=True)
    parser.add_argument('--old-package', type=Path)
    parser.add_argument('--backup-dir', type=Path)
    parser.add_argument('--with', dest='include', action='append', default=[], metavar='专家', help='装这个专家，可重复，all 为全部')
    parser.add_argument('--without', dest='exclude', action='append', default=[], metavar='专家', help='不装或去掉这个专家，可重复')
    parser.add_argument('--merged', action='append', default=[])
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--apply')
    modes.add_argument('--resume')
    modes.add_argument('--rollback')
    modes.add_argument('--status', action='store_true')
    parser.add_argument('--person')
    parser.add_argument('--choice', choices=('甲', '乙'))
    parser.add_argument('--confirm')
    parser.add_argument('--stopped')
    parser.add_argument('--quote')
    parser.add_argument('--guard-config', action='append', default=[])
    args = parser.parse_args()
    if args.choice and not args.resume:
        parser.error('098 选择须带 --resume 和事务号')
    provider = None if args.status else Maintenance(args.person, args.stopped, args.quote, args.guard_config)
    if args.stopped and (args.apply or args.rollback or args.resume):
        provider.inst.outside_host_session(provider.guard, '升级决定')
    try:
        result = execute(args, provider)
    except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as error:
        if provider and (provider.untouched is not None or provider.transaction):
            sys.exit('升级停止：' + str(error) + '\n' + stop_message(args, provider))
        raise
    if provider and (result.get('event') in ('verified', 'restored') or 'released' in result):
        print(summary(provider, result))
    print(U.page(result) if 'schema' in result else json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as error:
        sys.exit('升级停止：' + str(error))
