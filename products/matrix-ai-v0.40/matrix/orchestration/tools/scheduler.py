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
import signal
import subprocess
import time
import uuid

TOOLS = Path(__file__).resolve().parent
STATE, LOG, LOGS = 'management/runtime/scheduler.json', 'management/runtime/scheduler.log', 'management/runtime/logs/'
DEFAULTS = {'check_seconds': 60, 'patrol_minutes': 60, 'pm_timeout_minutes': 20, 'resume_limit': 0, 'resume_idle_minutes': 60,
            'launch_grace_minutes': 5, 'settle_seconds': 60, 'max_wait_seconds': 300}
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
    db = pm.connect(root, readonly=True)
    try:
        top = db.execute('SELECT COALESCE(MAX(seq),0) FROM events').fetchone()[0]
        rows = db.execute('SELECT actor, command, recorded_at FROM events WHERE seq > ?', (since,)).fetchall()
    finally:
        db.close()
    new = [(r['recorded_at'], json.loads(r['command']).get('op') in pm.platform.HUMAN_OPS) for r in rows
           if r['actor'] != pm_actor or json.loads(r['command']).get('op') in pm.platform.HUMAN_OPS]
    return dict(top=top, count=len(new), newest=max((a for a, _ in new), default=None), oldest=min((a for a, _ in new), default=None),
                person=any(h for _, h in new))


def records(pm, root, kind):
    db = pm.connect(root, readonly=True)
    try:
        return pm.integrity.records(db, kind)
    finally:
        db.close()


def start_queued(pm, root, launcher):
    """Runs recorded but not started yet (spawn: scheduler, and the scheduler's own), and processes of runs recorded as lost."""
    started = []
    for rec in sorted(records(pm, root, 'launch').values(), key=lambda r: r['started_at']):
        if rec['state'] == 'starting' and not rec.get('pid'):
            launcher.spawn(pm, root, rec, pm.platform.SCHEDULER)
            started.append(rec['id'])
        elif rec['state'] == 'lost' and rec.get('pid') and alive(rec['pid'], rec['id']):
            try:
                os.killpg(rec['pid'], signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
    return started


def lost_runs(pm, root, grace):
    """Runs whose wrapper is gone without recording an exit: recorded as lost, which stops their task's run."""
    found = []
    for rec in records(pm, root, 'launch').values():
        if rec['state'] not in pm.platform.ACTIVE:
            continue
        gone = (not rec.get('pid') and minutes(rec['started_at']) > grace) or (rec.get('pid') and not alive(rec['pid'], rec['id']))
        if gone:
            evidence = 'process ' + str(rec['pid']) + ' not found' if rec.get('pid') else 'no process recorded within ' + str(grace) + ' minutes'
            pm.controller_execute(root, dict(op='launch_lost', actor=pm.platform.SCHEDULER, event_id=rec['id'] + '-lost', id=rec['id'], evidence=evidence))
            found.append(rec['id'])
    return found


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
        return
    command = [part.replace('{message}', message) for part in settings['notify']]
    try:
        subprocess.run(command, cwd=root, timeout=30, capture_output=True)
    except (OSError, subprocess.TimeoutExpired) as error:
        log(root, pm, 'notify failed: ' + str(error))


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
    if not stopped and not pm.local(root,'management/runtime/pm-revoked/'+last['session']+'.json').exists():
        consume_pm(root, pm, last)
    pm.controller_execute(root, dict(op='pm_session', actor=pm.platform.SCHEDULER, event_id='pm-session-' + last['session'] + '-' + str(last.get('resumes', 0)),
                          id=last['session'] + ('-' + str(last['resumes']) if last.get('resumes') else ''), reason=last.get('reason'),
                          started_at=last['started_at'], finished_at=last['ended_at'], usage=usage, stopped=stopped))
    checkpoint_pm(root, pm, last, 'run_ended')
    revoke_pm(root, pm, last)
    if path.is_file():
        launcher.pack(path)


def pm_binding(root, pm, db):
    refs = ('management/runtime/platform.json','management/instance-config.json')
    return dict(config=pm.config(db), files={ref:pm.integrity.file_hash(pm,root,ref) if pm.local(root,ref).exists() else None for ref in refs})


def consume_pm(root, pm, last):
    """A PM is also a worker: its stopped process only submits a bounded outbox."""
    pm.require(not pm.local(root, 'management/runtime/pm-revoked/'+last['session']+'.json').exists(), 'PM outbox revoked')
    path = pm.local(root, 'management/runtime/pm-outbox/'+last.get('outbox_id',last['session'])+'.json')
    if not path.is_file(): return False
    pm.require(path.stat().st_size <= 100000 and path.stat().st_nlink == 1, 'bounded private PM outbox required')
    commands = json.loads(path.read_text())
    pm.require(isinstance(commands,list) and len(commands)<=20, 'bounded PM command list required')
    db = pm.connect(root)
    try:
        db.execute('BEGIN IMMEDIATE')
        pm.require(pm_binding(root,pm,db) == last.get('authority'), 'PM authorization changed; new wake required')
        actor = pm.config(db)['pm_actor']
        for n, command in enumerate(commands):
            pm.require(isinstance(command,dict) and not {'actor','event_id'} & command.keys(), 'controller supplies PM identity')
            pm.require(not str(command.get('op','')).startswith('launch_') and command.get('op') != 'pm_session', 'PM cannot impersonate run lifecycle controller')
            pm.controller_execute(root,dict(command,actor=actor,event_id='pm-outbox-'+last.get('outbox_id',last['session'])+':'+str(n)),_db=db)
        db.commit(); return True
    except BaseException:
        db.rollback(); raise
    finally: db.close()


def runtime_state():
    return load('scheduler_runtime_state', 'runtime_state.py')


def checkpoint_pm(root, pm, last, reason):
    runtime = runtime_state()
    if last.get('checkpoint'):
        runtime.read_bundle(root, last['checkpoint'])
        return last['checkpoint']
    summary = pm.controller_execute(root, {'op':'continue', 'detail':True})
    with pm.connect(root, readonly=True) as db: authority = pm_binding(root, pm, db)
    payload = dict(run_id=last['session'], versions=authority,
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
    with pm.connect(root,readonly=True) as db: authority = pm_binding(root,pm,db)
    # A fully reread decision list is bound to this wake, never restored from
    # chat history. Old checkpoints remain evidence; changed authority blocks.
    if last.get('session'):
        checkpoint_pm(root, pm, last, 'before_new_wake')
    card = runtime_state().write_bundle(root, 'state_card', dict(run_id=session,
        versions=authority, authorization=authority['config'], pending=summary.get('human_items',[]),
        next=summary['actions'], evidence=[last['checkpoint']] if last.get('checkpoint') else []))
    if last.get('session'):
        def current():
            with pm.connect(root,readonly=True) as db: return pm_binding(root,pm,db)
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
    state['pm'] = dict(pid=None, session=session, started_at=stamp(), resumes=resumes,
                      wake_seq=state['top'], finished_at=None, reason=reason,
                      authority=authority, outbox_id=outbox_id, card=card, starting=True)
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
    state.pop('force_new', None)
    log(root, pm, 'started PM session ' + session + ' (' + reason + ')')


def tick(project, interval=None):
    """One check; a second scheduler on the same project waits for the first instead of waking a second PM."""
    root = Path(project).resolve()
    pm = load('scheduler_pm_tasks', 'pm_tasks.py')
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
    db = pm.connect(root, readonly=True)
    try:
        runtime = pm.integrity.records(db, 'runtime_owner').get('project', {'mode':'local'})
    finally:
        db.close()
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
    heartbeat = dict(checked_at=stamp(), check_seconds=seconds, result='checking')
    pm.atomic(pm.local(root, service.HEARTBEAT), json.dumps(heartbeat))
    try:
        result = advance(root, pm, launcher, settings)
    except Exception:
        heartbeat['result'] = 'error'
        pm.atomic(pm.local(root, service.HEARTBEAT), json.dumps(heartbeat))
        raise
    heartbeat.update(result=result, checked_at=stamp())
    pm.atomic(pm.local(root, service.HEARTBEAT), json.dumps(heartbeat))
    pm.render(root)
    return result


def advance(root, pm, launcher, settings):
    path = pm.local(root, STATE)
    state = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {'processed_seq': 0}
    cfg = pm.controller_execute(root, {'op': 'status'})['config']
    started = start_queued(pm, root, launcher)
    lost = lost_runs(pm, root, settings['launch_grace_minutes'])
    if lost:
        log(root, pm, 'runs gone without an exit record: ' + ','.join(lost))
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
        timeout = minutes(last['started_at']) > settings['pm_timeout_minutes']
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
        if not pm_working:
            finish_pm(root, pm, launcher, settings, state, stopped=state.get('force_new', False))
            state['processed_seq'] = last.get('wake_seq', state.get('processed_seq', 0))
            state['pm'] = dict(last, pid=None, finished_at=stamp())
    summary = pm.controller_execute(root, {'op': 'continue', 'detail': True})
    if not summary['paused']:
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
        path.write_text(json.dumps(state, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
        return 'pm_working'
    decisions = [a for a in summary['actions'] if a.get('by') != 'scheduler']
    patrol = minutes(state.get('last_patrol')) >= settings['patrol_minutes']
    settled = seen['person'] or minutes(seen['newest']) * 60 >= settings['settle_seconds'] or minutes(seen['oldest']) * 60 >= settings['max_wait_seconds']
    result = 'idle'
    if decisions and ((seen['count'] and settled) or patrol or lost):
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
    if stop in {'needs_human', 'paused', 'idle'} and str(stop) + '|' + items != state.get('last_stop'):
        notify(root, settings, pm, {'needs_human': '需要你处理：' + items, 'paused': '项目已暂停', 'idle': '项目停住了：没有可做的事，也没有在运行的任务'}[stop])
        log(root, pm, 'stop ' + stop + (': ' + items if items else ''))
    state['last_stop'] = str(stop) + '|' + items
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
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
        except (ValueError, OSError, KeyError) as error:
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
