"""Project facts, resource eligibility, and closure checks; task and evidence records remain authoritative."""
import html
import hashlib
import re
import unicodedata
import json

READ_OPS = {'project', 'closure_check', 'incidents'}
RESOURCE_KINDS = {'person', 'device', 'supplier', 'budget', 'procurement'}


def resource_issues(t, cfg):
    catalog = cfg.get('project_meta', {}).get('resources')
    if catalog is None:
        return []  # Existing string resources retain their exclusive-lock meaning.
    return ['resource pending: ' + rid if rid not in catalog or catalog[rid]['status'] == 'pending'
            else 'resource unavailable: ' + rid for rid in t['resources']
            if rid not in catalog or catalog[rid]['status'] != 'available']


def exclusive(t, cfg):
    catalog = cfg.get('project_meta', {}).get('resources', {})
    return {r for r in t['resources'] if catalog.get(r, {}).get('exclusive', True)}


def reservations(pm, tasks, cfg, gates, held):
    """Greedy deterministic reservation among eligible planned tasks; never reserves for a blocked task."""
    reserved, blocked = {}, {}
    for t in sorted(tasks.values(), key=lambda t: (t.get('order', 10**6), t['created_at'], t['id'])):
        if t['state'] != 'planned' or t.get('awaiting') or gates.get(t['id']) or held.get(t['id']) or pm.reasons(t, tasks, cfg):
            continue
        need = exclusive(t, cfg)
        owners = sorted({reserved[r] for r in need if r in reserved})
        if owners:
            blocked[t['id']] = ['resource queued behind: ' + ','.join(owners)]
        else:
            reserved.update({r: t['id'] for r in need})
    return blocked


def validate(pm, value):
    pm.require(isinstance(value, dict) and set(value) <= {'revision', 'project_type', 'goals', 'resources', 'closure', 'source', 'recorded_by'}, 'unknown project fields')
    if 'project_type' in value:
        pm.require(pm.nonempty(value['project_type']), 'project_type required')
    goals = value.get('goals', [])
    pm.require(isinstance(goals, list), 'goals must be a list')
    ids = set()
    for g in goals:
        pm.require(isinstance(g, dict) and set(g) <= {'id', 'target', 'owner', 'state', 'evidence', 'measurement'}, 'unknown goal fields')
        pm.require(all(pm.nonempty(g.get(k)) for k in ['id','target','owner']), 'goal ID, target and evidence owner required')
        pm.require(g['id'] not in ids, 'duplicate goal ID'); ids.add(g['id'])
        pm.require(g.get('state') in {'pending','met','not_met'} and pm.strings(g.get('evidence')), 'goal state/evidence required')
        pm.require(g['state'] == 'pending' or (g['evidence'] and pm.nonempty(g.get('measurement'))), 'measured outcome needs evidence and observation')
    if 'resources' in value:
        pm.require(isinstance(value['resources'], dict), 'resources must map IDs to facts')
        for rid, r in value['resources'].items():
            pm.require(pm.nonempty(rid) and isinstance(r, dict) and set(r) <= {'kind','exclusive','status','owner','evidence','note'}, 'unknown resource fields')
            pm.require(r.get('kind') in RESOURCE_KINDS and type(r.get('exclusive')) is bool, 'resource kind and exclusive boolean required')
            pm.require(r.get('status') in {'available','pending','unavailable'} and pm.strings(r.get('evidence')), 'resource status and evidence list required')
            pm.require(r['status'] != 'available' or bool(r['evidence']), 'availability needs recorded facts; unknown stays pending')
    if 'closure' in value:
        c = value['closure']
        pm.require(isinstance(c, dict) and set(c) <= {'accepted', 'handoffs', 'pending', 'lessons'}, 'unknown closure fields')
        pm.require(pm.strings(c.get('accepted')), 'accepted task IDs required')
        for key in ['handoffs','pending','lessons']:
            pm.require(isinstance(c.get(key, []), list), key + ' must be a list')
        for entry in c.get('handoffs', []) + c.get('pending', []):
            pm.require(isinstance(entry, dict) and set(entry) <= {'task_id','receiver','next_action','evidence'}, 'handoff fields: task_id,receiver,next_action,evidence')
            pm.require(all(pm.nonempty(entry.get(k)) for k in ['task_id','receiver','next_action']) and pm.strings(entry.get('evidence')) and entry['evidence'], 'handoff needs recipient, next action and evidence')
        for lesson in c.get('lessons', []):
            pm.require(isinstance(lesson, dict) and set(lesson) == {'observation','conditions','evidence'} and pm.nonempty(lesson['observation'])
                       and pm.nonempty(lesson['conditions']) and pm.strings(lesson['evidence']) and lesson['evidence'], 'lesson needs observed facts, conditions and evidence')


def closure_check(pm, cfg, tasks):
    meta = cfg.get('project_meta', {})
    c = meta.get('closure', {})
    issues = []
    accepted = set(c.get('accepted', []))
    work = {k:t for k,t in tasks.items() if t['parent'] is None and t.get('kind') != 'stage' and t['state'] not in pm.RETIRED}
    finished = {k for k,t in work.items() if pm.effective_done(t, tasks)}
    if not work: issues.append('no registered delivery scope')
    if accepted != finished: issues.append('accepted scope must match current verified completed top-level work')
    if not accepted: issues.append('accepted scope missing')
    for key, expected in [('handoffs', accepted), ('pending', set(work) - finished)]:
        rows = c.get(key, [])
        ids = [r['task_id'] for r in rows]
        if len(ids) != len(set(ids)) or set(ids) != expected:
            issues.append(key + ' must cover exactly the applicable registered tasks')
    if not meta.get('goals'): issues.append('business goals and evidence status not recorded')
    if not meta.get('project_type'): issues.append('project type not recorded')
    return dict(ready=not issues, scope='registered_tasks_only', issues=issues, accepted=sorted(accepted), unfinished=sorted(set(work)-finished),
                business_pending=[g['id'] for g in meta.get('goals', []) if g['state']=='pending'],
                note='仅核对已登记任务；关闭前仍需对照项目简报与未结事项来源补齐遗漏及接手责任。收尾不等于业务目标已达成，也不自动开始持续运营')


def view(pm, cfg, tasks):
    meta = cfg.get('project_meta', {})
    work = [t for t in tasks.values() if t['parent'] is None and t.get('kind') != 'stage']
    return dict(revision=meta.get('revision',0), project_type=meta.get('project_type'),
        route_gap=bool(meta.get('project_type') and meta['project_type'] != 'product_development'),
        route_note='本包仅提供产品研发路线；其他类型登记所需专业与路线缺口，不套用产品基线流程',
        task_progress=pm.counts(work,tasks),
        delivery_acceptance={t['id']:dict(state=t['state'], current=pm.effective_done(t,tasks), evidence=t['evidence']) for t in work if t['state'] not in pm.RETIRED},
        business_results=meta.get('goals', []), resources=meta.get('resources', {}),
        resource_recording_gaps=sorted({rid for t in work for rid in t['resources']} - set(meta.get('resources', {}))),
        closure=closure_check(pm,cfg,tasks))


def execute(pm, root, db, cmd):
    db = pm.integrity._ledger.as_session(db)
    if cmd['op'] in INCIDENT_WRITES or cmd['op'] == 'incidents':
        return incident(pm, root, db, cmd)
    cfg, tasks = pm.config(db), pm.task_map(db)
    pm.current_gates(root, db, tasks)
    if cmd['op'] in {'closure_check', 'project'}:
        result = view(pm,cfg,tasks) if cmd['op'] == 'project' else closure_check(pm,cfg,tasks)
        pending = unreviewed(pm, db)
        desk = cfg.get('frontdesk_actor')
        if desk and cmd.get('actor') == desk:
            pending = [{k:row[k] for k in ('id','severity','impact','handoff')} for row in pending]
        elif 'actor' in cmd and not may_read_incidents(pm, root, db, cmd):
            pending = []
        if pending:
            result.get('closure', result)['unreviewed_incidents'] = pending
        return result
    pm.require(cmd['actor'] == cfg['pm_actor'], 'PM records project facts')
    old = cfg.get('project_meta', {})
    pm.require(cmd.get('expected_revision') == old.get('revision',0), 'stale project revision')
    pm.require(pm.nonempty(cmd.get('source')), 'actual source of project facts required')
    changes = cmd.get('changes')
    pm.require(isinstance(changes, dict) and changes and set(changes) <= {'project_type','goals','resources','closure'}, 'unknown project changes')
    pm.require(not any(t.get('closure') and t['state']=='done' for t in tasks.values()), 'reopen closure milestone before changing project facts')
    value = dict(old, **changes, revision=old.get('revision',0)+1, source=cmd['source'], recorded_by=cmd['actor'])
    validate(pm,value)
    cfg['project_meta'] = value
    db.apply('tasks.update_config', pm.canon(cfg))
    return view(pm,cfg,tasks)


def markdown(pm,cfg,tasks):
    data = view(pm,cfg,tasks)
    esc = lambda s: html.escape(str(s)).replace('\n',' ')
    p = data['task_progress']
    text = '\n## 项目结果\n\n项目类型：' + esc(data['project_type'] or '未登记') + '\n'
    if data['route_gap']: text += data['route_note'] + '\n'
    text += f"\n任务进度：顶层工作完成 {p['done']}/{p['total']}；不把完成比例当业务结果。\n\n交付验收：\n"
    for tid,a in data['delivery_acceptance'].items(): text += '- ' + esc(tid) + ('：当前验收有效' if a['current'] else '：尚未验收或需复核') + '\n'
    if data['resource_recording_gaps']:
        text += '\n资源事实待登记：' + esc('、'.join(data['resource_recording_gaps'])) + '。任务引用或排队结果不代表资源状态、来源与采购条件已登记。\n'
    text += '\n业务结果：\n'
    for g in data['business_results']:
        text += '- ' + esc(g['target']) + '：' + {'pending':'待证据','met':'已记录达标证据','not_met':'已记录未达标证据'}[g['state']] + '；证据责任人 ' + esc(g['owner']) + '；' + esc('、'.join(g['evidence'])) + '\n'
    if not data['business_results']: text += '- 未登记目标与证据，不推断成功。\n'
    text += '\n收尾：' + ('已登记任务条件已齐；仍需盘点源中未结事项，并按里程碑检验与人审' if data['closure']['ready'] else esc('；'.join(data['closure']['issues']))) + '\n'
    return text


# 事故只使用通用记录和事件。驳回也占用来源键，避免换手后重新出现。
INCIDENT_WRITES = {'record_incident', 'dismiss_incident', 'retrospective_input', 'retrospective_followup'}
WRITE_OPS = {'project_config'} | INCIDENT_WRITES
INCIDENT_FIELDS = ('phenomenon', 'impact', 'severity', 'basis', 'progress', 'owner', 'next')
DETAILS = ('occurred', 'duration', 'usage', 'versions', 'security', 'defects', 'evidence',
           'recheck', 'handoff', 'pending_reason', 'related', 'source_status', 'cause')
FACTS = ('phenomenon', 'impact', 'cause', 'evidence', 'severity', 'basis', 'security',
         'usage', 'duration', 'defects', 'occurred', 'versions', 'sources')
ACTION_FIELDS = {'status','attention','reason','owner','trigger','task_id','sample'}
INCIDENT_ARGS = {
    'record_incident': {'id','expected_revision','sources','changes'},
    'dismiss_incident': {'sources','reason'},
    'retrospective_input': {'task_id','scope','incidents','events','share_approved'},
    'retrospective_followup': {'task_id','expected_revision','actions'},
}
SENSITIVE = re.compile(
    r'(?i)(?:bearer\s+\S+|(?:sk-|gh[pousr]_|github_pat_|AKIA|art_v1_)[\w-]{6,}|'
    r'-----BEGIN [\w ]*PRIVATE KEY|(?:password|passwd|secret|token|api[_ -]?key|cookie|authorization|密码|密钥|口令|凭证)'
    r'["\s]*[:=：]\s*["\s]*[^\s",}]+|[\w.+-]+@[\w.-]+\.\w+|'
    r'(?:电话|住址|地址|姓名|身份证|手机)\s*[:：=]\s*\S+)')
PERSONAL_NUMBER = re.compile(r'(?i)(?<!\d)(?:1[3-9](?:[ -]?\d){9}|\d{17}[\dX])(?!\d)|\+\d[\d -]{7,}\d')


def safe_summary(pm, value):
    def fields(obj, allowed):
        pm.require(isinstance(obj, dict), '事故字段须为对象，整笔未记')
        for name in obj:
            if name not in allowed:
                scan(name)
                raise pm.TaskError('事故或分享命令含未知字段 ' + str(name) + '，整笔未记')

    def scan(item, *, number=True):
        if isinstance(item, list):
            for child in item:
                scan(child)
        elif isinstance(item, dict):
            for name, child in item.items():
                scan(name)
                scan(child)
        else:
            text = unicodedata.normalize('NFKC', str(item))
            pm.require(not SENSITIVE.search(text) and not (number and PERSONAL_NUMBER.search(text)),
                       '疑含凭证或个人数据原值，整笔未记，请改用最小摘要和受控编号')

    def identifier(item, pattern, name):
        pm.require(isinstance(item, str) and re.fullmatch(pattern, item), name + ' 格式无效，整笔未记')

    def task(obj):
        if 'task_id' in obj:
            scan(obj['task_id'], number=False)
            identifier(obj['task_id'], r'T[0-9]+', 'task_id')

    op = value.get('op')
    if op is None:
        fields(value, {'schema','project','task_id','scope','facts'})
        identifier(value['project'], r'[0-9a-f]{32}', '项目号')
        task(value)
        scan(value['scope'])
        scan(value['facts'])
        return
    fields(value, INCIDENT_ARGS[op] | {'op','actor','event_id','occurred_at'})
    if 'event_id' in value:
        scan(value['event_id'], number=False)
        identifier(value['event_id'], r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}(?::[0-9]+)?', 'event_id')
    if 'id' in value:
        identifier(value['id'], r'I-[0-9]+', '事故号')
    task(value)
    if 'changes' in value:
        fields(value['changes'], INCIDENT_FIELDS + DETAILS)
    if 'actions' in value:
        actions = value['actions']
        pm.require(isinstance(actions, dict), '建议字段须为对象，整笔未记')
        for name, update in actions.items():
            identifier(name, r'[A-Za-z][A-Za-z0-9_-]{0,15}', '建议编号')
            fields(update, ACTION_FIELDS)
            task(update)
            scan(name)
            for k, v in update.items():
                if k != 'task_id':
                    scan(v)
    for key in ('incidents','sources'):
        if key not in value:
            continue
        pm.require(pm.strings(value[key]), key + ' 须为编号数组，整笔未记')
        for item in value[key]:
            if key == 'incidents':
                identifier(item, r'I-[0-9]+', '事故号')
            elif not re.fullmatch(r'(?:guard|stop):[a-fA-F0-9]{64}|event:[0-9]+', item):
                scan(item)
                identifier(item, r'(?:message|handover|pm):[\w.-]+', '来源键')
    for key, item in value.items():
        if key not in {'id','task_id','event_id','incidents','sources','actions'}:
            scan(item)


def signal_key(pm, kind, row):
    return kind + ':' + hashlib.sha256(pm.canon(row).encode()).hexdigest()


def incident_baseline(pm, root, guard, event, events=()):
    keys = {key for key, _, _ in signals(pm, root, events, {}, guard)}
    return dict(id='0.44', event=event, sources=sorted(keys))


def persist_incident_baseline(pm, root, baseline):
    # 维护解除后仍持有项目独占锁。恢复同一事务只核对，不覆盖。
    with pm.session(root) as db:
        db.begin()
        saved = pm.integrity.records(db, 'incident_baseline').get('0.44')
        if saved is None:
            pm.integrity.save(pm, db, 'incident_baseline', baseline)
        else:
            pm.require(saved == baseline, '事故基线与升级计划不一致')
        db.commit()


def guard_entries(log):
    if not log.is_file():
        return
    with log.open('rb') as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                yield row


def signals(pm, root, events, baseline, guard=None):
    seen = set(baseline.get('sources', ()))
    for candidate in raw_signals(pm, root, events, baseline, guard):
        if candidate[0] not in seen:
            seen.add(candidate[0])
            yield candidate


def raw_signals(pm, root, events, baseline, guard):
    started = set()
    for row in events:
        if row['seq'] <= baseline.get('event', 0):
            # 只保留在途开工事实，升级后才发生的取消仍须报告。
            state = json.loads(row['after_data'] or '{}').get('state')
            if state == 'running':
                started.add(row['task_id'])
            elif state in pm.TERMINAL:
                started.discard(row['task_id'])
            continue
        cmd = json.loads(row['command'])
        before = json.loads(row['before_data'] or '{}')
        after = json.loads(row['after_data'] or '{}')
        tid, reason = row['task_id'], None
        op = cmd.get('op')
        if after.get('state') == 'running':
            started.add(tid)
        if before.get('state') in pm.TERMINAL and after.get('state') in {'planned', 'blocked'}:
            reason = '重开'
            started.discard(tid)
        elif op == 'review' and cmd.get('outcome') == 'failed':
            reason = '检验退回'
        elif after.get('state') in pm.RETIRED and tid in started and before.get('state') not in pm.RETIRED:
            reason = '开工后取消'
        elif op == 'gap_open' and not tid:
            gap = json.loads(row['result'])['record']
            if gap['status'] == 'open':
                reason = '缺口挂起'
        else:
            result = json.loads(row['result'])
            for record in [result, *result.values()] if isinstance(result, dict) else []:
                if isinstance(record, dict) and (record.get('stop_state') == '停止待核' or any(
                        stop.get('state') == '停止待核' for stop in record.get('pending_stops', {}).values())):
                    reason = '停止待核'
                    break
        if reason:
            yield ('event:' + str(row['seq']), reason, tid)
    guard = guard or pm.admission.load_write_guard()
    log = pm.local(root, guard.LOG)
    for row in guard_entries(log):
        if row.get('decision') == 'deny' and not str(row.get('reason')).startswith('写入自检探针拒绝'):
            yield (signal_key(pm, 'guard', row), '守卫拒写', None)
    stop = guard.read(pm.local(root, guard.STOP), None)
    if stop and stop.get('tier') == '停工待核':
        yield (signal_key(pm, 'stop', stop), '安全停', None)


def incident_summary(pm, root, db):
    records = pm.integrity.records(db, 'incident')
    rows = [row for row in records.values() if not row.get('dismissed')]
    consumed = {key for row in records.values() for key in row['sources']}
    waiting = {r.get('task_id') for r in pm.integrity.records(db, 'human_attention').values()
               if r.get('seconds') is None and r.get('task_id')}
    # 权威端不可用须向上传递。只对解析候选及可选日志的错误降级。
    events = pm.views.event_rows(db)
    baseline = pm.integrity.records(db, 'incident_baseline').get('0.44', {})
    summary = dict(urgent=sum(r['severity']=='紧急' for r in rows),
                   important=sum(r['severity']=='重要' for r in rows),
                   pending=sum(not r.get('report_task') for r in rows))
    try:
        candidates = [dict(kind='incident', id=key, task_id=tid, why=reason, waiting=tid in waiting,
                           options=['record_incident', 'dismiss_incident'])
                      for key, reason, tid in signals(pm, root, events, baseline) if key not in consumed]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        candidates = []
        summary['scan_error'] = '事故候选未核全，下次续做重扫'
    return dict(records=records, candidates=candidates, counts=summary)


def unreviewed(pm, db):
    return [dict(id=row['id'], impact=row['impact'], severity=row['severity'],
                 reason=row.get('pending_reason', '原因待核'), handoff=row.get('handoff', '无人接手'))
            for row in pm.integrity.records(db, 'incident').values()
            if row.get('severity') in ('紧急', '重要') and not row.get('report_task')]


def may_read_incidents(pm, root, db, cmd):
    actor = cmd.get('actor')
    if not pm.nonempty(actor) or actor in pm.integrity.records(db, 'instance'):
        return False
    controller = pm._CONTROLLER.get()
    if not controller and pm.managed_project(root, db):
        return False
    if isinstance(controller, str) and controller != actor:
        return False
    if actor == pm.config(db)['pm_actor']:
        return True
    people = pm.roster(root)
    return actor == controller and (actor in pm.deciders(None, {}, people) if people else actor == 'user')


def require_incident_reader(pm, root, db, cmd):
    if cmd['op'] == 'events' and not pm.nonempty(cmd.get('actor')):
        raise pm.TaskError('完整事故账仅限项目 PM 和本人，复盘岗位只能读获准分享的摘录，请带 PM 身份（actor）重试')
    pm.require(may_read_incidents(pm, root, db, cmd), '完整事故账仅限项目 PM 和本人，复盘岗位只能读获准分享的摘录')


def incident(pm, root, db, cmd):
    if cmd['op'] == 'incidents':
        require_incident_reader(pm, root, db, cmd)
        return dict(incident_summary(pm, root, db), followups=pm.integrity.records(db, 'retrospective_followup'))
    pm.require(cmd['actor'] == pm.config(db)['pm_actor'], '仅项目 PM 可登记事故和复盘事实')
    if cmd['op'] == 'retrospective_input':
        return pm.admission.make_extract(pm, root, db, cmd)
    if cmd['op'] == 'retrospective_followup':
        return followup(pm, root, db, cmd)
    records = pm.integrity.records(db, 'incident')
    prior = records.get(cmd.get('id'))
    pm.require('id' not in cmd or prior and not prior.get('dismissed'), '须引用已登记的事故号')
    revision = cmd.get('expected_revision', 0)
    pm.require(type(revision) is int and revision == (prior or {}).get('revision', 0), '事故修订冲突，请重读合并')
    sources = cmd.get('sources', [])
    pm.require(pm.strings(sources) and (prior or sources) and len(set(sources)) == len(sources),
               '须提供不重复的来源键')
    occupied = {key:r['id'] for r in records.values() for key in r['sources']}
    candidates = {r['id'] for r in incident_summary(pm, root, db)['candidates']} if sources else set()
    for source in sources:
        pm.require(source not in occupied or occupied[source] == cmd.get('id'), '同源已处理，请合并原记录')
        pm.require(source in candidates or source in occupied or re.fullmatch(r'(message|handover|pm):[\w.-]+', source),
                   '候选须有实际事件或守卫日志，其他来源请用消息、交回或观察编号')
    dismiss = cmd['op'] == 'dismiss_incident'
    number = ('D-' if dismiss else 'I-')
    key = cmd.get('id') or number + str(1 + max((int(k[2:]) for k in records if k.startswith(number)), default=0)).zfill(3)
    value = dict(prior or dict(id=key, discovered=pm.now(), sources=[]))
    value['sources'] = list(dict.fromkeys(value['sources'] + sources))
    if dismiss:
        pm.require(not prior and pm.nonempty(cmd.get('reason')) and set(sources) <= candidates,
                   '驳回须引用待处理候选并说明理由')
        value.update(dismissed=True, reason=cmd['reason'])
    else:
        changes = cmd.get('changes', {})
        pm.require(isinstance(changes, dict) and changes.keys() <= set(INCIDENT_FIELDS + DETAILS)
                   and all(pm.nonempty(v) for v in changes.values()), '事故字段不明或为空')
        value.update(changes)
        pm.require(all(pm.nonempty(value.get(k)) for k in INCIDENT_FIELDS)
                   and value['severity'] in ('一般', '重要', '紧急'), '事故首笔字段不全或分档无效')
        for field in DETAILS[:7]:
            value.setdefault(field, '未知')
        if any(s.startswith(('pm:', 'handover:', 'message:')) for s in sources):
            value.setdefault('source_status', '来源未证实')
        if prior and prior['severity'] != value['severity']:
            pm.require('basis' in changes and changes['basis'] != prior['basis'], '改档须补当版理由')
        if not prior or any(value.get(k) != prior.get(k) for k in FACTS):
            value['fact_revision'] = revision + 1
            value.pop('report_task', None)
    if prior and 'fact_revision' not in value and prior != value:
        value['fact_revision'] = fact_revision(prior)
    if prior == value:
        return dict(record=prior, unchanged=True)
    value.update(revision=revision+1, updated=pm.now())
    pm.integrity.save(pm, db, 'incident', value)
    return dict(record=value)


def decision_quote(message, quote, key, order, decision):
    import unicodedata
    if not isinstance(quote, str):
        return False
    message, quote = (unicodedata.normalize('NFKC', s) for s in (message, quote))
    labels = {}
    digits = '零一二三四五六七八九'
    for index, action in enumerate(order, 1):
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,15}', action) or action in labels:
            return False
        labels[action] = action
        numbers = [str(index)]
        if index < 100:
            tens, ones = divmod(index, 10)
            numbers.append((digits[tens] if tens > 1 else '') + ('十' if tens else '') +
                           (digits[ones] if ones else ''))
        for number in numbers:
            for unit in ('条', '项'):
                labels['第' + number + unit] = action
    choices = {'授权':r'(?:同意|准许|批准|授权|可以)?(?:下次|现在|先|按计划)?(?:试试|试|执行|实施|落实|照办|采纳|做)|同意|准许|批准|授权|可以',
               '暂缓':r'暂缓|先放着?|以后再说|待定|再议|(?:先不|暂不)(?:做|执行|采纳)',
               '拒绝':r'拒绝|不用|不要|不同意|不做|不采纳|否决|不试|禁止执行|取消授权|撤回授权'}
    # 按完整词界识别编号，包括分句中间再次提及的对象，A10 不拆成 A1。
    tokens = re.compile(r'第[0-9零一二三四五六七八九十]+[条项]|[A-Za-z0-9_-]+')
    caution = (r'不|没(?!问题)|未|否|禁止|拒绝|勿|别|取消|撤|收回|作废|改|更正|暂|缓|放着|搁置|再议|再说|待定|'
               r'停|等等|等一下|稍等|稍后|改天|回头|算了|再想|再看|放一放|推迟|搁浅|延期|以后|下回|但|然而|可是|测试|举例|例子|例如|比如|示例|假设|假如|假定|如果|要是|可能|[?]|'
               r'\b(?:not|no|but|cancel|hold|withdraw|example|test|if)\b')
    matched = []
    for clause in re.split(r'[,。;!\n]', message):
        part = clause.strip()
        mentions = [m for m in tokens.finditer(part) if m[0] in labels]
        if len(mentions) == 1 and mentions[0].start() == 0:
            label = mentions[0][0]
            if labels[label] == key:
                matched.append((part, part[len(label):].strip(' :')))
        elif any(labels[m[0]] == key for m in mentions) or (
                decision == '授权' and re.search(caution, part, re.I)):
            return False
    return (len(matched) == 1 and matched[0][0] == quote and decision in choices
            and bool(re.fullmatch(choices[decision], matched[0][1])))


def action_source(pm, db, task, tasks, previous=None):
    source = task.get('source')
    old = (previous or {}).get('source')
    if not any(isinstance(s, str) and s.count('/') == 2 for s in (source, old)):
        return
    records = pm.integrity.records(db, 'retrospective_followup')
    if isinstance(old, str) and old != source and old.rpartition('/')[0] in records:
        raise pm.TaskError('不得改掉复盘建议来源 ' + old + '，请保留原任务关联')
    if not isinstance(source, str):
        return
    source = source.strip()
    prefix, _, key = source.rpartition('/')
    if prefix not in records:
        # 待审时还没有建议账，按实际登记的交付目录保留整个版本。
        folder = 'management/retrospectives/' + prefix + '/'
        registered = any((other.get('practice_stage') or {}).get('current') == 'R-1' and
                         any(pm.admission.canonical_input(path).startswith(folder) for path in [
                             *other.get('outputs', []), other.get('practice_completion') or '',
                             *(other.get('handed_output_sha256') or {})] if isinstance(path, str))
                         for other in tasks.values())
        pm.require(not registered and not re.fullmatch(r'R\d+/v\d+/[A-Za-z][A-Za-z0-9_-]{0,15}', source),
                   '该版建议尚未取得逐项授权：' + source)
        return
    pm.require(task['source'] == source, '复盘建议来源不能含首尾空格')
    row = records[prefix]['actions'].get(key)
    pm.require(row, '本版没有建议 ' + source + '，请核对清单')
    decision = row.get('decision', '待决')
    pm.require(decision == '授权', '建议 ' + source + ' 当前决定为' + decision + '，须先取得逐项授权')
    for other in tasks.values():
        if other['id'] != task['id'] and other.get('source') == source and other['state'] not in pm.RETIRED:
            raise pm.TaskError('建议 ' + source + ' 当前决定为授权，已有关联任务 ' + other['id'] + '，请续办原任务')


def fact_revision(row):
    return row.get('fact_revision', row['revision'])


def complete_report(pm, root, db, task):
    result = task.pop('_retrospective', None)
    if not result:
        return
    prefix = result['id'] + '/' + result['version']
    bundle = task['practice_receipt']['bundle']
    previous = pm.integrity.records(db, 'retrospective_followup').get(prefix)
    pm.require(not previous or previous['bundle'] == bundle, '复盘号和版本已绑定另一份报告')
    if not previous:
        pm.integrity.save(pm, db, 'retrospective_followup', dict(id=prefix, revision=0, bundle=bundle,
                          actions={a:dict(status='待决') for a in result['actions']}))
    source = (task.get('input_provenance') or {}).get('bundle')
    if source:
        _, frozen = pm.admission.load_gate().tone.evidence.use_bundle(root, source, 'intake')
        records = pm.integrity.records(db, 'incident')
        for item in frozen['context']['sources'].values():
            if item.get('kind') != 'retrospective':
                continue
            for key, revision in item['incidents'].items():
                row = records[key]
                pm.require(fact_revision(row) == revision, '事故事实版本已变化，请重新核验')
                pm.integrity.save(pm, db, 'incident', dict(row, revision=row['revision']+1, fact_revision=revision, report_task=task['id']))


def followup(pm, root, db, cmd):
    tasks = pm.task_map(db)
    task = tasks.get(cmd.get('task_id'))
    pm.require(task and pm.effective_done(task, tasks) and task.get('practice_receipt')
               and task['practice_stage']['current'] == 'R-1', '先完成本版复盘人审')
    receipt = task['practice_receipt']
    gate = pm.admission.load_gate()
    view, _ = gate.tone.evidence.use_stage(root, receipt['bundle'], 'delivery')
    state = json.loads(gate.checked_file(view, receipt['state_path']).read_text())
    result = gate.check(view, state, registry_root=root, seal=False)['delivery']['completed'][0]['result']
    prefix = result['id'] + '/' + result['version']
    records = pm.integrity.records(db, 'retrospective_followup')
    previous = records.get(prefix)
    pm.require(not previous or previous['bundle'] == receipt['bundle'], '复盘号和版本已绑定另一份报告')
    value = dict(previous or dict(id=prefix, revision=0, bundle=receipt['bundle'],
                                 actions={a:dict(status='待决') for a in result['actions']}))
    pm.require(type(cmd.get('expected_revision', 0)) is int and cmd.get('expected_revision', 0) == value['revision'], '建议修订冲突，请重读')
    actions = dict(value['actions'])
    changes = cmd.get('actions', {})
    pm.require(isinstance(changes, dict) and changes.keys() <= actions.keys(), '建议号不属于本版')
    for key, update in changes.items():
        old = actions[key]
        pm.require(isinstance(update, dict) and update.keys() <= ACTION_FIELDS
                   and all(pm.nonempty(v) for v in update.values()), '建议字段不明或为空')
        row = dict(old, **update)
        status = row['status']
        pm.require(old['status'] != '拒绝' or row == old, '已拒绝的建议不可续')
        pm.require(status in {'授权','拒绝','暂缓','已实施待验证','尚无样本','有效','无效重开'}, '建议状态无效')
        attention = pm.integrity.records(db, 'human_attention').get(row.get('attention'))
        pm.require(attention and attention.get('response_message') and attention.get('task_id') == task['id']
                   and attention['kind'] == 'confirmation' and attention['context']['artifacts'] == state['artifacts']
                   and attention.get('scope') == state['scope'], '逐项决定须引本版原答和建议号')
        response_root, _ = gate.tone.evidence.verify_registered_bundle(root, attention['response_bundle'])
        gate.tone.evidence.verify_ref(response_root, attention['response_ref'])
        decision = status if status in {'授权','拒绝','暂缓'} else None
        if decision and old.get('attention') and (
                old.get('decision') != decision or old['attention'] != row['attention']):
            # 比较人答落账的序号，显示次序和同秒时间戳都不能替代答复次序。
            seq = {}
            for event in pm.views.event_rows(db):
                answer = json.loads(event['command'])
                if answer.get('op') == 'human_attention' and answer.get('response'):
                    seq[answer['id']] = event['seq']
            pm.require(0 < seq.get(old['attention'], 0) < seq.get(row['attention'], 0),
                       '决定变化须引用晚于现行决定的新答复')
        if (decision or old.get('decision')) and not decision_quote(
                attention['response_message'], row.get('reason'), key, result['actions'], decision or old['decision']):
            raise pm.TaskError('逐项决定须引含建议号或展示序号的原答完整分句，与决定一致；含义不明请留待核实')
        if not decision:
            pm.require(all(row.get(k) == old.get(k) for k in ('attention','reason')), '不得替换原授权依据')
        if decision:
            row['decision'] = decision
        if not decision:
            pm.require(old.get('decision') == '授权', '尚无逐项授权记录')
        if status == '暂缓':
            pm.require(row.get('owner') and row.get('trigger'), '暂缓须记责任人和再看条件')
        linked = row.get('task_id')
        if linked or status in {'已实施待验证','尚无样本','有效','无效重开'}:
            work = tasks.get(linked)
            # 任务已关联后也允许按新答复撤销或暂缓，保留原任务号以便止工和续查。
            pm.require(work and (status not in {'暂缓','拒绝'} or old.get('task_id') == linked)
                       and work['source'] == prefix+'/'+key
                       and (not old.get('task_id') or old['task_id'] == linked), '按建议号查找并关联原任务')
            master = pm.integrity.records(db, 'instance').get(work['owner'])
            pm.require(master and master.get('master'), '改进任务须交已登记的专业负责人')
            if status in {'有效','尚无样本','已实施待验证'}:
                pm.require(pm.effective_done(work, tasks), '须先核实改进任务已实施')
            if status in {'有效','无效重开'}:
                pm.require(row.get('sample') in work['evidence'], '验证须引用当版验收样本')
        actions[key] = row
    value['actions'] = actions
    if previous == value and previous['revision']:
        return dict(record=previous, unchanged=True)
    value['revision'] += 1
    pm.integrity.save(pm, db, 'retrospective_followup', value)
    return dict(record=value)
