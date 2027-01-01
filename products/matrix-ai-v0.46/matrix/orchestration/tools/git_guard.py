"""受管入口的 Git 判定与流水。没有独立的命令行发证入口。"""
from contextlib import contextmanager, ExitStack
import importlib.util
import json
import os
from pathlib import Path
import re
import tempfile
import time

_spec = importlib.util.spec_from_file_location('git_transaction', Path(__file__).with_name('git_transaction.py'))
tx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tx)
require = tx.require
REGISTER = '请由本人在会话外的终端给安装命令加 --git-control on 登记或重认，再自检'
BOOK = 'management/write-control/git/operations.json'
PENDING = ('执行中', '结果待核')
IDENTIFIER = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,80}')
QUERY = set('diff log show status grep blame describe ls-files ls-tree rev-parse rev-list cat-file show-ref '
            'merge-base for-each-ref name-rev shortlog version help'.split())


def direct(name, args):
    if name.startswith('git-') or name == 'git.exe':
        return True
    if name != 'git':
        return False
    while args and args[0] in ('--no-pager', '--paginate', '-p', '--literal-pathspecs', '--no-optional-locks'):
        args = args[1:]
    if args[:1] == ['-C'] and len(args) > 2 and args[1] and not re.search(r'[$`*?{}]', args[1]):
        args = args[2:]
    if not args or any(re.search(r'[$`*?{}]', word) for word in args):
        return True
    if args[0] == 'config' and args[1:2] in (['--get'], ['--get-all'], ['--list'], ['--get-regexp']):
        return False
    return (args[0] not in QUERY | {'add', '--version', '--help'} or '--no-verify' in args or
            any(word.startswith(('--output', '--exec-path', '--git-dir', '--config-env')) for word in args))


def blocked(g, root, command, paths, cwd):
    choice = g.read(root / g.RECEIPT, {}).get('guard', {}).get('git', {})
    if choice.get('disabled') and g.protected_writes(root).get(g.RECEIPT) == g.sha(root / g.RECEIPT):
        return False
    def internal(path):
        return '.git' in g.folded_path(path).parts or '.git' in g.folded_path(path.resolve()).parts
    if any(internal(p) for p in paths):
        return True
    if not command:
        return False
    if g.shell_programs(command, git=True):
        return True
    words = g.shell_tokens(command) or []
    if any(re.match(r'GIT_(?:DIR|WORK_TREE|INDEX_FILE|CONFIG\w*|OBJECT_DIRECTORY)=', w) for w in words):
        return True
    if words and words[0] in g.READ_SHELL and g.read_only_words(words) and not re.search('[<>;&|]', command):
        return False
    return (any(internal(cwd / w) for w in words if w and '\0' not in w and len(w.encode()) < 1024
                and ('.git' in w.casefold() or len(w.encode()) < 240 and (cwd / w).is_symlink())) or
            bool(re.search(r'(?:^|[\s/])install\.py\b.*--git-control\b', command)))


def folder_for(g, root, label):
    registry = g.read(root / g.ROOTS, {})
    require(label == 'project' or label in registry.get('business', {}), '未登记业务根')
    folder = g.ledger_evidence().root_reference(root, label + ':.')[1]
    require(folder == root or g.scope(root, folder, {}) == 'business', '根登记为非业务')
    return folder


def heads(top):
    return tx.read(top, 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads').splitlines()


def registration(g, root, enabled, previous, change=None):
    disabled = change == 'off' if change else previous.get('disabled', False)
    if previous and not change and previous.get('enabled') == enabled:
        return previous
    trees = {}
    if enabled and not disabled:
        for label in ['project', *g.read(root / g.ROOTS, {}).get('business', {})]:
            try:
                folder = folder_for(g, root, label)
                if not any((p / '.git').exists() for p in (folder, *folder.parents)):
                    continue
                mark, top, _, _ = tx.fingerprint(folder, g)
                trees[label] = dict(mark=mark, baseline=heads(top), capability=tx.probe(top))
            except (ValueError, OSError, TypeError, KeyError):
                trees[label] = dict(error='工作树或钩子待核')
    return dict(enabled=enabled, disabled=disabled, generation=previous.get('generation', 0) + 1, trees=trees,
                notice=('Git 代办保护未生效' if disabled or not enabled else
                        '人工照旧。脚本直推或宿主未接通可能不留记录。旧 Git 部分受控，提交后才核，推送须终核。'))


DRAFT = '登记目录文稿'
STORAGE = '拒绝，未写入记录。请恢复存储后按原号核对实际引用'
RESTORE = '拒绝，未写入记录。请先从可信备份恢复保护留底和相符的 Git 流水，再按原号核实'


def sealed_copy(g, root, seal):
    pending = root / g.STATE / 'git-operations.next'
    if seal and pending.exists():
        require(pending.resolve() == pending and pending.is_file() and pending.stat().st_nlink == 1, RESTORE)
        if g.sha(pending) == seal:
            return pending


def publish_sealed(g, root, seal):
    # 调用方持项目锁。只有留底已选中、且内容完全相符的暂存本可以完成中断的替换。
    pending = sealed_copy(g, root, seal)
    if pending:
        path = root / BOOK
        require(path.resolve() == path, RESTORE)
        os.replace(pending, path)


def book(g, root):
    path = root / BOOK
    seal = g.protected_writes(root).get(BOOK)
    require(path.resolve() == path and (not path.exists() or path.is_file() and path.stat().st_nlink == 1),
            'Git 流水路径异常')
    source = sealed_copy(g, root, seal) or path
    raw = source.read_bytes() if source.exists() else None
    require((tx.digest(raw) if raw is not None else None) == seal, 'Git 流水未登记或被改动')
    return json.loads(raw) if raw is not None else {}


@contextmanager
def edit(g, root):
    try:
        ev = g.ledger_evidence()
        with ev.project_lock(root):
            ev.maintenance(root)
            previous = g.protected_writes(root).get(BOOK)
            publish_sealed(g, root, previous)
            rows = book(g, root)
            yield rows
            data = json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()
            path = root / BOOK
            path.parent.mkdir(parents=True, exist_ok=True)
            pending = root / g.STATE / 'git-operations.next'
            with tempfile.NamedTemporaryFile(dir=pending.parent, delete=False) as stream:
                try:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.replace(stream.name, pending)
                finally:
                    Path(stream.name).unlink(missing_ok=True)
            # 留底是发布点。未追加时原流水仍完整，已追加但尚未替换时按留底复原。
            digest = tx.digest(data)
            try:
                # 上一次追加若停在行中间，先隔开残行，避免吞掉下一条完整留底。
                with (root / g.WRITES).open('a+b') as log:
                    if log.tell():
                        log.seek(-1, os.SEEK_END)
                        if log.read() != b'\n':
                            log.write(b'\n')
                g.record_write(root, BOOK, digest, 'git_guard')
                with (root / g.WRITES).open('rb') as log:
                    os.fsync(log.fileno())
                require(g.protected_writes(root).get(BOOK) == digest and g.sha(pending) == digest, RESTORE)
                os.replace(pending, path)
            except OSError:
                try:
                    # 追加已可见但同步或替换报错，原账还在时追加原摘要，不能留下准行依据。
                    if g.protected_writes(root).get(BOOK) == digest and g.sha(path) == previous:
                        g.record_write(root, BOOK, previous, 'git_guard')
                        with (root / g.WRITES).open('rb') as log:
                            os.fsync(log.fileno())
                    book(g, root)
                except (OSError, ValueError):
                    raise tx.Refusal(RESTORE) from None
                raise
    except OSError:
        raise tx.Refusal(STORAGE) from None


def state(row, status, **fields):
    row.update(status=status, **fields)
    row.setdefault('events', []).append(dict(at=time.time_ns(), status=status, **fields))


def readback(g, root, key, *, unknown=False):
    with g.ledger_evidence().project_lock(root):
        row = book(g, root).get(key)
        require(row, '没有受管入口登记的操作')
        result = dict(id=key, status=row['status'], reason=row.get('reason'), result=row.get('result'))
        if row['status'] == '拟办':
            result['card'] = card(row)
        elif row['status'] == '结果待核':
            result['card'] = recovery_card(g, root, row, unknown)
        elif unknown and row['status'] == '执行中':
            with activity(g, root, row['plan']['repo'], row.get('lock') or [], unknown=True) as (_, identity):
                if identity is None:
                    result['card'] = recovery_card(g, root, row, True)
        return result


def recovery_card(g, root, row, unknown):
    identity = row['identity']
    nonce = g.status(root, identity['host'], identity['session']).get('nonce')
    plan = row['plan']
    scope = dict(action='git_operation', id=plan['id'], version=tx.digest([row, nonce]),
                 operation='结为未知，原号不可续' if unknown else (
                     '仅核实本地提交' if plan['kind'] == 'commit' else '仅查询原目的地并核实结果'),
                 destination=plan.get('destination'), ref=plan['ref'], target=plan.get('new', row.get('allowed')))
    if unknown and row['status'] == '执行中':
        scope['operation'] = '执行锁原件不可核，请本人确认业务 Git 已结束。结为未知，原号不可续'
    return '\n'.join([scope['operation'], '确认人：' + plan['confirmer'], '同意就回：确认，可继续',
                      json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(',', ':'))])


def card(row):
    p = row['plan']
    label = {'commit': '采用所列版本并提交到本地', 'contact': '只查询该目的地的全部引用',
             'push': '核准所列历史并推送到该目的地'}[p['kind']]
    scope = dict(action='git_operation', **p)
    return '\n'.join([label, '确认人：' + p['confirmer'], '同意就回：确认，可继续',
                      json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(',', ':'))])


def check_session(g, root, event, owner):
    host, session = event['host'], event['session']
    require(event['event'] == 'PreToolUse' and g.actor(event)['kind'] == 'main' and event.get('call')
            and not g.child_session_findings(host, session), '仅受管主会话可代办')
    require(not (root / g.STOP).exists(), '停工待核')
    probe = g.status(root, host, session)
    require({'main', 'shell'}.issubset(probe.get('passed', [])) and probe.get('nonce') and not probe.get('protection_failed')
            and event.get('transcript') and probe.get('transcript_path') == event['transcript']
            and g.frontdesk_binding(root, host, event['raw']) == (session, event['transcript']),
            '宿主未接通或自检过期')
    require(IDENTIFIER.fullmatch(owner), '确认人须为项目人员号')
    people = g.read(root / 'management/people.json', None)
    require(people is None or any(person['id'] == owner and 'project' in person.get('decides', [])
                                  for person in people['people']), '确认人无项目决定权')
    principal = None
    if (root / g.TASK_DB).is_file():
        api = g.load_entry().api()
        require(not api.run_session(root, host, session), '工作会话不能登记决定')
        principal = api.frontdesk_principal(root, host, session)
    return dict(host=host, session=session, nonce=probe['nonce'], principal=principal,
                generation=g.ledger_evidence().maintenance(root).get('generation'))


def answer(g, root, event, row, text=None):
    text = text or card(row)
    shown, reply, reason = g.load_entry().latest_answer(root, event['host'], event['session'],
                                                       event['transcript'], text.splitlines()[-1], card=text)
    require(not reason and reply['evidence'] != g.PROGRAM_LABEL and shown['text'].strip() == text
            and reply['person'] == row['plan']['confirmer'],
            '缺本次操作的有权原答')
    return dict(display=shown['id'], reply=reply['id'], person=reply['person'], evidence=reply['evidence'],
                version=tx.digest(text))


def repository(g, root, label):
    receipt = root / g.RECEIPT
    raw = receipt.read_bytes() if receipt.is_file() else b''
    require(raw and g.protected_writes(root).get(g.RECEIPT) == tx.digest(raw), '安装登记未核实')
    settings = json.loads(raw)['guard'].get('git', {})
    require(settings.get('enabled') and not settings.get('disabled'), 'Git 代办保护未生效。' + REGISTER)
    folder = folder_for(g, root, label)
    tree = settings['trees'].get(label, {})
    require(tree.get('mark'), '工作树登记待核。' + REGISTER)
    previous = tree['mark'].get('program')
    require(previous, 'Git 程序登记缺失。' + REGISTER)
    current = tx.program(previous, REGISTER)
    mark, top, private, common = tx.fingerprint(folder, g, current)
    require(mark['identity'] == tree['mark']['identity'], '工作树登记待核。' + REGISTER)
    require(mark == tree['mark'], '钩子或执行型配置改变，请重认')
    require(tx.read(top, 'rev-parse', '--is-shallow-repository') == 'false' and
            not (common / 'info/grafts').exists() and not tx.read(top, 'for-each-ref', 'refs/replace'),
            '历史不全或被替换')
    return folder, top, private, tree, tx.digest([settings['generation'], mark, tx.digest(raw)])


@contextmanager
def single_records(g, root):
    require((root / g.SINGLE).is_file(), '缺任务链')
    with g.ledger_evidence().project_lock(root), g.single_store(root).session(readonly=True) as db:
        db.begin(immediate=False)
        receipts = {r['task_id']: r for (raw,) in db.fetch_all('single.receipts') if (r := json.loads(raw))}
        grants = [json.loads(raw) for (raw,) in db.fetch_all('single.grants')] if db.has_table('write_grants') else []
        stops = [json.loads(raw) for (raw,) in db.fetch_all('single.stops')]
        yield db, receipts, grants, stops


def single(g, root, name, item, adopt, disposition, pinned):
    ev = g.ledger_evidence()
    with single_records(g, root) as (db, receipts, grants, stops):
        for receipt in receipts.values():
            run = receipt['run_id']
            if (receipt['outcome'] != 'received' or not receipt.get('writes_business') or
                    receipt.get('handoff') and not receipt.get('closed_at') or
                    any(s['run_id'] == run for s in stops)):
                continue
            original = {k: v for k, v in receipt.items() if k not in ('handoff', 'handoff_result', 'closed_at')}
            for grant in reversed(grants):
                if grant['run_id'] != run or grant.get('superseded_by') or grant['project'] != str(root):
                    continue
                if pinned and grant['id'] != pinned['grant']:
                    continue
                _, base, relative = ev.root_reference(root, name)
                target = base / relative
                original_name = g.grant_output_names(root, grant, [target]).get(str(target))
                if not original_name:
                    continue
                if grant['revoked'] and not (receipt.get('closed_at') and grant.get('revoked_at') == receipt['closed_at']):
                    continue
                decision = json.loads(db.fetch_one('single.decision', grant['decision'])[0])
                for record in (receipt, grant, decision):
                    ev.check_generation(root, record)
                if not (decision.get('revoked') is False and decision['decision'] == 'confirm'
                        and decision['version'] == grant['version'] == ev.digest(original)
                        and decision['scope'] == grant['paths'] == receipt['paths']
                        and grant['freeze_generation'] == sum(s['task_id'] == receipt['task_id'] for s in stops)):
                    continue
                if not receipt.get('closed_at') and not grant.get('consumed'):
                    if not g.single_live_grant(root, db, grant, [target],
                                               g.status(root, grant['host'], grant['session'])):
                        continue
                # 仅已核提交的密封流水可提供历史版本，授权和任务效力仍查现账。
                proof = pinned['output'] if pinned else grant.get('outputs', {}).get(original_name, {})
                if adopt == run and disposition.get('disposition') == '纳入重审':
                    source = '外部成果经审采用'
                elif (item['after'] and proof.get('sha256') == item['after']['sha256']
                      and proof['run_id'] == run and proof['grant_id'] == grant['id']
                      and grant['at_ns'] <= proof['written_at_ns']):
                    source = '获权成果'
                else:
                    continue
                return dict(task=receipt['task_id'], run=run, revision=grant['work_revision'], source=source,
                            grant=grant['id'], decision=grant['decision'], proof=tx.digest(proof), output=proof,
                            observation=disposition.get('observation') if source != '获权成果' else None)
    raise tx.Refusal('缺任务链或成果版本不符：' + name)


def dispositions_for(g, root):
    ev = g.ledger_evidence()
    workspace = g.load_pm().admission.load_gate().tone.practice.intake.workspace
    audit = workspace.audit_business_changes(root, ev, refs=()) if (root / workspace.WRITE_BASELINE).is_file() else {}
    require(not audit.get('未核全'), '业务根或处置账未核全')
    return {(r['root'], r['path']): r for r in audit.get('卡外写入', [])}


def evidence(g, root, folder, plan, *, historical=False):
    ev = g.ledger_evidence()
    dispositions = dispositions_for(g, root)
    for item in plan['changes']:
        name = ev.relative_reference(plan['repo'], folder, folder / item['path'])
        row = dispositions.get((plan['repo'], item['path']), {})
        require(row.get('disposition') != '登记弃用', '成果已弃用：' + name)
        pinned = item['proof'] if historical else None
        team = (root / g.TASK_DB).is_file()
        require(not team or item['after'], '团队删除缺审定依据')
        # 文稿没有写权记录，版本由提交确认卡上的摘要认定。
        if pinned.get('source') == DRAFT if historical else g.in_draft_root(root, folder / item['path']):
            proof = dict(source=DRAFT)
        elif team:
            proof = g.load_entry().api().git_output(root, name, item['after']['sha256'], pinned=pinned)
        else:
            proof = single(g, root, name, item, plan['adopt'], row, pinned)
        require(item.get('proof', proof) == proof, '任务或采用版已变')
        item['proof'] = proof


def external(g, root, folder, label, differences):
    items = [item for diff in differences for item in diff]
    if not items:
        return
    dispositions = dispositions_for(g, root)
    paths = {folder / i['path'] for i in items}
    versions = {i['after']['sha256'] for i in items if i['after']}
    if (root / g.TASK_DB).is_file():
        g.load_entry().api().git_external(root, paths, versions)
    elif (root / g.SINGLE).is_file():
        with single_records(g, root) as (_, receipts, grants, stops):
            closed = {r['run_id']: r.get('closed_at') for r in receipts.values()}
            stopped = {s['run_id'] for s in stops}
            for grant in grants:
                run = grant['run_id']
                if (run not in stopped and not grant.get('superseded_by') and
                        (not grant['revoked'] or closed.get(run) and closed[run] == grant.get('revoked_at'))):
                    continue
                require(not g.grant_output_names(root, grant, paths) and
                        not any(p['sha256'] in versions for p in grant.get('outputs', {}).values()),
                        '入口外历史含冻结、撤权或换版成果')
    for item in items:
        row = dispositions.get((label, item['path']))
        require(not row or row['disposition'] == '纳入重审', '入口外版本待处置或已弃用')


def history(g, root, folder, plan, rows):
    for commit in plan['commits']:
        receipts = [r for r in rows.values() if r.get('result') == commit['oid']
                    and r['plan']['kind'] == 'commit' and r['plan']['repo'] == plan['repo']]
        verified = [r for r in receipts if r['status'] == '已核成功' and r.get('tree') == commit['tree']]
        found = next((r for r in verified if commit['parents'] ==
                      ([r['plan']['old']] if r['plan']['old'].strip('0') else [])), None)
        if found:
            evidence(g, root, folder, found['plan'], historical=True)
            commit['receipt'] = found['plan']['id']
        else:
            require(not verified, '历史提交父对象已变')
            require(not receipts and not any(r['plan']['kind'] == 'commit' and r['status'] in ('结果待核', '结为未知')
                            and commit['oid'] in (r.get('result'), r.get('allowed')) for r in rows.values()),
                    '未经核对的提交不可推送')
            external(g, root, folder, plan['repo'], commit['differences'])
            commit['receipt'] = None


def available(rows, key, label):
    require(not any(k != key and r['plan']['repo'] == label and r['status'] in PENDING
                    for k, r in rows.items()), '有执行中或结果待核操作，请按原号核实')


def propose(g, root, event, args):
    label, key = args.repo, args.id
    identity = check_session(g, root, event, args.confirmer)
    require(not args.adopt or IDENTIFIER.fullmatch(args.adopt), '采用须指定实际运行号')
    plan = dict(id=key, repo=label, confirmer=args.confirmer, adopt=args.adopt,
                remote=args.remote, accept=args.accept_history, kind='contact' if args.remote else 'commit')
    with g.ledger_evidence().project_lock(root):
        prior = book(g, root).get(key)
    if prior and prior['status'] not in (*PENDING, '拟办', '已批准'):
        require(all(prior['plan'].get(k) == v for k, v in plan.items() if k != 'kind'), '同号异参')
        return
    folder, top, private, tree, generation = repository(g, root, label)
    plan['generation'] = generation
    if args.remote:
        require(not args.adopt, '推送不能代签采用')
        require(tree['capability']['push'], '未证推送终核能力')
        ref, new = tx.branch(top, tree['mark']['size'])
        plan.update(ref=ref, new=new, destination=tx.destination_id(tx.destination(top, args.remote)))
    else:
        plan.update(tx.staged(g, root, folder, top, private, tree['mark']['size']))
        evidence(g, root, folder, plan)
    with edit(g, root) as rows:
        available(rows, key, label)
        for prior in rows.values():
            old = prior['plan']
            if prior['status'] == '结为未知' and old['repo'] == label:
                require(not (args.remote and old.get('destination') == plan['destination']
                             and old.get('new') == plan['new'] or not args.remote and old.get('index') == plan['index']),
                        '未知结果不可重复办理')
        if key in rows:
            require(rows[key]['request'] == tx.digest(plan), '同号异参')
            return
        row = rows[key] = dict(plan=plan, request=tx.digest(plan), identity=identity, call=event['call'])
        state(row, '拟办')


class MissingLock(tx.Refusal):
    pass


LOCK_REMEDY = ('执行锁原件不可核，保留占位。请本人核实业务 Git 已结束，按原号用 --inspect unknown '
               '取得处置卡，取得有权原答后用 --unknown 结为未知')


def busy(expected):
    return tx.Refusal('原号在途，不得重发，执行进程仍占用' if expected is not None else
                      '执行锁被其他进程占用，本次未领取，请稍后重试')


@contextmanager
def lock_file(g, root, label, kind, expected):
    path = root / g.STATE / ('git-' + kind + '-' + tx.digest(label) + '.lock')
    require(path.resolve() == path, '执行锁路径异常')
    flags = os.O_RDWR | os.O_NOFOLLOW | (0 if expected is not None else os.O_CREAT)
    try:
        handle = os.open(path, flags, 0o600)
    except FileNotFoundError:
        raise MissingLock(LOCK_REMEDY) from None
    with os.fdopen(handle, 'r+b') as stream:
        fd = stream.fileno()
        info = os.fstat(fd)
        identity = [info.st_dev, info.st_ino]
        if expected is not None and (identity != expected or info.st_nlink != 1):
            raise MissingLock(LOCK_REMEDY)
        require(info.st_nlink == 1, '执行锁路径异常')
        yield fd, identity


@contextmanager
def execution_lock(g, root, label, expected=None):
    import fcntl
    with lock_file(g, root, label, 'execution', expected) as (fd, identity):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise busy(expected) from None
        yield fd, identity
        # 正常返回时业务进程已收回。中断时只关闭自己的描述符。
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def activity(g, root, label, expected=None, *, unknown=False):
    """原件用于核身份。另核执行者和业务 Git 是否仍在，原件丢失也不跳过这两项。"""
    import fcntl
    with ExitStack() as stack:
        identities, descriptors = {}, {}
        # R1 只登记了主锁，业务 Git 与执行者共持它。
        previous = expected if isinstance(expected, dict) else {'execution': expected}
        for kind in ('execution', 'owner', 'process'):
            if expected is not None and kind not in previous:
                continue
            mark = previous.get(kind)
            try:
                lock = (execution_lock(g, root, label, mark) if kind == 'execution'
                        else lock_file(g, root, label, kind, mark))
                fd, identities[kind] = stack.enter_context(lock)
                if kind == 'owner':
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif kind == 'process':
                    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.lockf(fd, fcntl.LOCK_UN)
                descriptors[kind] = fd
            except MissingLock:
                if not unknown:
                    raise
            except (BlockingIOError, PermissionError):
                raise busy(expected) from None
        if expected is None:
            yield (descriptors['owner'], descriptors['process']), identities
        else:
            yield None, identities if identities == previous else None


def claim(g, root, event, key, row, approval, lock):
    with edit(g, root) as rows:
        available(rows, key, row['plan']['repo'])
        require(rows[key] == row and row['status'] == '拟办', '操作已占用')
        require(not any(r.get('execution') == event['call'] and r['identity'] == row['identity']
                        for r in rows.values()), '调用已使用')
        state(rows[key], '已批准', approval=approval, execution=event['call'], expires=time.time_ns() + 30_000_000_000)
    with edit(g, root) as rows:
        current = rows[key]
        available(rows, key, row['plan']['repo'])
        require(current['status'] == '已批准' and current['execution'] == event['call'], '操作已占用')
        if time.time_ns() > current['expires']:
            state(current, '已撤销', reason='未领许可过期')
            return False
        state(current, '执行中', lock=lock, started=False)
    return True


def context(g, root, event, row, *, recovery=False):
    p = row['plan']
    identity = check_session(g, root, event, p['confirmer'])
    expected = row['identity']
    if recovery:
        expected = dict(expected, nonce=identity['nonce'])
    require(identity == expected, '代次或宿主绑定已变')
    folder, top, private, tree, generation = repository(g, root, p['repo'])
    require(generation == p['generation'], '安装代次已变')
    url = tx.destination(top, p['remote']) if p['remote'] else None
    if url:
        require(tx.destination_id(url) == p['destination'], '推送目的地已变')
    return folder, top, private, tree, url


def perform(g, root, event, row, approval, locks):
    plan = row['plan']
    key, kind = plan['id'], plan['kind']
    folder, top, private, tree, url = context(g, root, event, row)
    size = tree['mark']['size']
    capability = tree['capability']['push' if url else 'commit']
    if url:
        require(tx.branch(top, size) == (plan['ref'], plan['new']), '本地分支已变')
        outgoing = tx.outgoing(g, root, folder, top, url, plan['ref'], plan['new'])
        outgoing["repo"] = plan["repo"]
        with g.ledger_evidence().project_lock(root):
            prior = book(g, root)
        history(g, root, folder, outgoing, prior)
        with edit(g, root) as rows:
            current = rows[key]
            require(current['status'] == '执行中', '操作已结')
            if kind == 'contact':
                current['plan'].update(outgoing, kind='push')
                current['contact'] = approval
                if outgoing['old'] == plan['new']:
                    state(current, '已核成功', result=plan['new'], reason='已存在，未新推')
                else:
                    state(current, '拟办')
                return
            require(all(plan[k] == v for k, v in outgoing.items()), '远端已变，须重列范围')
            require(plan['accept'] or all(c['receipt'] for c in outgoing['commits']), '有未接纳的本地历史')
    else:
        actual = tx.staged(g, root, folder, top, private, size)
        actual['repo'], actual['adopt'] = plan['repo'], plan['adopt']
        evidence(g, root, folder, actual)
        require(all(plan[k] == v for k, v in actual.items()), '暂存、树或分支已变')
    require(answer(g, root, event, row) == approval, '操作决定已变')
    context(g, root, event, row)
    checked = {}

    def verify(words, lines):
        if not url:
            if words in (['aborted'], ['committed']):
                return
            if lines == ['0' * size + ' ' + '0' * size + ' AUTO_MERGE']:
                return
            require(words in (['preparing'], ['prepared']) and len(lines) == 1, '引用事务形状不符')
            old, new, ref = lines[0].split()
            require(old == plan['old'] and ref == ('HEAD' if words == ['preparing'] else plan['ref']),
                    '引用或旧值不符')
            if words == ['preparing']:
                checked['preparing'] = new
                return
            require(checked.get('preparing') == new, '引用事务对象已变')
            obj = tx.oid(new, size)
            actual_tree = tx.verify_commit(top, plan, obj)
        else:
            require(words == [tx.digest(plan['remote']), tx.digest(url)] and
                    lines == [' '.join([plan['ref'], plan['new'], plan['ref'], plan['old']])],
                    '实际推送清单或目的地不符')
            obj, actual_tree = plan['new'], None
        require(not checked.get('allowed'), '重复回调')
        if url:
            require(tx.digest(tx.remote_refs(top, url, size)) == plan['refs'], '远端范围已变')
        context(g, root, event, row)
        require(answer(g, root, event, row) == approval, '操作决定已变')
        if url:
            history(g, root, folder, plan, prior)
        else:
            evidence(g, root, folder, plan)
        with edit(g, root) as rows:
            current = rows[key]
            require(current['status'] == '执行中' and current['approval'] == approval and current['plan'] == plan,
                    '占位或授权已变')
            state(current, '执行中', allowed=obj, tree=actual_tree, stage='pre-push' if url else 'prepared')
        checked['allowed'] = obj

    with tx.prepared(top, bool(url), capability, verify, locks, tree['mark']['program']) as execution:
        context(g, root, event, row)
        with edit(g, root) as rows:
            state(rows[key], '执行中', started=True, capability=capability)
        result = tx.execute(top, plan, url, capability, execution)
    allowed = checked.get('allowed')
    if url:
        try:
            actual = tx.remote_refs(top, url, size).get(plan['ref'], '0' * size)
        except (tx.Refusal, OSError):
            if result.refusal:
                raise tx.Refusal(result.refusal + '。远端末态未核，请按原号查询') from None
            raise
        if allowed and actual == plan['new']:
            status, reason = '已核成功', '目标已达'
        elif actual == plan['old'] and result.returncode and (getattr(result, 'hook_refused', False) or
                b'[remote rejected]' in result.stdout):
            status, reason = '已核未成', '钩子或远端拒绝'
        else:
            status, reason = '结果待核', '保护未证或回执不明'
        actual_tree = None
    else:
        if not capability:
            tx.program(tree['mark']['program'], REGISTER)
        ref, actual = tx.branch(top, size)
        actual_tree = None
        if result.returncode and actual == plan['old'] and ref == plan['ref']:
            status, reason = '已核未成', '钩子、签名或引用事务拒绝'
        elif ref != plan['ref'] or capability and actual != allowed or result.returncode:
            status, reason = '结果待核', '保护未证或回执不明'
        else:
            try:
                actual_tree = tx.verify_commit(top, plan, actual)
                status, reason = '已核成功', '已提交未推' if capability else '部分受控，提交后回读一致，已提交未推'
            except tx.Refusal:
                status, reason = '结果待核', '已进本地分支、未经核对，禁止代推'
        if not capability:
            tx.program(tree['mark']['program'], REGISTER)
    if result.refusal:
        reason = result.refusal
        if status == '已核成功':
            status = '结果待核'
    with edit(g, root) as rows:
        if rows[key]['status'] == '已核成功':
            return  # 原号已按实际引用结算，迟到回执不能覆盖。
        require(rows[key]['status'] == '执行中', '占位已变')
        state(rows[key], status, result=actual, tree=actual_tree, reason=reason, exit_code=result.returncode)
    if status != '已核成功':
        raise tx.Refusal(reason)


def recover(g, root, event, row, *, unknown=False):
    require(row['status'] in PENDING, '原号已结算或尚未执行')
    context(g, root, event, row, recovery=True)
    if row['status'] == '执行中':
        with activity(g, root, row['plan']['repo'], row.get('lock') or [], unknown=unknown) as (_, identity):
            if identity is None:
                return row  # 不宣称已退出，不转待核，不发结算卡。只有原答可结未知。
            with edit(g, root) as rows:
                current = rows[row['plan']['id']]
                require(current == row, '占位已变')
                state(current, '结果待核', reason='执行已中断，请按原号核实或由有权人处置')
                return current
    return row


def settle(g, root, event, row):
    plan = row['plan']
    if plan['kind'] == 'commit':
        require(row['status'] in PENDING and row.get('stage') == 'prepared' and row.get('allowed'),
                '缺可信结算依据，保留占位。请核实现场，无法查明时用 --inspect unknown 取得处置卡')
        _, top, _, tree, _ = context(g, root, event, row, recovery=True)
        authority = None
        if check_session(g, root, event, plan['confirmer']) != row['identity']:
            authority = answer(g, root, event, row, recovery_card(g, root, row, False))
        ref, obj = tx.branch(top, tree['mark']['size'])
        require((ref, obj) == (plan['ref'], row['allowed']) and tx.verify_commit(top, plan, obj) == row['tree'],
                '本地分支不在准行目标，保留待核')
        with edit(g, root) as rows:
            require(rows[plan['id']] == row, '占位已变')
            state(rows[plan['id']], '已核成功', reason='按原号核实已提交未推', result=obj, query=authority)
        return
    require(row['status'] in PENDING and plan['kind'] == 'push' and row.get('allowed') == plan['new'],
            '缺可信结算依据，保留占位。请核实现场，无法查明时用 --inspect unknown 取得处置卡')
    _, top, _, tree, url = context(g, root, event, row, recovery=True)
    try:
        require(check_session(g, root, event, plan['confirmer']) == row['identity'] and
                answer(g, root, event, row) == row['approval'], '缺原目的地查询权')
    except tx.Refusal:
        authority = answer(g, root, event, row, recovery_card(g, root, row, False))
        with edit(g, root) as rows:
            require(rows[plan['id']] == row, '占位已变')
            state(rows[plan['id']], '结果待核', query=authority, query_call=event['call'])
            row = rows[plan['id']]
    actual = tx.remote_refs(top, url, tree['mark']['size']).get(plan['ref'])
    require(actual == plan['new'], '远端不在目标，保留待核')
    with edit(g, root) as rows:
        require(rows[plan['id']] == row, '占位已变')
        state(rows[plan['id']], '已核成功', reason='按原号核实目标已达', result=actual)


def inspect_status(g, root, label):
    _, top, _, tree, _ = repository(g, root, label)
    return tx.index_status(top, tree['mark']['size'])


def action(g, root, event, args):
    key = args.id
    claimed = False
    try:
        require(IDENTIFIER.fullmatch(key), '操作号无效')
        if args.step == 'git-plan':
            if args.inspect == 'status':
                inspect_status(g, root, args.repo)
                return
            if not args.inspect:
                propose(g, root, event, args)
                return
        with g.ledger_evidence().project_lock(root):
            row = book(g, root).get(key)
        require(row, '缺本次计划')
        if args.step == 'git-plan':
            if row['status'] == '执行中':
                recover(g, root, event, row, unknown=args.inspect == 'unknown')
            return
        if args.unknown or args.settle:
            row = recover(g, root, event, row, unknown=args.unknown)
        if args.unknown:
            try:
                decision = answer(g, root, event, row, recovery_card(g, root, row, True))
            except tx.Refusal as error:
                if row['status'] == '执行中':
                    raise tx.Refusal(str(error) + '。' + LOCK_REMEDY) from None
                raise
            with edit(g, root) as rows:
                require(rows[key] == row, '占位已变')
                state(rows[key], '结为未知', disposition=decision, resolution_call=event['call'])
            return
        if args.settle:
            settle(g, root, event, row)
            return
        if row['status'] == '已批准' and time.time_ns() > row['expires']:
            with edit(g, root) as rows:
                require(row == rows[key], '操作已占用')
                state(rows[key], '已撤销', reason='未领许可过期')
            return '未领许可过期'
        if row['status'] != '拟办':
            require(row['status'] not in PENDING, '原号在途，不得重发，请按原号核实占用')
            require(row['status'] == '已核成功', '操作已占用或已结束，请按原号核实')
            return
        context(g, root, event, row)
        approval = answer(g, root, event, row)
        with activity(g, root, row['plan']['repo']) as (locks, identity):
            claimed = claim(g, root, event, key, row, approval, identity)
            require(claimed, '未领许可过期')
            perform(g, root, event, row, approval, locks)
    except Exception as error:
        reason = str(error) if isinstance(error, tx.Refusal) else '代办依据或存储不可核，拒绝'
        if claimed:
            try:
                with edit(g, root) as rows:
                    current = rows[key]
                    if current['status'] == '执行中':
                        if isinstance(error, tx.NotStarted):
                            state(current, '拒绝', started=False, reason=reason)
                        elif not current.get('started') and reason == '原钩子无法并存':
                            reason += '，业务 Git 未启动。请维护原钩子后重新验证并另列计划'
                            state(current, '拒绝', stage='钩子冲突', reason=reason)
                        else:
                            state(current, '结果待核' if current.get('started') else '拒绝', reason=reason)
            except Exception:
                return RESTORE if reason == RESTORE else STORAGE
        return reason


def observations(g, root):
    """只比登记过的本地分支，不推测操作者或推送结果。"""
    settings = g.read(root / g.RECEIPT, {}).get('guard', {}).get('git', {})
    if not settings.get('enabled') or settings.get('disabled'):
        return {}
    result = {}
    for label in settings['trees']:
        try:
            _, top, _, _, _ = repository(g, root, label)
            result[label] = heads(top)
        except (OSError, ValueError, KeyError, TypeError):
            result[label] = None
    return result


def delivery(g, root):
    if not (root / BOOK).exists() and not g.read(root / g.RECEIPT, {}).get('guard', {}).get('git', {}).get('trees'):
        return []
    with g.ledger_evidence().project_lock(root):
        rows = book(g, root)
        settings = g.read(root / g.RECEIPT, {}).get('guard', {}).get('git', {})
    notes = []
    pushed = {r['result'] for r in rows.values() if r['status'] == '已核成功' and r['plan']['kind'] == 'push'}
    for key, row in rows.items():
        if row['status'] == '结为未知':
            notes.append(f'{key} 结为未知，原操作不可续')
        if row['status'] in PENDING:
            notes.append(f'{key} 结果待核，勿重发')
        if row['status'] == '已核成功' and row['plan']['kind'] == 'commit' and row['result'] not in pushed:
            notes.append(f"{key} 已提交，未见代推回执 {row['result']}")
    for label, actual in observations(g, root).items():
        if actual is None:
            notes.append(label + ' 登记或引用未核')
            continue
        expected = dict(line.split() for line in settings['trees'][label]['baseline'])
        for row in sorted(rows.values(), key=lambda r: r['events'][-1]['at']):
            p = row['plan']
            if p['repo'] == label and p['kind'] == 'commit' and row['status'] == '已核成功':
                expected[p['ref']] = row['result']
        current = dict(line.split() for line in actual)
        for ref in sorted(expected.keys() | current.keys()):
            if expected.get(ref) != current.get(ref):
                notes.append(f"{label} {ref} 入口外变化 {expected.get(ref, '无')} → {current.get(ref, '无')}，来源及外推情况未知")
    return notes
