#!/usr/bin/env python3
"""Scheduler: carries out what the task database already decided, and wakes the PM-agent only for decisions.

Each check reads the task database (no model call). It starts the runs whose decision is recorded (a ready task's
executor, the checker of a handed-over task, the dispatcher of a stopped one), rebuilds the views, records runs whose
process is gone, and wakes the PM through the host command in management/runtime/platform.json when something needs
the PM's judgment and the PM is not already working. A person starts it (in a terminal, or from a scheduled task they
authorized) and stops it; it is never installed.

  scheduler.py --project .          check every check_seconds until stopped
  scheduler.py --project . --once   one check, then exit (for a scheduler of the system)
"""
import argparse
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import stat
import signal
import subprocess
import time
import uuid

TOOLS = Path(__file__).resolve().parent
STATE, LOG, LOGS = 'management/runtime/scheduler.json', 'management/runtime/scheduler.log', 'management/runtime/logs/'
DEFAULTS = {'check_seconds': 60, 'patrol_minutes': 60, 'pm_timeout_minutes': 20, 'resume_limit': 0, 'resume_idle_minutes': 60,
            'launch_grace_minutes': 5, 'settle_seconds': 60, 'max_wait_seconds': 300}
ERROR_NOTICE_AFTER = 3
CHILDREN = {}  # PM processes this scheduler started, polled so they do not linger as zombies


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, TOOLS / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def now():
    return datetime.now(timezone.utc)


def stamp():
    return now().isoformat(timespec='seconds')


def minutes(at):
    try:
        return (now() - datetime.fromisoformat(at)).total_seconds() / 60
    except (TypeError, ValueError):
        return 10 ** 6


def alive(pid, mark):
    """The process exists and is still the one started for mark (a run or PM session id)."""
    if not pid:
        return False
    proc = CHILDREN.get(pid)
    if proc is not None and proc.poll() is not None:
        CHILDREN.pop(pid, None)
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        command = subprocess.run(['ps', '-o', 'command=', '-p', str(pid)], capture_output=True, text=True).stdout
    except OSError:
        return True
    return mark in command if command.strip() else False


def log(root, pm, text):
    with open(pm.local(root, LOG), 'a', encoding='utf-8') as f:
        f.write(stamp() + ' ' + text + '\n')


def changes(pm, root, since, pm_actor):
    """Records after since by anyone but the PM, and records of a person's words whoever wrote them; with the times of the
    newest and oldest of them and whether a person spoke (a PM without a front desk takes the person's reply itself)."""
    with pm.session(root, readonly=True) as db:
        top = db.scalar('tasks.revision')
        rows = db.fetch_all('tasks.changes', since)
    new = [(r['recorded_at'], json.loads(r['command']).get('op') in pm.platform.HUMAN_OPS) for r in rows
           if r['actor'] != pm_actor or json.loads(r['command']).get('op') in pm.platform.HUMAN_OPS]
    return dict(top=top, count=len(new), newest=max((a for a, _ in new), default=None), oldest=min((a for a, _ in new), default=None),
                person=any(h for _, h in new))


def records(pm, root, kind):
    with pm.session(root, readonly=True) as db:
        return pm.integrity.records(db, kind)


def start_queued(pm, root, launcher):
    pm.command_evidence.maintenance(root)
    """Runs recorded but not started yet (spawn: scheduler, and the scheduler's own), and processes of runs recorded as lost."""
    started = []
    for rec in sorted(records(pm, root, 'launch').values(), key=lambda r: r['started_at']):
        if pm.platform.can_spawn(rec) and rec.get('local_spawn') != 'claimed':
            if not pm.local(root, f"management/instances/{rec['instance']}/runs/{rec['id']}.md").is_file():
                continue
            result = launcher.spawn(pm, root, rec, pm.platform.SCHEDULER)
            if result is None or result.get('pid'):
                started.append(rec['id'])
        elif rec['state'] == 'lost' and not rec.get('timeout_stop') and rec.get('pid') and launcher.wrapper_status(root, rec) == 'verified':
            try:
                os.killpg(rec['pid'], signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
    return started


def settled(pm, root, rec, launcher):
    result = launcher.settle_frozen(pm, root, rec)
    if result.get('needs_pm'):
        log(root, pm, rec['id'] + ' ' + result['needs_pm'])
    return result['record']['state'] == 'lost'


def lost_runs(pm, root, grace, launcher=None):
    """Runs whose wrapper is gone without recording an exit: recorded as lost, which stops their task's run."""
    found = []
    for rid, rec in records(pm, root, 'launch').items():
        try:
            if rec['state'] not in pm.platform.ACTIVE or rec.get('timeout_stop'):
                continue
            if rec.get('pid') or rec.get('local_spawn') == 'claimed':
                launcher = launcher or load('scheduler_launch_identity', 'launch.py')
            if _lost_run(pm, root, rec, grace, launcher):
                found.append(rid)
        except Exception as error:
            # One bad record must not starve later runs or the timeout sweep.
            log(root, pm, rid + ' 失联核查失败：' + str(error)[:300])
    return found


def _lost_run(pm, root, rec, grace, launcher):
    with pm.session(root, readonly=True) as db:
        frozen = bool(pm.integrity.pending_stops(db, run_id=rec['id']))
    if frozen and pm.platform.local_prestart(rec, 'queued'):
        launcher = launcher or load('scheduler_launch_identity', 'launch.py')
        return settled(pm, root, rec, launcher)
    if rec.get('pid'):
        if launcher.wrapper_status(root, rec) != 'gone':
            return False
        try:
            os.killpg(rec['pid'], 0)
        except ProcessLookupError:
            pass
        except PermissionError:
            log(root, pm, rec['id'] + ' 包装器已退出，无法探测进程组，请 PM 核实')
            return False
        else:
            log(root, pm, rec['id'] + ' 包装器已退出，进程组仍在，请 PM 核实')
            return False
        if frozen and rec.get('machine'):
            return settled(pm, root, rec, launcher)
        evidence = 'process ' + str(rec['pid']) + ' not found'
        launcher.load_facade().revoke_run(root, rec['id'])  # first, so that a busy database retries on the next tick
    else:
        if minutes(rec['started_at']) <= grace:
            return False
        if rec.get('local_spawn') == 'claimed':
            current = launcher.recover_claim(pm, root, rec)
            if current.get('local_spawn') == 'claimed':
                log(root, pm, rec['id'] + ' 停止待核：无法核实领取者和包装器是否退出')
            return False
        evidence = 'no process recorded within ' + str(grace) + ' minutes'
    result = pm.controller_execute(root, dict(op='launch_lost', actor=pm.platform.SCHEDULER,
                                              event_id=rec['id'] + '-lost', id=rec['id'], evidence=evidence))
    return result['record']['state'] == 'lost'


def stop_expired(pm, root, launcher):
    with pm.session(root, readonly=True) as db:
        tasks = pm.task_map(db)
        runs = pm.integrity.records(db, 'launch')
    for run in runs.values():
        limit = pm.platform.expired_task_limit(run, tasks.get(run['task_id'], {}))
        if limit is None and not (run.get('timeout_stop') and run['state'] in pm.platform.ACTIVE):
            continue
        rid = run['id']
        manual = pm.platform.manual_stop_pending(run)
        prefix = ' 手动叫停待核，' if manual else ' 超时但'
        if (not run.get('pid') and not pm.platform.unstarted_manual_stop(run)
                and not (manual and run.get('local_spawn') == 'claimed')):
            log(root, pm, rid + prefix + '缺进程号，请 PM 核实')
            continue
        try:
            if not run.get('timeout_stop'):
                os.killpg(run['pid'], 0)
            result = launcher.stop(root, rid, '手动叫停待核' if manual else '超时自动停', automatic=True)
            if result.get('needs_pm'):
                log(root, pm, rid + ' ' + result['needs_pm'])
        except (PermissionError, ProcessLookupError):
            log(root, pm, rid + prefix + '无法向进程组发信号，请 PM 核实')


def carry_out(pm, root, launcher, summary):
    """Start the runs the records already decide: who executes, checks or attends a task is written on it."""
    started = []
    for a in summary['actions']:
        if a.get('by') != 'scheduler':
            continue
        try:
            if a['kind'] == 'start':
                out = launcher.launch(root, a['task'], 'start', None, 'sched-' + uuid.uuid4().hex[:10], a.get('options'), pm.platform.SCHEDULER)
            else:
                out = launcher.launch(root, a['tasks'][0], a['kind'], a['tasks'], 'sched-' + uuid.uuid4().hex[:10], None, pm.platform.SCHEDULER)
            started.append(a['kind'] + ':' + (a.get('task') or ','.join(a['tasks'])) + '=' + out['record']['id'])
        except (ValueError, OSError) as error:
            log(root, pm, 'could not start ' + a['kind'] + ' ' + str(a.get('task') or a.get('tasks')) + ': ' + str(error)[:200])
    return started


def notify(root, settings, pm, message):
    if not settings.get('notify'):
        return False
    command = [part.replace('{message}', message) for part in settings['notify']]
    try:
        return subprocess.run(command, cwd=root, timeout=30, capture_output=True).returncode == 0
    except (OSError, subprocess.TimeoutExpired) as error:
        log(root, pm, 'notify failed: ' + str(error))
        return False


def finish_pm(root, pm, launcher, settings, state, stopped=False):
    """A PM session ended: record its usage (as the host reported it) and keep its log compressed."""
    last = state['pm']
    path = pm.local(root, LOGS + 'pm-' + last['session'] + '.log')
    message, usage = launcher.outcome(path) if path.is_file() else (None, None)
    # Recovery can occur after pack() removed the live log. Preserve the exact
    # original usage alongside the end time so the immutable event replays.
    usage = last.setdefault('outcome_usage', usage)
    last.setdefault('ended_at', stamp())
    pm.atomic(pm.local(root,STATE),json.dumps(state,ensure_ascii=False))
    if not stopped:
        try:
            settle_batch(root, pm, last)
        except (pm.integrity._ledger.LedgerError, OSError, json.JSONDecodeError) as error:
            raise BatchStorageError(str(error)) from error
    pm.controller_execute(root, dict(op='pm_session', actor=pm.platform.SCHEDULER, event_id='pm-session-' + last['session'] + '-' + str(last.get('resumes', 0)),
                          id=last['session'] + ('-' + str(last['resumes']) if last.get('resumes') else ''), reason=last.get('reason'),
                          **({'correction': last['correction']} if last.get('correction') else {}),
                          started_at=last['started_at'], finished_at=last['ended_at'], usage=usage, stopped=stopped))
    checkpoint_pm(root, pm, last, 'run_ended')
    revoke_pm(root, pm, last)
    if path.is_file():
        launcher.pack(path)


def pm_binding(root, pm, db):
    refs = ('management/runtime/platform.json','management/instance-config.json')
    return dict(config=pm.config(db), files={ref:pm.integrity.file_hash(pm,root,ref) if pm.local(root,ref).exists() else None for ref in refs})


def flush_files(root, pm, db):
    pm.flush_pending_files(root, db)


def recover_files(root, pm):
    with pm.session(root) as db:
        db.begin()
        flush_files(root, pm, db)
        db.commit()


class BatchStorageError(RuntimeError):
    """An operational failure which must be retried by the controller."""


class RejectedBatch(ValueError):
    category = 'repairable'


class MissingCorrection(RejectedBatch):
    pass


class IdentityViolation(RejectedBatch):
    category = 'identity'


def read_batch(root, pm, last, receipt):
    if pm.local(root, 'management/runtime/pm-revoked/' + last['session'] + '.json').exists():
        raise IdentityViolation('PM outbox revoked')
    try:
        path = pm.local(root, 'management/runtime/pm-outbox/' + receipt['id'] + '.json')
    except pm.TaskError as error:
        raise IdentityViolation(str(error)) from error
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        stream = os.fdopen(fd, 'rb')
    except FileNotFoundError:
        if last.get('correction'):
            raise MissingCorrection('修正会话未交回件')
        return []
    with stream:
        st = os.fstat(stream.fileno())
        if st.st_nlink != 1 or not stat.S_ISREG(st.st_mode):
            raise IdentityViolation('bounded private PM outbox required')
        if st.st_size > 100000:
            raise RejectedBatch('PM outbox exceeds 100000 bytes')
        raw = stream.read(100001)
    if len(raw) > 100000:
        raise RejectedBatch('PM outbox exceeds 100000 bytes')
    archive = 'management/runtime/pm-archive/' + receipt['id'] + '.json'
    pm.command_evidence.publish_immutable(root, archive, raw)
    receipt['archive'] = archive
    try:
        commands = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise RejectedBatch(str(error)) from error
    if not isinstance(commands, list) or len(commands) > 20:
        raise RejectedBatch('bounded PM command list required')
    return commands


def apply_batch(root, pm, db, last, receipt):
    pm.command_evidence.check_generation(root, last)
    commands = read_batch(root, pm, last, receipt)
    receipt['total'] = len(commands)
    if commands and pm_binding(root, pm, db) != last.get('authority'):
        raise RejectedBatch('PM authorization changed; new wake required')
    actor = pm.config(db)['pm_actor']
    for index, command in enumerate(commands, 1):
        receipt.update(index=index, op=None, task=None, field=None)
        if not isinstance(command, dict) or not isinstance(command.get('op'), str):
            receipt['field'] = 'op'
            raise RejectedBatch('command object with operation required')
        task = command.get('task')
        receipt.update(op=command['op'], task=command.get('task_id') or (task.get('id') if isinstance(task, dict) else None))
        if {'actor', 'event_id'} & command.keys():
            raise IdentityViolation('controller supplies PM identity')
        if command['op'] == 'create' and not isinstance(task, dict):
            receipt['field'] = 'task'
            raise RejectedBatch('create requires a task object')
        try:
            pm.controller_execute(root, dict(command, actor=actor, event_id='pm-outbox-' + receipt['id'] + ':' + str(index-1)), _db=db)
        except pm.platform.ReservedOperation as error:
            raise IdentityViolation(str(error)) from error
        except pm.integrity._ledger.LedgerError as error:
            if error.operational:
                raise BatchStorageError(str(error)) from error
            receipt['field'] = None
            raise RejectedBatch(str(error)) from error
        except pm.command_evidence.EvidenceIntegrityError as error:
            raise BatchStorageError(str(error)) from error
        except Exception as error:
            receipt['field'] = error.args[0] if isinstance(error, KeyError) else getattr(error, 'field', None)
            raise RejectedBatch(str(error)) from error
    if last.get('correction') and all(c['op'] in pm.READ_OPS for c in commands):
        raise MissingCorrection('修正会话未交写操作')


def settle_batch(root, pm, last):
    pm.command_evidence.check_generation(root, last)
    key = last.get('outbox_id', last['session'])
    with pm.session(root) as db:
        db.begin()
        existing = pm.integrity.records(db, 'pm_outbox_receipt').get(key)
        if existing:
            return existing
        receipt = dict(id=key, status='accepted', index=None, total=None, op=None, task=None, field=None)
        db.apply('tasks.save_batch')
        try:
            with pm.command_evidence.project_lock(root), pm.command_evidence.staged_batch(root) as batch:
                apply_batch(root, pm, db, last, receipt)
                identity = pm.command_evidence.IDENTITY_PATH
                if identity in batch['files']:
                    # Reserve the first identity under the ledger lock before committing its dependants.
                    payload = (batch['staging'] / identity).read_bytes()
                    pm.command_evidence.publish_immutable(root, identity, payload)
                if batch['files'] or batch['refs']:
                    pm.integrity.save(pm, db, 'pm_pending_files', dict(id=key, generation=last.get('generation'), **pm.command_evidence.batch_payload(batch)))
        except RejectedBatch as error:
            db.apply('tasks.rollback_batch')
            if isinstance(error, MissingCorrection) and pm.platform.paused(pm, db):
                receipt.update(status='interrupted')
            else:
                receipt.update(status='rejected', category=error.category, error=str(error)[:300])
        db.apply('tasks.release_batch')
        pm.integrity.save(pm, db, 'pm_outbox_receipt', receipt)
        if receipt['status'] == 'rejected':
            previous = pm.integrity.records(db, 'pm_recovery').get('project', {})
            attempts = previous.get('attempts', 0) + 1
            limit = pm.platform.limits(pm.config(db))['pm_rejections']
            hold = receipt['category'] == 'identity' or attempts >= limit
            pm.integrity.save(pm, db, 'pm_recovery', dict(id='project', receipt=key,
                              state='hold' if hold else 'retry', hold_sequence=int(hold), attempts=attempts))
        elif receipt['status'] == 'accepted' and last.get('correction'):
            db.apply('tasks.clear_recovery')
        db.commit()
    recover_files(root, pm)
    return receipt


def consume_pm(root, pm, last):
    receipt = settle_batch(root, pm, last)
    if receipt['status'] == 'rejected':
        raise pm.TaskError(receipt['error'])
    return bool(receipt['total'])


def runtime_state():
    return load('scheduler_runtime_state', 'runtime_state.py')


def checkpoint_pm(root, pm, last, reason):
    runtime = runtime_state()
    pm.command_evidence.check_generation(root, last)
    if last.get('checkpoint'):
        runtime.read_bundle(root, last['checkpoint'])
        return last['checkpoint']
    summary = pm.controller_execute(root, {'op':'continue', 'detail':True})
    with pm.session(root, readonly=True) as db: authority = pm_binding(root, pm, db)
    payload = dict(run_id=last['session'], generation=last.get('generation'), versions=authority,
                   authorization=authority['config'], pending=summary.get('human_items', []),
                   next=summary.get('actions', []), evidence=[], reason=reason,
                   progress=last.get('progress', runtime.observe(observable=False)))
    last['checkpoint'] = runtime.write_bundle(root, 'handoff', payload)
    return last['checkpoint']


def revoke_pm(root, pm, last):
    # The PM has no reusable worker credential. Closing its exclusive outbox is
    # its revocation; a late result can never be consumed by a later wake.
    path = pm.local(root, 'management/runtime/pm-revoked/'+last['session']+'.json')
    runtime_state().evidence().publish_immutable(root, path.relative_to(root).as_posix(), b'{"revoked":true}')


def wake(root, pm, settings, state, summary, reason):
    """Every PM wake is fresh; even legacy settings cannot enable resumption."""
    pmc = settings.get('pm') or {}
    pm.require(pm.strings(pmc.get('launch')) and pmc['launch'], 'platform.json: pm.launch (the host command for the PM) required')
    pm.require(any('{session}' in part for part in pmc['launch']), 'platform.json: pm.launch must pass {session}')
    last = state.get('pm') or {}
    pm.require(not last.get('pid') or not alive(last['pid'], last['session']), 'old PM still alive')
    session, resumes, template = str(uuid.uuid4()), 0, pmc['launch']
    with pm.session(root,readonly=True) as db: authority = pm_binding(root,pm,db)
    # A fully reread decision list is bound to this wake, never restored from
    # chat history. Old checkpoints remain evidence; changed authority blocks.
    generation = pm.command_evidence.maintenance(root).get('generation')
    if last.get('generation') != generation:
        last = {}
    if last.get('session'):
        checkpoint_pm(root, pm, last, 'before_new_wake')
    card = runtime_state().write_bundle(root, 'state_card', dict(run_id=session, generation=generation,
        versions=authority, authorization=authority['config'], pending=summary.get('human_items',[]),
        next=summary['actions'], evidence=[last['checkpoint']] if last.get('checkpoint') else []))
    if last.get('session'):
        def current():
            with pm.session(root,readonly=True) as db: return pm_binding(root,pm,db)
        # Fresh authority and decisions replace stale work instructions; the old
        # checkpoint remains cited evidence. A second change before claim rejects.
        runtime_state().transfer(root, last['checkpoint'], session, stop=lambda old:None,
            alive=lambda old:bool(last.get('pid') and alive(last['pid'],old)),
            revoke=lambda old:revoke_pm(root,pm,last), versions=current, admission_ref=card)
    prompt = ('你是本项目的项目管理（PM，actor ' + summary['pm_actor'] + '）。这是调度器唤起的一次值班（' + reason + '）。'
              '先读 matrix/orchestration/PM-DUTY.md，再运行接续（{"op":"continue"}），按值班说明处理，直到没有可做的事，然后结束。'
              '状态卡及分页摘要：'+json.dumps(card,ensure_ascii=False)+'。逐页核对后按当前任务版本办理。')
    outbox_id = session+'-0'
    outbox = pm.local(root, 'management/runtime/pm-outbox/'+outbox_id+'.json')
    pm.require(not outbox.exists(), 'PM outbox exists before start')
    prompt += '\n把本轮写操作作为JSON命令列表交回 management/runtime/pm-outbox/'+outbox_id+'.json；每条省略actor/event_id，带当前expected_revision。不直调写入CLI，不写控制器事件。'
    command = [p.replace('{session}', session).replace('{prompt}', prompt) for p in template]
    path = pm.local(root, LOGS + 'pm-' + session + '.log')
    path.parent.mkdir(parents=True, exist_ok=True)
    # Persist launch intent before creating a process. If start is uncertain, a
    # later check cannot create another writable PM until this intent is reconciled.
    state.pop('force_new', None)
    state['pm'] = dict(pid=None, generation=pm.command_evidence.maintenance(root).get('generation'), session=session, started_at=stamp(), resumes=resumes,
                      wake_seq=state['top'], finished_at=None, reason=reason,
                      authority=authority, outbox_id=outbox_id, card=card, starting=True)
    if summary['actions'] and summary['actions'][0]['kind'] == 'pm_rejected':
        state['pm']['correction'] = summary['actions'][0]['id']
    pm.atomic(pm.local(root,STATE),json.dumps(state,ensure_ascii=False))
    out = open(path, 'ab')
    try:
        proc = subprocess.Popen(command, cwd=root, stdin=subprocess.PIPE if settings.get('prompt', 'stdin') == 'stdin' else subprocess.DEVNULL,
                                stdout=out, stderr=out, start_new_session=True)
        state['pm'].update(pid=proc.pid, starting=False)
        pm.atomic(pm.local(root,STATE),json.dumps(state,ensure_ascii=False))
        if proc.stdin:
            proc.stdin.write(prompt.encode('utf-8')); proc.stdin.close()
    finally: out.close()
    CHILDREN[proc.pid] = proc
    log(root, pm, 'started PM session ' + session + ' (' + reason + ')')


def tick(project, interval=None):
    """One check; a second scheduler on the same project waits for the first instead of waking a second PM."""
    root = Path(project).resolve()
    pm = load('scheduler_pm_tasks', 'pm_tasks.py')
    pm.command_evidence.maintenance(root)
    lock = open(pm.local(root, 'management/runtime/scheduler.lock'), 'w')
    try:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX)
    except ImportError:
        pass  # no file locks on this system: run one scheduler per project
    try:
        return checked(root, pm, interval)
    finally:
        lock.close()


def checked(root, pm, interval=None):
    pm.command_evidence.maintenance(root)
    with pm.session(root, readonly=True) as db:
        runtime = pm.integrity.records(db, 'runtime_owner').get('project', {'mode':'local'})
    if runtime.get('principal') or runtime['mode'] == 'external':
        return {'mode':runtime['mode'], 'started':[], 'note':'configured runtime controller owns execution'}
    launcher = load('scheduler_launch', 'launch.py')
    service = load('scheduler_service', 'scheduler_service.py')
    try:
        settings = dict(DEFAULTS, **launcher.settings(pm, root))
    except (ValueError, OSError, KeyError):
        pm.atomic(pm.local(root, service.HEARTBEAT), json.dumps(dict(checked_at=stamp(), check_seconds=interval or 60, result='error')))
        raise
    seconds = interval if interval is not None else settings['check_seconds']
    if type(seconds) is not int or seconds < 5:
        raise ValueError('check interval must be an integer >= 5')
    path = pm.local(root, service.HEARTBEAT)
    streak = path.with_name('scheduler-errors.json')
    try:
        previous = json.loads((streak if streak.exists() else path).read_text(encoding='utf-8'))
        failures = int(previous.get('failures', 0))
        notified = previous.get('notified') is True
    except (OSError, ValueError, TypeError, AttributeError):
        failures, notified = 0, False
    heartbeat = dict(checked_at=stamp(), check_seconds=seconds, result='checking', failures=failures)
    pm.atomic(path, json.dumps(heartbeat))
    try:
        result = advance(root, pm, launcher, settings)
        pm.render(root)
    except Exception as error:
        log(root, pm, '检查失败：' + str(error)[:300])
        failures += 1
        heartbeat.update(result='error', error=str(error)[:300], failures=failures)
        if failures >= ERROR_NOTICE_AFTER and not notified:
            try:
                notified = notify(root, settings, pm, f'调度器连续 {failures} 次检查出错，PM 叫停可能没有执行') is not False
            except Exception as delivery:
                log(root, pm, 'notify failed: ' + str(delivery))
        pm.atomic(streak, json.dumps(dict(failures=failures, notified=notified)))
        pm.atomic(path, json.dumps(heartbeat))
        raise
    heartbeat.update(result=result, checked_at=stamp(), failures=0)
    if failures:
        pm.atomic(streak, json.dumps(dict(failures=0, notified=False)))
    pm.atomic(path, json.dumps(heartbeat))
    return result


def prepare_runs(root, pm, launcher, settings):
    # The timeout receipt and signal must remain possible during a publication outage.
    try:
        recover_files(root, pm)
    except Exception as error:
        log(root, pm, '回件补写失败：' + str(error))
        stop_expired(pm, root, launcher)
        raise BatchStorageError(str(error)) from error
    cfg = pm.controller_execute(root, {'op': 'status'})['config']
    started = start_queued(pm, root, launcher)
    lost = lost_runs(pm, root, settings['launch_grace_minutes'], launcher)
    if lost:
        log(root, pm, 'runs gone without an exit record: ' + ','.join(lost))
    stop_expired(pm, root, launcher)
    return cfg, started, lost


def check_pm(root, pm, settings, path, state):
    last, pm_working = state.get('pm') or {}, False
    pm.require(not last.get('starting'), 'PM launch intent uncertain; reconcile process before another wake')
    if last.get('pid'):
        pm_working = alive(last['pid'], last['session'])
        runtime = runtime_state()
        # This file belongs to the trusted adapter. Worker stdout/outbox cannot
        # assert telemetry or a safe write boundary. Without it, enforcement is unknown.
        last['progress'] = runtime.telemetry(pm.local(root,'management/runtime/telemetry/'+last['session']+'.jsonl'), last.get('progress'))
        progress = last['progress']
        threshold = progress['handoff_required'] and progress['safe']
        # The first check after a wake can itself be late (load or sleep).
        timeout = minutes(last['started_at']) > settings['pm_timeout_minutes'] and bool(last.get('seen_working'))
        if pm_working and not last.get('seen_working'):
            last['seen_working'] = True
            pm.atomic(path, json.dumps(state, ensure_ascii=False))  # persist before later steps can fail
        if pm_working and (threshold or timeout):
            checkpoint_pm(root,pm,last,'runtime_threshold' if threshold else 'timeout_reconcile')
            state['force_new'] = True
            pm.atomic(path,json.dumps(state,ensure_ascii=False))
            try:
                os.killpg(last['pid'], signal.SIGTERM)
            except ProcessLookupError:
                pass
            # A signal receipt is not proof of death. Leave ownership with the old
            # process until a later check actually observes its exit.
            pm_working = alive(last['pid'],last['session'])
            log(root, pm, 'PM stopped; the next wake starts a new session after confirmed exit')
    return pm_working


def adopt_ready(root, pm, state, summary):
    """A stop is only a hint. The transition rechecks the evidence under BEGIN IMMEDIATE."""
    rejected = state.get('adopt_rejected', {})
    changed = False
    for tid, stop in summary.get('stops', {}).items():
        rev = stop.get('adopt_revision')
        if rev is None or rejected.get(tid, {}).get('revision') == rev:
            continue
        attempt = pm._Adoption()
        try:
            with pm.session(root) as db:
                db.begin()
                pm.controller_execute(root, dict(op='transition', actor='调度器', task_id=tid,
                    event_id='auto-adopt-' + uuid.uuid4().hex, expected_revision=rev, state='done',
                    reason='独立检验无保留，自动采用'), _db=db, _applying=attempt)
                db.commit()
            changed = True  # also refresh if a concurrent writer made the hint stale
        except Exception as error:
            if attempt.closing and isinstance(error, pm.TaskError):
                rejected[tid] = dict(revision=rev, reason=str(error)[:300])
            else:
                try:
                    log(root, pm, '自动采用未完成 ' + tid + ' ' + str(error)[:300])
                except OSError:
                    pass
    if changed:
        summary = pm.controller_execute(root, {'op': 'continue', 'detail': True})
    if rejected:
        state['adopt_rejected'] = {k: v for k, v in rejected.items() if k in summary['stops']}
        for a in summary['actions']:
            failure = rejected.get(a.get('task'))
            if a.get('code') == 'adopt' and failure and a['revision'] == failure['revision']:
                a['why'] += '（完成检查未通过：' + failure['reason'] + '）'
    return summary


def advance(root, pm, launcher, settings):
    pm.command_evidence.maintenance(root)
    path = pm.local(root, STATE)
    state = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {'processed_seq': 0}
    last = state.get('pm') or {}
    try:
        cfg, started, lost = prepare_runs(root, pm, launcher, settings)
    except Exception as error:
        try:
            if last.get('pid') and last.get('seen_working') and minutes(last['started_at']) > settings['pm_timeout_minutes']:
                check_pm(root, pm, settings, path, state)
        except Exception as stop_error:
            log(root, pm, f'准备失败：{error}；PM 叫停失败：{stop_error}')
        raise
    pm_working = check_pm(root, pm, settings, path, state)
    if last.get('pid') and not pm_working:
        finish_pm(root, pm, launcher, settings, state, stopped=state.get('force_new', False))
        state['processed_seq'] = last.get('wake_seq', state.get('processed_seq', 0))
        state['pm'] = dict(last, pid=None, finished_at=stamp())
    summary = pm.controller_execute(root, {'op': 'continue', 'detail': True})
    if not summary['paused']:
        if not pm_working and not any(a['kind'] == 'pm_rejected' for a in summary['actions']):
            summary = adopt_ready(root, pm, state, summary)
        done = carry_out(pm, root, launcher, summary)
        if done:
            started += start_queued(pm, root, launcher)
            log(root, pm, 'started: ' + '；'.join(done))
            summary = pm.controller_execute(root, {'op': 'continue', 'detail': True})
    elif started:
        log(root, pm, 'started queued runs: ' + ','.join(started))
    seen = changes(pm, root, state.get('processed_seq', 0), cfg['pm_actor'])
    state['top'] = seen['top']
    if seen['top'] > state.get('rendered_seq', -1):
        state['rendered_seq'] = seen['top']
    if pm_working:
        pm.atomic(path, json.dumps(state, ensure_ascii=False))
        return 'pm_working'
    decisions = [a for a in summary['actions'] if a.get('by') != 'scheduler']
    patrol = minutes(state.get('last_patrol')) >= settings['patrol_minutes']
    settled = seen['person'] or minutes(seen['newest']) * 60 >= settings['settle_seconds'] or minutes(seen['oldest']) * 60 >= settings['max_wait_seconds']
    result = 'idle'
    recovery = decisions[0] if decisions and decisions[0]['kind'] == 'pm_rejected' else None
    can_retry = recovery and recovery['state'] == 'retry' and summary['budget']['left'] > 0
    if recovery and recovery['state'] == 'hold' and state.get('notified_rejection') != recovery['hold_id']:
        state['pending_rejection'] = recovery['hold_id']
        pm.atomic(path, json.dumps(state, ensure_ascii=False))
        message = recovery.get('reason') or recovery['error']
        if notify(root, settings, pm, 'PM 回件待人处理（' + recovery['hold_id'] + '）：' + message + '。说“继续”可再试。') is not False:
            state['notified_rejection'] = state.pop('pending_rejection')
            pm.atomic(path, json.dumps(state, ensure_ascii=False))
    if summary['paused'] and (not decisions or (recovery and recovery['state'] == 'retry')):
        result = 'paused'
    elif recovery and not can_retry:
        result = 'pm_hold' if recovery['state'] == 'hold' else 'budget'
    elif decisions and (can_retry or (seen['count'] and settled) or patrol or lost):
        wake(root, pm, settings, state, dict(summary, actions=decisions, pm_actor=cfg['pm_actor']),
             '巡检' if patrol and not seen['count'] else str(seen['count']) + ' 条新记录')
        result = 'pm_woken'
    elif decisions and seen['count']:
        result = 'settling'  # more changes may follow; the PM gets them together
    elif not decisions:
        state['processed_seq'] = seen['top']
    if patrol:
        state['last_patrol'] = stamp()
    stop = summary['stop']
    items = '；'.join(h['task'] + ' ' + h['why'] for h in summary['human_items'][:5])
    if not (recovery and recovery['state'] == 'hold') and stop in {'needs_human', 'paused', 'idle'} and str(stop) + '|' + items != state.get('last_stop'):
        notify(root, settings, pm, {'needs_human': '需要你处理：' + items, 'paused': '项目已暂停', 'idle': '项目停住了：没有可做的事，也没有在运行的任务'}[stop])
        log(root, pm, 'stop ' + stop + (': ' + items if items else ''))
    state['last_stop'] = str(stop) + '|' + items
    pm.atomic(path, json.dumps(state, ensure_ascii=False))
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--project', type=Path, required=True)
    ap.add_argument('--once', action='store_true')
    ap.add_argument('--service', choices=['launchd', 'systemd', 'cron'], help='print service definition and commands only')
    ap.add_argument('--interval', type=int, help='expected check interval, seconds (>=5); also sets heartbeat expiry')
    a = ap.parse_args()
    if a.interval is not None and a.interval < 5:
        ap.error('--interval must be >=5')
    if a.service:
        print(json.dumps(load('scheduler_service', 'scheduler_service.py').plan(a.project, a.service, a.interval or 60), ensure_ascii=False, indent=2))
        return 0
    while True:
        try:
            result = tick(a.project, a.interval)
        except Exception as error:
            print(json.dumps({'error': str(error)}, ensure_ascii=False), flush=True)
            if a.once:
                return 1
            result = 'error'
        if a.once:
            print(json.dumps({'result': result}), flush=True)
            return 0
        pm = load('scheduler_settings_pm', 'pm_tasks.py')
        seconds = a.interval or dict(DEFAULTS, **json.loads(pm.local(Path(a.project).resolve(), 'management/runtime/platform.json').read_text(encoding='utf-8')))['check_seconds']
        time.sleep(max(5, int(seconds)))


if __name__ == '__main__':
    raise SystemExit(main())
