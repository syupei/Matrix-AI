#!/usr/bin/env python3
"""Host entry for a guarded single conversation: receive, card, handback, resume, decide.

Run as `python3 <project>/matrix/orchestration/tools/host_entry.py --root <project> <step> ...`.
The write guard sees this command before it runs and performs the step itself, with the
host's own hook context; if the step fails the command is refused. The command then only
reads the result back. Run anywhere else it changes nothing.

Grants are not a step: at the next write the guard reads the person's original reply to the
card from the protected session record and grants or refuses by itself.
"""
import argparse
from contextlib import closing
from functools import lru_cache
import importlib.util
import json
from pathlib import Path
import sys
import time

TOOLS = Path(__file__).resolve().parent
NOT_ANSWERS = ('tool', 'meta', 'compact', 'sidechain', 'agent', 'peer', 'notification')


def canon(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def load(name):
    spec = importlib.util.spec_from_file_location('entry_' + name, TOOLS / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def guard():
    return load('write_guard')


@lru_cache(maxsize=1)
def api():
    return load('platform_api')


class Refused(ValueError):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused('入口参数无效：' + message)


def parser():
    top = Parser(prog='host_entry', add_help=False)
    top.add_argument('--root', required=True)
    steps = top.add_subparsers(dest='step', required=True, parser_class=Parser)
    steps.add_parser('receive', add_help=False).add_argument('--task', required=True)
    handback = steps.add_parser('handback', add_help=False)
    handback.add_argument('--run', required=True)
    handback.add_argument('--state', required=True)
    steps.add_parser('resume', add_help=False)
    steps.add_parser('decide', add_help=False).add_argument('--task', required=True)
    card = steps.add_parser('card', add_help=False)
    card.add_argument('--run')
    card.add_argument('--task')
    card.add_argument('--confirmer')
    return top


def read_json(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise Refused('须给本项目内的文件：' + name)
    return json.loads(path.read_text(encoding='utf-8'))


def single_card(receipt):
    """The confirmation card. The agent shows it verbatim; the last line binds this version and scope."""
    evidence = guard().ledger_evidence()
    line = canon(dict(decision='confirm', version=evidence.digest(receipt), scope=receipt['paths'],
                      omitted_item=None, decision_ref=None))
    return '\n'.join(['写正式文件前请确认', f"任务：{receipt['task_id']}（第 {receipt['work_revision']} 版）",
                      '会写的文件：' + '、'.join(receipt['paths']), f"确认人：{receipt['confirmer']}",
                      f'同意就回：{guard().CONFIRM_WORD}', '要改就回：需要进行调整，进入调整对话', line])


# ---- hook side: the guard calls these with the host's own event ----

def hook_action(root, event, words, cwd):
    """Perform one step for a host_entry command seen at PreToolUse. Returns None or the refusal.
    A relative --root is read from the directory the command runs in, never from the hook's own."""
    try:
        args = parser().parse_args(words)
        if (Path(cwd) / args.root).resolve() != root:
            raise Refused('入口须指向本项目')
        step = {'receive': receive, 'handback': handback, 'resume': resume, 'decide': decide}.get(args.step)
        return step(root, event, args) if step else None
    except Refused as error:
        return str(error)
    except (ValueError, KeyError, TypeError, OSError) as error:
        return str(error) or type(error).__name__


def receive(root, event, args):
    task = read_json(root, args.task)
    if not isinstance(task, dict):
        raise Refused('接单文件须为对象')
    evidence = guard().ledger_evidence()
    inputs = task.get('inputs')
    if not isinstance(inputs, list) or not all(isinstance(name, str) for name in inputs):
        raise Refused('接单须列出输入文件')
    shas = {}
    for name in inputs:
        _, folder, relative = evidence.root_reference(root, name)
        path = folder / relative
        if not path.is_file():
            raise Refused('输入文件不在：' + name)
        shas[name] = guard().sha(path)
    writes = task.get('writes_business') is True
    confirmer = task.get('confirmer')
    if writes and not (isinstance(confirmer, str) and confirmer.strip() and '\n' not in confirmer):
        raise Refused('写正式文件的接单须写明确认人')
    assignment = {key: task[key] for key in ('task_id', 'run_id', 'work_revision', 'practice_stage', 'paths')
                  if key in task}
    assignment.update(inputs=inputs, input_sha256=evidence.digest(shas), writes_business=writes)
    if writes:
        assignment['confirmer'] = confirmer.strip()
    receipt = dict(task_id=task.get('task_id'), work_revision=task.get('work_revision'), inputs=inputs,
                   input_sha256=assignment['input_sha256'], outcome='received')
    api().host_task_received(root, event['host'], event['raw'], assignment, receipt)


def handback(root, event, args):
    state = read_json(root, args.state)
    api().host_single_stage(root, event['host'], event['raw'], args.run, state, seal=True)


def resume(root, event, args):
    stop = guard().read(root / guard().STOP, None)
    if not stop:
        raise Refused('没有停工记录')
    binding = guard().frontdesk_binding(root, event['host'], event['raw'], recovery=True)
    if not binding:
        raise Refused('缺可信前台会话')
    session, path = binding
    line = canon(dict(action='resume_after_tamper', **stop))
    shown, reply, refusal = latest_answer(root, event['host'], session, path, line)
    if refusal:
        raise Refused(refusal)
    api().host_resume_after_tamper(root, event['host'], event['raw'], display_id=shown['id'], message_id=reply['id'])


def decide(root, event, args):
    """Team: the front desk session bound in protected config registers one confirmation."""
    platform = api()
    binding = guard().frontdesk_binding(root, event['host'], event['raw'])
    if not binding:
        raise Refused('缺本会话的宿主自检绑定')
    session, path = binding
    principal = platform.frontdesk_principal(root, event['host'], session)
    line = platform.team_display_line(root, args.task)
    shown, reply, refusal = latest_answer(root, event['host'], session, path, line)
    if refusal:
        raise Refused(refusal)
    if problem := guard().card_problem(shown['text'], platform.team_card(
            root, args.task, guard().display_confirmer(shown['text']) or '')):
        raise Refused(problem)
    platform.host_frontdesk_decision(root, principal, event['host'], event['raw'], task_id=args.task,
                                     display_id=shown['id'], message_id=reply['id'], kind='confirm')


def latest_answer(root, host, session, path, line, used=frozenset(), card=None):
    """The latest display carrying line, and the first confirming reply to it that is not yet used.
    The display must carry only this canonical line, and when card is given, every card line verbatim."""
    messages = guard().transcript_messages(host, Path(path), session)
    if messages is None:
        return None, None, '会话记录格式认不出，不能核原话。' + guard().GUARD_OFF_COST
    shown = next((m for m in reversed(messages) if m['role'] == 'assistant' and m['kind'] == 'text'
                  and m['origin'] == 'agent' and line in m['text'].splitlines()), None)
    if shown is None:
        return None, None, '还没有展示本版确认卡'
    if problem := guard().card_problem(shown['text'], card):
        return None, None, problem
    if newer_card(messages, shown):
        return None, None, NEWER_CARD
    found, notes = answers(messages, shown)
    suspect = guard().read(guard().suspect_file(root, host, session), {})
    if suspect.get('rewritten'):
        return None, None, '会话记录在一次认不全的 shell 运行中被改写过，本会话不能再核原话；请换一个新会话接单后再确认'
    for reply in found:
        if reply['id'] in suspect.get('ids', []):
            notes.append('这句是在一次认不全的 shell 运行期间写进会话记录的，不能证明是本人输入；请本人再回一次')
            continue
        if guard().ledger_evidence().digest([str(path), reply['id']]) in used:
            notes.append('这句确认已用过；要再写，请重新展示确认卡并等本人再回')
            continue
        person, label, refusal = guard().reply_identity(root, shown, reply, messages, host)
        if refusal:
            notes.append(refusal)
            continue
        return dict(shown, conversation=session), dict(reply, person=person, evidence=label, conversation=session,
                                                       latest_write_display=shown['order']), None
    return None, None, (notes[0] if notes else '还没有本人对这张确认卡的答复')


# Lines that never close the agent's turn: the card's own question may still follow them.
IN_TURN = ('tool', 'meta', 'sidechain')
ADJUST_WORD = '需要进行调整，进入调整对话'
NEWER_CARD = '这张卡之后又展示了新的确认卡，旧卡上还没用过的答复全部作废；请本人对最新一张卡回复'


def newer_card(messages, shown):
    """Whether the main session showed another card after this one: only the latest card can be answered."""
    start = next(i for i, m in enumerate(messages) if m is shown)
    return any(m['role'] == 'assistant' and m['kind'] == 'text' and m['origin'] == 'agent'
               and guard().is_write_display(m['text']) for m in messages[start + 1:])


def grant_still_answered(root, grant, path):
    """An unused grant stands only while its card is still the latest card and the person's final answer to it is
    still the reply it was granted from: a change of mind, or a newer card, before the first write voids it."""
    messages = guard().transcript_messages(grant['host'], Path(path), grant['session']) if path else None
    if messages is None:
        return False
    shown = next((m for m in messages if m['id'] == grant.get('display_id') and m['role'] == 'assistant'
                  and m['kind'] == 'text'), None)
    if shown is None or newer_card(messages, shown):
        return False
    found, _ = answers(messages, shown)
    return [m['id'] for m in found] == [grant.get('reply_id')]


def card_question(message):
    """Whether a question is a card's own: one question whose options are exactly the card's two replies."""
    asked = message['questions']
    return len(asked) == 1 and sorted(asked[0].get('options') or []) == sorted((guard().CONFIRM_WORD, ADJUST_WORD))


def answers(messages, shown):
    """The person's final answer to one display, up to the next display; and why other lines did not count.

    Only the last answer counts: a later adjustment, or any later reply that is not the card's reply word,
    voids an earlier confirmation. An option answer counts only for this card's own question: the first question
    the main session asked in the card's turn whose one item offers exactly the card's two replies. The answer
    must carry that question's id and come under that question's own key; the same option in any other
    question never confirms."""
    start = next(i for i, m in enumerate(messages) if m is shown)
    g = guard()
    words = {g.confirm_quote(word) for word in g.ledger_evidence().CONFIRM_WORDS}
    own, notes, final, in_turn = None, [], None, True
    for message in messages[start + 1:]:
        if message['role'] == 'assistant':
            if message['kind'] == 'control_question':
                if own is None and in_turn and message['origin'] == 'agent' and card_question(message):
                    own = message
            elif message['origin'] == 'agent' and g.is_write_display(message['text']):
                break
            continue
        if message['kind'] == 'control_answer':
            chosen = g.CONFIRM_WORD in (message.get('answers') or {}).values()
            if message['origin'] in NOT_ANSWERS:
                if chosen:
                    notes.append(g.NOT_A_PERSON.get(message['origin'], '这句不算本人确认'))
                continue
            bound = (own is not None and message['question_id'] == own['question_id']
                     and message.get('answers') == {own['questions'][0].get('question'): g.CONFIRM_WORD})
            final = dict(message, text=g.CONFIRM_WORD if bound else '')
            if chosen and not bound:
                notes.append('控件答复不是这张卡自己那一问的"确认，可继续"：只认展示本卡的同一轮里主会话的那一问'
                             '（只此一项，选项与卡上两个回法逐字相同），并在它自己的问题下作答；别的提问里的同名选项不算')
            continue
        if message['kind'] != 'text' or message['origin'] == 'tool':
            continue
        if message['origin'] not in IN_TURN:
            in_turn = False
        if message['origin'] in NOT_ANSWERS:
            if g.confirm_quote(message['text']) in words:
                notes.append(g.NOT_A_PERSON.get(message['origin'], '这句不算本人确认'))
            continue
        final = message
    if final is None:
        return [], notes
    if g.confirm_quote(final['text']) not in words:
        return [], ['本人在这张卡之后最后回的不是"确认，可继续"（例如要调整），之前的确认作废；按新要求改好后重新展示确认卡',
                    *notes]
    return [final], notes


def try_grant(root, event, *, dry=False):
    """Grant from the person's original reply to the latest card. Returns None when granted, else the refusal.
    dry: only check that a grant could be issued now; nothing is recorded and the reply stays unused."""
    g, host = guard(), event['host']
    store = g.single_store(root)
    if not store.exists() or (root / g.TASK_DB).is_file():
        return '缺本会话的接单回执'
    missing = g.load_store().missing(store)
    if missing:
        return '台账不具备授予所需的能力：' + '、'.join(missing)
    binding = g.frontdesk_binding(root, host, event['raw'])
    if not binding:
        return '本会话缺有效自检或会话记录绑定'
    session, path = binding
    with closing(store.reader()) as db:
        db.execute('BEGIN')
        runs = [receipt['run_id'] for (raw,) in db.execute('SELECT data FROM receipts ORDER BY rowid DESC')
                if (receipt := json.loads(raw)).get('writes_business')
                and g.single_current_receipt(db, receipt['run_id'], host, session) == receipt]
    if not runs:
        return '缺本会话允许写正式文件的接单'
    probe = g.status(root, host, session)
    if not probe.get('passed') or probe.get('protection_failed') or not probe.get('nonce'):
        return '本次写权缺有效自检'
    refusals = []
    for run_id in runs:
        with closing(store.reader()) as db:
            row = db.execute('SELECT data FROM receipts WHERE id=?', (run_id,)).fetchone()
        receipt = json.loads(row[0])
        refusal = grant_receipt(root, host, session, path, receipt, dry=dry)
        if refusal is None:
            return None
        refusals.append(refusal)
    return '；'.join(dict.fromkeys(refusals))


def grant_receipt(root, host, session, path, receipt, *, dry=False):
    """Find the person's final answer to this receipt's card; the platform's one grant writer re-reads and grants."""
    g = guard()
    line = canon(dict(decision='confirm', version=g.ledger_evidence().digest(receipt), scope=receipt['paths'],
                      omitted_item=None, decision_ref=None))
    with closing(g.single_store(root).reader()) as db:
        used = frozenset(key for (key,) in db.execute('SELECT id FROM replies')) if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='replies'").fetchone() else frozenset()
    shown, reply, refusal = latest_answer(root, host, session, path, line, used, card=single_card(receipt))
    if refusal:
        return refusal
    if g.CONFIRM_WORD not in shown['text'] or g.display_confirmer(shown['text']) != receipt.get('confirmer'):
        return '确认卡须点名接单写明的确认人，并写明回法"确认，可继续"'
    try:
        api().host_reply_grant(root, host, session, path, receipt['run_id'], shown['id'], reply['id'], dry=dry)
    except ValueError as error:
        return str(error)
    return None


# ---- command side: reads back only ----

def readback(root, args):
    g = guard()
    store = g.single_store(root)
    if args.step == 'resume':
        return {'resumed': not (root / g.STOP).exists()}
    if args.step == 'decide':
        return {'registered': args.task}
    if args.step == 'card' and args.task:
        return {'card': api().team_card(root, args.task, args.confirmer)}
    run = args.run if args.step != 'receive' else read_json(root, args.task).get('run_id')
    if not store.exists():
        raise Refused('没有接单回执')
    with closing(store.reader()) as db:
        row = db.execute('SELECT data FROM receipts WHERE id=?', (run,)).fetchone()
    if not row:
        raise Refused('没有这次接单：' + str(run))
    receipt = json.loads(row[0])
    if args.step == 'handback':
        return {'handed_back': bool(receipt.get('closed_at')), 'result': receipt.get('handoff_result')}
    if receipt.get('writes_business'):
        return {'received': run, 'card': single_card(receipt)}
    return {'received': run}


def main():
    try:
        args = parser().parse_args()
        root = Path(args.root).resolve()
        result = readback(root, args)
    except (Refused, ValueError, OSError) as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False))
        return 1
    card = result.pop('card', None)
    print(json.dumps(result, ensure_ascii=False))
    if card:
        print('\n' + card)
    return 0


if __name__ == '__main__':
    sys.exit(main())
