"""Claude Code adapter (host-adapter/1): reports facts only; the core decides."""
import importlib.util
import json
import os
from pathlib import Path

_spec = importlib.util.spec_from_file_location('matrix_host_contract', Path(__file__).with_name('contract.py'))
contract = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(contract)

NAME = 'claude'
CONTRACT = 'host-adapter/1'
# Lines carry origin.kind; SessionStart reports startup/resume; option answers are written as tool results.
CAPABILITIES = ('origin_marks', 'resume_marker', 'control_answers', 'post_tool_use')
PRE_WRITE = 'hooks'
RECORD_SUFFIXES = ('.jsonl',)
SKILLS_DIRS = ('.claude/skills',)
PROJECT_CONFIG = '.claude/settings.json'
PROJECT_LAYERS = (PROJECT_CONFIG, '.claude/settings.local.json')
PROGRAMS = ('claude',)
SHELL_TOOLS = frozenset({'bash'})
NO_WRITE_TOOLS = frozenset({'read', 'glob', 'grep', 'webfetch', 'websearch', 'task', 'agent', 'spawn_agent',
                            'sendmessage', 'send_message', 'send_input', 'wait', 'wait_agent', 'list_agents',
                            'tool_search', 'askuserquestion'})
# Match desktop names exactly: case folding could also admit a different MCP server.
BACKGROUND_TOOLS = frozenset({'TaskOutput', 'KillShell'})
DRAIN_TOOLS = BACKGROUND_TOOLS | {'ListAgents'}
HOST_NO_WRITE = frozenset({
    'TodoWrite', 'TaskCreate', 'TaskUpdate', 'TaskList', 'TaskGet', 'EnterPlanMode', 'ExitPlanMode',
    'ToolSearch', 'SubagentHandback', 'TaskStop', 'PushNotification', 'ReadNotifications', 'ListAgents',
    'mcp__ccd_turn__update_plan', 'mcp__ccd_turn__wrap_up',
    'mcp__ccd_session__mark_chapter', 'mcp__ccd_session__dismiss_task',
    'mcp__ccd_session__read_widget_context', 'mcp__ccd_session__read_app_message',
    'mcp__ccd_session__list_start_targets',
    'mcp__ccd_view__get_layout', 'mcp__ccd_view__show_pane',
    'mcp__ccd_view__close_pane', 'mcp__ccd_view__set_transcript_view',
})
WRITE_TOOLS = frozenset({'write', 'edit', 'multiedit', 'notebookedit'})
CHILD_STOP = 'SubagentStop'
SPAWN_PROMPT = 'prompt'
SPAWN_TOOLS = frozenset({'task', 'agent', 'spawn_agent'})
RESUME_TOOLS = frozenset({'sendmessage', 'send_message', 'send_input'})
AFFAIR_TOOLS = frozenset({'write', 'edit', 'multiedit'})
SHELL_WORKDIR = False
CONTROL_TOOL = 'AskUserQuestion'
# Entry points where a person sits at the host's own window; anything else is a program or unknown.
INTERACTIVE = frozenset({'claude-desktop', 'cli'})
PROGRAM_ENTRY = 'sdk-'
# Set by this host for the processes it starts; inherited by anything those processes start.
SESSION_MARKER = 'CLAUDE_CODE_SESSION_ID'
MARKERS = ('CLAUDECODE', SESSION_MARKER, 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_PID')


def home():
    return Path(os.environ.get('CLAUDE_CONFIG_DIR', str(Path.home() / '.claude')))


def config_paths(root):
    """Every layer that can add, override or switch off hooks: project, project-local, user, managed."""
    return [*(root / rel for rel in PROJECT_LAYERS), home() / 'settings.json',
            Path('/etc/claude-code/managed-settings.json'),
            Path('/Library/Application Support/ClaudeCode/managed-settings.json')]


def record_roots():
    """Where this host keeps conversation records; all of it is protected."""
    return [home() / 'projects']


def transcript_root():
    return home() / 'projects'


def install_hooks(before, command):
    value = json.loads(before or b'{}')
    if not isinstance(value, dict) or not isinstance(value.setdefault('hooks', {}), dict):
        raise ValueError('已有钩子配置不是可合并对象')
    for event in ('PreToolUse', 'PostToolUse', 'SessionStart', 'SubagentStop'):
        rows = value['hooks'].setdefault(event, [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(
                row.get('hooks'), list) for row in rows):
            raise ValueError('已有钩子定义冲突：' + event)
        hook = {'hooks': [{'type': 'command', 'command': command}]}
        if event in ('PreToolUse', 'PostToolUse'):
            hook['matcher'] = '*'
        if hook not in rows:
            if any('write_guard.py' in json.dumps(row) for row in rows):
                raise ValueError('已有守卫命令不同，须先检查')
            rows.append(hook)
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode()


def hook_policy(rel, path, *, legacy=False, toml=None):
    """The part of a project layer that decides whether the guard runs."""
    value = json.loads(path.read_text()) if path.is_file() else {}
    hooks = {event: [row for row in rows if 'write_guard.py' in json.dumps(row)]
             for event, rows in value.get('hooks', {}).items()}
    return [{event: rows for event, rows in hooks.items() if rows}, value.get('disableAllHooks') is True]


def parse_event(value):
    child = value.get('agent_id')
    inputs = value.get('tool_input') or {}
    return dict(host=NAME, event=value.get('hook_event_name'), source=value.get('source'),
                session=value.get('session_id'), child=child, child_call=bool(
                    child or value.get('agent_type') or value.get('hook_event_name') == CHILD_STOP),
                call=value.get('tool_use_id') or value.get('call_id'),
                cwd=value.get('cwd'), transcript=value.get('transcript_path'),
                permission_mode=value.get('permission_mode'),
                name=value['tool_name'] if isinstance(value.get('tool_name'), str) else '',
                tool=str(value.get('tool_name', '')).lower(), inputs=inputs,
                workdir=inputs.get('workdir') if isinstance(inputs, dict) else None)


def start_source(event):
    return event['source'] if event['event'] == 'SessionStart' else None


def classify(event):
    if event.get('name') in BACKGROUND_TOOLS and event.get('session') and not event.get('child_call'):
        return 'read', None
    if event.get('name') in HOST_NO_WRITE:
        return 'read', None
    tool, inputs = event['tool'], event['inputs']
    if tool in NO_WRITE_TOOLS:
        return 'read', None
    if tool in SHELL_TOOLS:
        return 'shell', inputs
    if tool in WRITE_TOOLS and isinstance(inputs, dict):
        path = inputs.get('file_path') or inputs.get('notebook_path')
        return ('write', [path]) if isinstance(path, str) and path else ('unknown', None)
    return 'unknown', None


def deny_output(reason):
    """Exit code 2 with the reason on stderr is this host's refusal."""
    return 2, None, reason


def env_findings(env, session, *, own):
    if own:
        marked = env.get(SESSION_MARKER)
        return [f'{SESSION_MARKER} 指向另一会话'] if marked and marked != session else []
    return [name for name in MARKERS if env.get(name)]


def _not_typed(row):
    """Lines the host inserted or relayed: never anyone's answer, whatever else the line says."""
    if row.get('isSidechain') or row.get('agentId'):
        return 'sidechain'
    if row.get('isCompactSummary'):
        return 'compact'
    if row.get('isMeta'):
        return 'meta'
    origin = row.get('origin')
    kind = origin.get('kind') if isinstance(origin, dict) else None
    if kind in ('peer', 'task-notification'):
        return {'peer': 'peer'}.get(kind, 'notification')
    turn = row.get('turnOrigin')
    if turn in ('peer', 'task_notification', 'scheduled', 'host_synthetic'):
        return {'peer': 'peer', 'host_synthetic': 'meta'}.get(turn, 'notification')
    return None


def _program(row):
    return str(row.get('entrypoint', '')).startswith(PROGRAM_ENTRY) and 'sdk' in (row.get('turnOrigin'),
                                                                                    row.get('promptSource'))


def _origin(row):
    if inserted := _not_typed(row):
        return inserted
    origin = row.get('origin')
    human = isinstance(origin, dict) and origin.get('kind') == 'human'
    if human and (_program(row) or str(row.get('entrypoint', '')).startswith(PROGRAM_ENTRY)):
        return 'unknown'  # marks that disagree (typed by a person, sent by a program) prove neither
    if human:
        return 'human'
    if isinstance(origin, dict):
        return 'unknown'
    return 'program' if _program(row) else 'unknown'


def _answer_origin(row):
    """Option answers are tool results: who chose is read from the entry point, after the same exclusions."""
    if inserted := _not_typed(row):
        return inserted
    entry = str(row.get('entrypoint', ''))
    origin = row.get('origin')
    if entry in INTERACTIVE and not _program(row) and (not isinstance(origin, dict) or origin.get('kind') == 'human'):
        return 'human'
    if entry.startswith(PROGRAM_ENTRY) and not (isinstance(origin, dict) and origin.get('kind') == 'human'):
        return 'program'
    return 'unknown'


def read_messages(path, session):
    found = []
    with Path(path).open(encoding='utf-8') as stream:
        for order, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
            except ValueError:
                raise contract.Unreadable(f'第 {order} 行不是 JSON') from None
            if not isinstance(row, dict):
                raise contract.Unreadable(f'第 {order} 行不是记录')
            uuid, kind = row.get('uuid'), row.get('type')
            if not uuid or row.get('sessionId') != session or kind not in ('user', 'assistant'):
                continue
            message = row.get('message') or {}
            content = message.get('content')
            if message.get('role') != kind:
                continue
            blocks = [{'type': 'text', 'text': content}] if isinstance(content, str) else content
            if not isinstance(blocks, list) or not all(isinstance(b, dict) for b in blocks):
                raise contract.Unreadable(f'第 {order} 行的正文格式未知')
            if kind == 'assistant':
                origin = 'sidechain' if row.get('isSidechain') or row.get('agentId') else 'agent'
                text = ''.join(b.get('text', '') for b in blocks if b.get('type') == 'text')
                if text.strip():
                    found.append(contract.message(id=uuid, order=order, role='assistant', text=text, origin=origin))
                for block in blocks:
                    if block.get('type') == 'tool_use' and block.get('name') == CONTROL_TOOL and block.get('id'):
                        questions = [dict(question=q.get('question'), options=[o.get('label') for o in q.get('options', [])
                                                                               if isinstance(o, dict)])
                                     for q in (block.get('input') or {}).get('questions', []) if isinstance(q, dict)]
                        found.append(contract.message(
                            id=block['id'], order=order, role='assistant', kind='control_question', origin=origin,
                            text='\n'.join(str(q['question']) for q in questions), question_id=block['id'],
                            questions=questions))
                continue
            results = [b for b in blocks if b.get('type') == 'tool_result']
            answered = row.get('toolUseResult')
            if results:
                if (len(results) == 1 and isinstance(answered, dict) and isinstance(answered.get('answers'), dict)
                        and isinstance(answered.get('questions'), list)):
                    answers = {str(k): v for k, v in answered['answers'].items() if isinstance(v, str)}
                    found.append(contract.message(
                        id=uuid, order=order, role='user', kind='control_answer', origin=_answer_origin(row),
                        text='\n'.join(answers.values()), question_id=results[0].get('tool_use_id'), answers=answers))
                else:
                    found.append(contract.message(id=uuid, order=order, role='user', origin='tool'))
                continue
            text = ''.join(b.get('text', '') for b in blocks if b.get('type') == 'text')
            found.append(contract.message(id=uuid, order=order, role='user', text=text, origin=_origin(row)))
    return found
