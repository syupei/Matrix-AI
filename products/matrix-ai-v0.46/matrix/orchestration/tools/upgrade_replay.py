"""Replay installed gates in disposable, independently authenticated trees."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from urllib.parse import unquote, urlparse

BASE = 'matrix/base/tools/'
ADAPTERS = {'0.38': 'legacy', '0.40': 'chain', '0.41': 'anchor',
            '0.42': 'guard', '0.42.1': 'guard', '0.43': 'store', '0.44': 'store', '0.45': 'store', '0.46': 'store'}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree(root):
    return {str(p.relative_to(root)): sha(p) for p in root.rglob('*') if p.is_file()}


def prepare(project, package, new):
    root = project.root.parent / ('new' if new else 'old')
    shutil.copytree(project.root, root)
    manifest = project.manifest if new else project.release
    paths = project.mapped(manifest['files'] if new else project.release_files)
    if new:
        for rel in project.report['changes']['remove']:
            (root / rel).unlink()
    source = package if new else project.old
    for rel, expected in (manifest['files'] if new else project.release_files).items():
        if not project.inst.managed(rel):
            continue
        for name in {project.inst.target_path(rel, d) for d in project.dirs}:
            path = root / name
            if source and ((not new and name.endswith('.py'))
                           or (new and name not in project.report['changes']['preserve'])):
                data = (source / rel).read_bytes()
                if hashlib.sha256(data).hexdigest() != expected:
                    raise ValueError('包文件已变：' + rel)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            if new and name in project.merges:
                if name not in project.report['changes']['custom_common'] + project.report['changes']['custom_both']:
                    raise ValueError('非法合并稿')
                path.write_bytes(project.merges[name])
            if (name.endswith(('.py', '.json')) and (not path.is_file() or sha(path) != expected)):
                raise ValueError('需可信原包 ' + manifest['package'] + '：' + name)
    if new:
        # installed_rules reads the receipt. Supply the proposed inventory, never a
        # false validation event, protected-write entry or business confirmation.
        for name in project.merges.keys() - paths.keys():
            if name not in project.report['changes']['custom_both'] + project.report['changes']['custom_common']:
                raise ValueError('非法合并稿')
            (root / name).write_bytes(project.merges[name])
        entries, experts = project.report['entry_map'], project.report['builtin_experts']['rows']
        for name, directory in entries.items():
            path = root / name
            content = path.read_bytes().decode()
            block = project.inst.block(manifest['package'], directory, project.inst.chosen_experts(experts)).rstrip('\n')
            if '\r\n' in content.partition(project.inst.BEGIN)[2].partition(project.inst.END)[0]:
                block = block.replace('\n', '\r\n')
            path.write_bytes(project.inst.update_entry(content, block).encode())
        managed = dict(skills_dirs=project.dirs,
                       files=[dict(path=p, sha256=sha(root / p)) for p in sorted(paths)])
        receipt = dict(project.receipt, package=manifest['package'], entries=sorted(entries), managed=managed, experts=experts)
        (root / 'management/install-receipt.json').write_text(json.dumps(receipt))
    for p in (root / 'matrix').rglob('*'):
        if p.suffix.lower() in ('.py', '.pyc', '.pth', '.so', '.pyd', '.dylib') and str(p.relative_to(root)) not in paths:
            raise ValueError('代码树有额外文件')
    if new and any(v['state'] == 'migrate' for v in project.report['ledgers'].values()):
        migrate_copy(root, project.report['ledgers'])
    return root


def migrate_copy(root, ledgers):
    load(Path(__file__).with_name('upgrade_legacy.py')).migrate_copy(root, ledgers)


def run(root, version, jobs, *, original=None):
    lock = root / "management/.project-ledger.lock"
    lock.touch(exist_ok=True)
    before = tree(root)
    try:
        proc = subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--worker'],
                              cwd=root, env={}, input=json.dumps([version, jobs, original]).encode(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError('子进程超时') from error
    if tree(root) != before:
        raise RuntimeError('试算改动了副本')
    if proc.returncode:
        raise RuntimeError('子进程异常：' + proc.stderr.decode(errors='replace').splitlines()[-1][:240]
                           if proc.stderr else '重放中断')
    result = json.loads(proc.stdout)
    if result.keys() != jobs.keys():
        raise RuntimeError('重放分母不符')
    return result


def compare(project, package):
    try:
        old = run(prepare(project, package, False), project.release['package'], project.jobs)
    except RuntimeError:
        if project.release['package'] == 'matrix-ai/0.38':
            project.report['refusals'].append('原版登记或引用核验失败。')
        raise
    try:
        new = run(prepare(project, package, True), project.manifest['package'], project.jobs,
                  original=project.original_receipt)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        project.report['unverifiable'].append('目标重放失败：' + str(error))
        new = {}
    return old, new


def read_only(root):
    library = Path(os.__file__).resolve().parent
    def audit(event, args):
        if event == 'os.mkdir' and Path(args[0]).is_dir():
            return
        if event in ('os.remove', 'os.rename', 'os.mkdir', 'os.rmdir', 'os.link', 'os.symlink',
                     'os.chmod', 'os.truncate', 'subprocess.Popen', 'os.system', 'socket.connect'):
            raise PermissionError('重放禁止写入或外调')
        if event == 'open':
            path, mode, flags = args
            if isinstance(path, int):
                return
            path = Path(os.fsdecode(path)).resolve()
            if path == root / "management/.project-ledger.lock":
                return
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                raise PermissionError('重放禁止封存')
            if root not in path.parents and library not in path.parents and str(path) not in ('/dev/null', '/etc/localtime'):
                raise PermissionError('禁止回读副本外文件')
        if event == 'exec':
            path = Path(args[0].co_filename)
            if path.is_absolute() and library not in path.parents and root / 'matrix' not in path.parents:
                raise PermissionError('禁止加载用户代码')
        if event == 'sqlite3.connect':
            uri = str(args[0])
            path = Path(unquote(urlparse(uri).path)).resolve()
            if root not in path.parents or 'mode=ro' not in uri:
                raise PermissionError('重放只开副本只读库')
    sys.addaudithook(audit)


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Gates:
    def __init__(self, root, version, *, current=False):
        self.root = root
        self.adapter = ADAPTERS[version.split('/')[-1]]
        # 现场复核只加载调用者随包代码，双版重放才使用验过的隔离树。
        code = Path(__file__).resolve().parents[2] if current else root / 'matrix'
        self.tools = code / 'orchestration/tools'
        self.pm = load(self.tools / 'pm_tasks.py')
        self.ev = load(code / 'base/tools/review_evidence.py')
        self.gate = self.pm.admission.load_gate()
        original = self.gate.check
        def historical(*args, **kwargs):
            kwargs['seal'] = False
            return original(*args, **kwargs)
        self.gate.check = historical
        self.pm.admission.load_gate = lambda: self.gate
        self.db = None
        self.tasks = {}
        if (root / 'management/runtime/tasks.sqlite3').is_file():
            self.db = self.pm.connect(root, readonly=True)
            self.db.execute('PRAGMA trusted_schema=OFF')
            self.pm.config(self.db)
            self.tasks = self.pm.task_map(self.db)
            self.pm.current_gates(root, self.db, self.tasks)
            self.events = self.db.execute('SELECT * FROM events ORDER BY seq').fetchall()
        if (root / 'management/project-identity.json').exists() and self.adapter != 'legacy':
            self.ev.project_chain(root)

    def single_reply(self, key, data):
        # Only project records are evidence. Never dereference transcript_path.
        ev = self.ev
        grant, decision, receipt = data['grant'], data['decision'], data['receipt']
        if not receipt or receipt.get('run_id') != grant.get('run_id'):
            raise KeyError('答复缺对应接单')
        original = {k: v for k, v in receipt.items() if k not in ('closed_at', 'handoff', 'handoff_result')}
        version = ev.digest(original)
        ref = decision['transcript_ref']
        # 0.42、0.42.1、0.43 只留整条消息摘要，原卡可以带前后文。
        # 原版授予时逐行验卡。以独立授权中的展示号、整份接单版本、
        # 范围、点名及一次性答复键交叉核证，不用裸卡重算整条消息。
        entry = load(self.tools / 'host_entry.py')
        card = entry.single_card(original)
        guard = entry.guard()
        if (not data['protected'] or not re.fullmatch('[0-9a-f]{64}', decision['display_sha256'])
                or not grant['evidence'] or not grant['nonce']
                or not isinstance(grant['display_id'], str) or not grant['display_id'].strip()
                or not isinstance(grant['reply_id'], str) or not grant['reply_id'].strip()
                or guard.card_problem(card)
                or not (guard.display_confirmer(card) == receipt['confirmer'] == decision['person'] == grant['person']
                        and grant['person'])):
            raise KeyError('展示摘要、点名或授予证据不符')
        if not (grant['id'] == data['record']['grant'] == 'grant-' + key[:32]
                and key == ev.digest([receipt['transcript_path'], grant['reply_id']])
                and ref == dict(path=receipt['transcript_path'], message_id=grant['reply_id'])
                and grant['decision'] == decision['id'] == ev.digest(ref)
                and receipt['outcome'] == 'received' and receipt['writes_business']
                and all(grant[k] == receipt[k] for k in ('host', 'session', 'paths', 'work_revision'))
                and grant['receipt'] == grant['version'] == decision['version'] == version
                and grant['paths'] == decision['scope'] and decision['decision'] == 'confirm'
                and decision['role'] == 'same_instance' and decision['stage'] == 'write'
                and decision['display_id'] == grant['display_id']
                and grant['display_id'] != grant['reply_id'] == decision['message_id']
                and ev.reply_words(decision['quote']) in {ev.reply_words(w) for w in ev.CONFIRM_WORDS}):
            raise KeyError('接单、版本、展示、授权与答复决定无法对应')

    def attention(self, key, data):
        root, ev = self.root, self.ev
        refs = data['review_receipts']
        if not refs:
            raise ValueError('已答未绑定，不得补签')
        verify = getattr(ev, 'verify_registered_bundle', ev.verify_bundle)
        if self.adapter != 'legacy':
            for item in (data['display_bundle'], data['response_bundle']):
                ev.registered_project_ref(root, item, 'bundle')
        shown, display = verify(root, data['display_bundle'])
        replied, response = verify(root, data['response_bundle'])
        source = dict(source=data['response'], response_id=data.get('response_id'))
        ownership = {} if self.adapter == 'legacy' else dict(project_id=ev.project_identity(root)['project_id'])
        if (data['id'] != key or data['seconds'] is None or data['response_identity'] != source
                or data['context']['request_id'] != key or data['context']['scope'] != data['scope']
                or data['context']['task_id'] != data['task_id']
                or display['context'] != dict(data['context'], **ownership)
                or response['context'] != dict(source, **ownership)
                or ev.response_message(replied, data['response'], source['response_id']) != data['response_message']
                or data['response_ref'] != ev.ref(replied, data['response'])):
            raise ValueError('请求、展示与答复不符')
        display_ref = ev.ref(shown, data['display'])
        response_ref = dict(data['response_ref'], response_id=source['response_id'],
                            message_sha256=ev.digest(data['response_message']))
        # 原版允许同一展示与答复换名再绑定。同名重试只返回原回执。
        first, people = None, set()
        for ref in refs:
            binding = self.attention_receipt(key, ref)
            if (binding['request_id'] != key or any(k not in binding or binding[k] != v
                    for k, v in display['context'].items())
                    or binding['display'] != display_ref or display_ref['sha256'] != data['displayed_sha256']
                    or binding['response'] != response_ref or binding['quote'] != data['response_message']):
                raise ValueError('确认回执与答复不符')
            person = binding['person']
            if person in people or (first is not None and binding != dict(first, person=person)):
                raise ValueError('同一请求的回执重复或除确认人外还有差异')
            people.add(person)
            first = first or binding

    def attention_receipt(self, key, ref):
        root, ev = self.root, self.ev
        base, bundle = root, ref
        if self.adapter == 'legacy':
            prefix = 'management/review-sources/' + key + '/'
            if not ref['path'].startswith(prefix):
                raise ValueError('旧确认来源不符')
            base, bundle = root / prefix, dict(ref, path=ref['path'][len(prefix):])
        else:
            ev.registered_project_ref(root, ref, 'bundle')
        _, manifest = ev.verify_bundle(base, bundle)
        binding = ev.check_review_binding(manifest['context'])
        ev.verify_response_registration(base, binding)
        if self.adapter != 'legacy':
            options = {} if self.adapter == 'chain' else dict(resume=binding.get('purpose') == 'resume')
            ev.verify_human_receipt(root, ref, authority_db=self.db, **options)
        return binding

    def check(self, item):
        source, data, ref, key = (item[k] for k in ('source', 'data', 'ref', 'key'))
        root, ev, db, pm = self.root, self.ev, self.db, self.pm
        if source == 'bundle':
            getattr(ev, 'verify_registered_bundle', ev.verify_bundle)(root, ref)
        elif source == 'stage' or (source in ('delivery', 'release', 'intake', 'tone', 'display') and data.get('state_path')):
            view, manifest = ev.stage_receipt(root, ref)
            if item['identity']['purpose'] != 'stage':
                state = json.loads(ev.file(view, manifest['context']['state_path']).read_bytes())
                context = manifest['context'].get('task_context')
                if source == 'tone':
                    self.gate.tone.confirmed_contract(view, state['tone_contract'], registry_root=root)
                elif source == 'intake':
                    self.gate.tone.practice.intake.check(view, state, phase='complete', registry_root=root,
                                                        historical=True, task_context=context)
                elif source in ('delivery', 'release', 'display'):
                    options = dict(historical=True) if self.adapter in ('guard', 'store') else {}
                    registry = self.gate.profession_registry(root, state['role'])
                    self.gate.tone.practice.delivery.check(view, state, registry, authority=root,
                                                          task_context=context, **options)
                else:
                    self.gate.check(view, state, conversation=False, registry_root=root, seal=False)
        elif source == 'human':
            _, manifest = ev.verify_bundle(root, ref)
            binding = manifest['context']
            ev.verify_response_registration(root, binding)
            options = {} if self.adapter in ('legacy', 'chain') else dict(resume=binding.get('purpose') == 'resume')
            ev.verify_human_receipt(root, ref, authority_db=db, **options)
        elif source == 'p1_connection':
            ev.checked_p1_connection(root, db, data)
        elif source == 'direction_sample':
            if not data.get('closed'):
                raise ValueError('方向未关闭')
            ev.resolve_p1_source(root, db, data['confirmation_receipt'])
        elif source == 'tasks':
            if not pm.effective_done(self.tasks[key], self.tasks):
                raise ValueError('任务或依赖未有效完成')
        elif source == 'input_admission':
            latest = pm.admission.ref_latest(pm.integrity.records(db, 'input_admission'))
            if (latest[data.get('source_id', data['path'])]['id'] != key or data['state'] != 'admitted'
                    or pm.integrity.file_hash(pm.api(), root, data['path']) != data['sha256']):
                raise ValueError('未接入、已过期或成果变化')
        elif source in ('input', 'release', 'delivery'):
            task = self.tasks[data.get('task_id', key)]
            issues = pm.admission.production_issues(pm.api(), root, db, task, self.tasks, phase='entry')
            if issues or (source != 'input' and not pm.effective_done(task, self.tasks)):
                raise ValueError('接入或交付条件未满足：' + str(issues)[:180])
        elif source in ('instance', 'expert_validation'):
            experts = load(self.tools / 'expert_packages.py')
            if source == 'expert_validation':
                name, version = key.split('/')
                base, manifest = experts.read(pm.api(), root, dict(id=name, version=version))
                experts.current_validation(pm.api(), root, base, manifest, db=db)
                return
            pinned = data['expert']
            identity = {k: pinned[k] for k in ('id', 'version')}
            options = {} if self.adapter in ('legacy', 'chain') else dict(db=db)
            actual = experts.binding(pm.api(), root, data['profession'], identity, **options)
            if not data.get('unbound') and actual != pinned:
                raise ValueError('实例固定摘要不符')
            if hasattr(experts, 'inventory') and db is not None:
                packages = experts.inventory(pm.api(), root, db)['packages']
                row = next((p for p in packages if all(p[k] == v for k, v in identity.items())), None)
                if not row or row['advice'] != '继续用':
                    raise KeyError('专家清单与派工判定不一致')
        elif source == 'binding' and ref:
            _, manifest = ev.verify_bundle(root, ref)
            ev.verify_response_registration(root, manifest['context'])
        elif source == 'reply' and item['identity']['purpose'] == 'single_write':
            self.single_reply(key, data)
        elif source == 'reply' and item['identity']['purpose'] == 'human_attention':
            self.attention(key, data)
        elif source in ('binding', 'reply'):
            raise ValueError('未封存，不得沿用')
        else:
            raise KeyError('缺可验证的消费口')


def task_version(task, source):
    # 下一步也会递增 work_revision。输入按实际接入依据绑定，交付与完成另核工作版本和成果。
    fields = ('id', 'parent', 'owner', 'executor', 'goal', 'inputs', 'outputs', 'criteria', 'source',
              'admitted_inputs', 'intake_review_id', 'stage_transition', 'practice_stage',
              'dependencies', 'completion_requires', 'artifact_digests')
    if source != 'input':
        fields += ('work_revision', 'evidence', 'review', 'human_review', 'practice_completion',
                   'practice_receipt', 'delivery_records', 'handed_output_sha256', 'release')
    return {k: task[k] for k in fields if k in task}


def check_task_version(gates, item, task):
    source, obj, key = item['source'], item['object'], item['task']
    version = task_version(task, source)
    if 'task_version' in item:
        expected = item['task_version']
        if gates.ev.digest(version) != expected or ('id' in obj and obj != dict(id=key, sha256=expected)):
            raise ValueError('补件任务用途版本变化')
        return
    # 既有附件的整行摘要只定位当时的原记录。不能凭当前行自行补签缺失的历史。
    anchor = item.get('task_digest')
    if not anchor and 'id' in obj:
        anchor = obj.get('sha256')
    if not anchor or ('id' in obj and obj != dict(id=key, sha256=anchor)):
        raise ValueError('缺补件任务原版本')
    for row in reversed(gates.events):
        if row['task_id'] != key or not row['after_data']:
            continue
        original = json.loads(row['after_data'])
        if gates.ev.digest(original) == anchor and task_version(original, source) == version:
            return
    raise ValueError('补件任务用途版本变化')


def recheck(root, item, receipt):
    root = Path(root).resolve()
    if not any((root / 'management/upgrade').glob('*/active.json')):
        return _recheck(root, item, receipt)
    # 乙只复核本事务已提交的真实补件，普通只验、入场与封存均无此上下文。
    ev = load(Path(__file__).resolve().parents[2] / 'base/tools/review_evidence.py')
    state = ev.maintenance(root, reviewing=True)
    tx = state['generation']
    ev.require(state['mode'] == 'supplement' and item in state['impact']['items']
               and any(row['action'] == 'submitted' and row['item'] == item['id'] and ev.proof_ref(row) == receipt
                       for row in ev.supplement_proofs(root, tx)), '缺本次补件提交留底')
    ev.verified_review(root, ev.supplement_context(tx, item), receipt)
    token = ev._shared.stage_recheck.set((root, tx))
    try:
        return _recheck(root, item, receipt)
    finally:
        ev._shared.stage_recheck.reset(token)


def _recheck(root, item, receipt):
    # 登记新引用和后续消费均重放。重放期间本项仍按受限处理。
    source, key = item['source'], item['key']
    if item.get('team') and not (root / 'management/runtime/tasks.sqlite3').is_file():
        raise ValueError('缺原团队库，不能重放')
    if source == 'input' and not (root / 'management/runtime/tasks.sqlite3').exists():
        load(Path(__file__).resolve().parents[2] / 'base/tools/review_evidence.py').verify_ref(root, item['object'])
        return
    gates = Gates(root, 'matrix-ai/0.44', current=True)
    try:
        pm, ev = gates.pm, gates.ev
        obj = item['object']
        if 'path' in obj:
            ev.verify_ref(root, obj)
        if source == 'reply':
            if item['purpose'] != 'human_attention' or gates.db is None:
                raise ValueError('旧写权须重新接单和授权')
            key = ev.verify_bundle(root, receipt)[1]['context']['request_id']
            record = pm.integrity.records(gates.db, 'human_attention')[key]
            if receipt not in record['review_receipts']:
                raise ValueError('补件未更新回执')
            gates.attention(key, record)
            return
        if source in ('human', 'binding'):
            obj = receipt
        data = {}
        if item.get('stage'):
            data = ev.verify_bundle(root, obj)[1]['context']
        elif source in ('tasks', 'input', 'delivery', 'release'):
            key = item['task']
            task = gates.tasks.get(key)
            if task is None:
                raise ValueError('缺原任务，不能重放')
            check_task_version(gates, item, task)
            issues = pm.admission.production_issues_impl(pm.api(), root, gates.db, task, gates.tasks, phase='entry')
            if issues:
                raise ValueError('接入或交付条件未满足：' + str(issues)[:180])
            if source != 'input':
                task['_current_gate'] = False
                pm.current_gates(root, gates.db, gates.tasks, gate_ids=[key])
                if not pm.effective_done(task, gates.tasks):
                    raise ValueError('任务或依赖未有效完成')
            return
        elif source in ('input_admission', 'instance', 'direction_sample', 'p1_connection'):
            data = pm.integrity.records(gates.db, source)[key]
            if 'id' in obj and obj != dict(id=key, sha256=ev.digest(data)):
                raise ValueError('补件对象版本变化')
        gates.check(dict(source=source, key=key, data=data, ref=obj, identity=dict(purpose=item['purpose'])))
    finally:
        if gates.db is not None:
            gates.db.close()


def worker():
    version, jobs, original = json.load(sys.stdin)
    root = Path.cwd()
    legacy = load(Path(__file__).with_name('upgrade_legacy.py')) if version == 'matrix-ai/0.38' else None
    read_only(root)
    if original is not None:
        # 只读子进程仅服务一棵树。模拟清单留给规则读取，准用仍以原字节逐项对守卫留底。
        ev = load(root / BASE / 'review_evidence.py')
        ev._shared.trial_receipt.set((root, original.encode('utf-8')))
        ev.maintenance_history(root, ev.maintenance(root))
    gates = Gates(root, version)
    if legacy:
        legacy.verify_original(root, gates.ev)
    results = {}
    for key, item in jobs.items():
        try:
            gates.check(item)
            results[key] = dict(result=True, reason=item['source'] + ' 核验通过')
        except (ValueError, gates.pm.TaskError) as error:
            reason = str(error).replace(str(root), '.')
            unavailable = any(word in reason for word in ('重放禁止', '禁止回读', '禁止加载', 'No such file or directory'))
            results[key] = dict(result=None if unavailable else False, reason=reason[:240])
        except (OSError, KeyError, TypeError, IndexError, AttributeError, sqlite3.Error) as error:
            results[key] = dict(result=None, reason=type(error).__name__ + ' ' + str(error).replace(str(root), '.')[:180])
    print(json.dumps(results))


if __name__ == '__main__' and sys.argv[1:] == ['--worker']:
    worker()
