"""Codex adapter (host-adapter/1): reports facts only; the core decides.

Its records carry no per-line origin mark and its hooks report no resume, so it
declares neither capability and the core lowers the tier accordingly.
"""
import importlib.util
import json
import os
from pathlib import Path
import re

_spec = importlib.util.spec_from_file_location('matrix_host_contract', Path(__file__).with_name('contract.py'))
contract = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(contract)

NAME = 'codex'
CONTRACT = 'host-adapter/1'
CAPABILITIES = ('post_tool_use',)
PRE_WRITE = 'hooks'
RECORD_SUFFIXES = ('.jsonl',)
SKILLS_DIRS = ('.agents/skills',)
PROJECT_CONFIG = '.codex/config.toml'
PROJECT_LAYERS = (PROJECT_CONFIG, '.codex/hooks.json')
PROGRAMS = ('codex',)
# The desktop app reports its shell as Bash.
SHELL_TOOLS = frozenset({'bash', 'shell', 'exec_command', 'shell_command'})
# The desktop app prefixes its agent tools; its own running summary touches no file.
NO_WRITE_TOOLS = frozenset({'read', 'glob', 'grep', 'webfetch', 'websearch', 'task', 'agent', 'spawn_agent',
                            'sendmessage', 'send_message', 'send_input', 'wait', 'wait_agent', 'list_agents',
                            'tool_search', 'mcp__codex_app__update_running_summary',
                            *('collaboration' + name for name in ('spawn_agent', 'wait_agent', 'send_message',
                                                                  'list_agents'))})
SPAWN_PROMPT = 'message'
SPAWN_TOOLS = frozenset({'task', 'agent', 'spawn_agent', 'collaborationspawn_agent'})
RESUME_TOOLS = frozenset({'sendmessage', 'send_message', 'send_input', 'collaborationsend_message'})
AFFAIR_TOOLS = frozenset({'apply_patch'})
SHELL_WORKDIR = True
# session_meta.source: an interactive window, or a program driving the host from outside.
INTERACTIVE = frozenset({'vscode', 'cli'})
PROGRAM_SOURCES = frozenset({'exec'})
TYPED = ('user.text',)
# Lines the host itself writes into the record with the user role. Its automation heartbeats are notices, marked
# user.heartbeat, or, in older records, user.text with the text opening <heartbeat>. Content it inserts (environment,
# plugin recommendations, instruction files, app pages) carries these item-kind prefixes; such a line is meta.
HEARTBEAT_KIND, HEARTBEAT_TEXT = 'user.heartbeat', '<heartbeat>'
INSERTED_KINDS = ('environments.', 'plugins.', 'agents_md.', 'additional_content.')
SESSION_MARKER = 'CODEX_THREAD_ID'  # not yet seen in a real hook environment; absence proves nothing
# Set by this host for the processes it starts (its sandbox, its npm launcher). A person's own CODEX_* settings,
# such as CODEX_HOME or keys for `codex exec`, are not markers.
MARKERS = (SESSION_MARKER, 'CODEX_SANDBOX', 'CODEX_SANDBOX_NETWORK_DISABLED', 'CODEX_MANAGED_BY_NPM')


def home():
    return Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex')))


def config_paths(root):
    return [*(root / rel for rel in PROJECT_LAYERS), home() / 'config.toml', home() / 'requirements.toml',
            Path('/etc/codex/requirements.toml')]


def record_roots():
    return [home() / 'sessions', home() / 'archived_sessions']


def transcript_root():
    return home() / 'sessions'


GUARD_BEGIN = '# matrix-ai:write-guard begin'
GUARD_END = '# matrix-ai:write-guard end'


def install_hooks(before, command):
    config = (before or b'').decode()
    block = '\n' + GUARD_BEGIN + '\n[hooks]\n' + ''.join(
        f'[[hooks.{event}]]\nmatcher = "*"\n[[hooks.{event}.hooks]]\ntype = "command"\ncommand = '
        + json.dumps(command, ensure_ascii=False) + '\n' for event in ('PreToolUse', 'PostToolUse')
    ) + GUARD_END + '\n'
    if GUARD_BEGIN in config or GUARD_END in config:
        if config.count(GUARD_BEGIN) == config.count(GUARD_END) == 1 and block in config:
            return before
        raise ValueError('已有受管守卫块变化，须先检查')
    if config.strip():
        try:
            import tomllib
        except ImportError:
            raise ValueError('当前 Python 无 TOML 解析器，保留已有项目配置') from None
        parsed = tomllib.loads(config)
        if 'hooks' in parsed or (parsed.get('features') or {}).get('hooks') is False:
            raise ValueError('已有钩子或关闭钩子的配置，须先检查')
        tomllib.loads(config + block)
    return (config + block).encode()


def hook_policy(rel, path, *, legacy=False, toml=None):
    if rel == PROJECT_CONFIG:
        if toml is None:
            raise ValueError('no TOML parser')
        value = toml.loads(path.read_text()) if path.is_file() else {}
        return [value.get('hooks'), value.get('features', {}).get('hooks') is False]
    value = json.loads(path.read_text()) if path.is_file() else {}
    if legacy:
        return [value, value.get('disableAllHooks') is True]
    hooks = {event: [dict(row, hooks=commands) for row in rows
                     if (commands := [hook for hook in row.get('hooks', [])
                                      if 'write_guard.py' in hook.get('command', '')])]
             for event, rows in value.get('hooks', {}).items()}
    return [{event: rows for event, rows in hooks.items() if rows}, value.get('disableAllHooks') is True]


def parse_event(value):
    child = value.get('agent_id')
    inputs = value.get('tool_input') or {}
    return dict(host=NAME, event=value.get('hook_event_name'), source=value.get('source'),
                name=value['tool_name'] if isinstance(value.get('tool_name'), str) else '',
                session=value.get('session_id'), child=child, child_call=bool(child or value.get('agent_type')),
                call=value.get('tool_use_id') or value.get('call_id'),
                cwd=value.get('cwd'), transcript=value.get('transcript_path'),
                permission_mode=value.get('permission_mode'),
                tool=str(value.get('tool_name', '')).lower(), inputs=inputs,
                workdir=inputs.get('workdir') if isinstance(inputs, dict) else None)


def start_source(event):
    return None


def patch_targets(patch):
    """Read headers as the host does: lines split on \\n less one \\r, then trimmed; doubt refuses the whole patch."""
    found = []
    for line in patch.split('\n'):
        line = line[:-1] if line.endswith('\r') else line
        text = line.strip()
        if text[:1] in {'+', '-', '@'} or text in {'*** Begin Patch', '*** End Patch', '*** End of File'}:
            continue
        if head := re.fullmatch(r'\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)', text):
            if re.search('[\x00-\x08\x0a-\x1f\x7f\x85  ]', line):
                return None
            found.append(head[1])
        elif re.match(r'\*\*\*\s*(?:add|update|delete|move|begin|end)\b', text, re.I):
            return None  # a header the host may read differently
    return found or None


DRAIN_TOOLS = frozenset({'collaborationwait_agent', 'collaborationlist_agents',
                         'mcp__codex_app__update_running_summary'})
HOST_NO_WRITE = frozenset({
    'TodoWrite', 'TaskCreate', 'TaskUpdate', 'TaskList', 'TaskGet', 'EnterPlanMode', 'ExitPlanMode',
    'update_plan',
})


def classify(event):
    if event.get('name') in HOST_NO_WRITE:
        return 'read', None
    tool, inputs = event['tool'], event['inputs']
    if tool in NO_WRITE_TOOLS:
        return 'read', None
    if tool in SHELL_TOOLS:
        return 'shell', inputs
    if tool == 'apply_patch':
        fields = [inputs] if isinstance(inputs, str) else [inputs[k] for k in ('patch', 'input', 'command') if k in inputs]
        if not fields or any(field != fields[0] for field in fields) or not isinstance(patch := fields[0], str):
            return 'unknown', None  # fields that disagree leave the target unknown, as cmd and command do for shells
        found = patch_targets(patch)
        return ('write', found) if found else ('unknown', None)
    return 'unknown', None


def deny_output(reason):
    return 0, json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                                 'permissionDecisionReason': reason}}, ensure_ascii=False), None


def env_findings(env, session, *, own):
    if own:
        marked = env.get(SESSION_MARKER)
        return [f'{SESSION_MARKER} 指向另一会话'] if marked and marked != session else []
    return [name for name in MARKERS if env.get(name)]


def read_messages(path, session):
    found, source = [], None
    with Path(path).open(encoding='utf-8') as stream:
        for order, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
            except ValueError:
                raise contract.Unreadable(f'第 {order} 行不是 JSON') from None
            payload = row.get('payload') if isinstance(row, dict) else None
            if not isinstance(payload, dict):
                raise contract.Unreadable(f'第 {order} 行不是记录')
            if order == 1:
                source = payload.get('source')
                if (row.get('type') != 'session_meta' or payload.get('id') != session
                        or payload.get('forked_from_id') or not isinstance(source, str)):
                    raise contract.Unreadable('会话头不是本会话的原始记录')
                continue
            if row.get('type') != 'response_item' or payload.get('type') != 'message':
                continue
            role, content = payload.get('role'), payload.get('content')
            if role not in ('user', 'assistant') or not isinstance(content, list):
                continue
            kinds = 'output_text' if role == 'assistant' else 'input_text'
            if not all(isinstance(item, dict) and item.get('type') == kinds for item in content):
                found.append(contract.message(id=order, order=order, role=role,
                                              origin='agent' if role == 'assistant' else 'unknown'))
                continue
            text = ''.join(str(item.get('text', '')) for item in content)
            if role == 'assistant':
                found.append(contract.message(id=order, order=order, role=role, text=text, origin='agent'))
                continue
            meta = payload.get('internal_chat_message_metadata_passthrough') or {}
            items = meta.get('content_item_kinds') if isinstance(meta, dict) else None
            provenance = {(m.get('provenance') or {}).get('type') for m in meta.get('content_item_metadata', [])
                          if isinstance(m, dict)} if isinstance(meta, dict) else {None}
            typed = isinstance(items, list) and items and all(item in TYPED for item in items) and provenance <= {'user'}
            if isinstance(items, list) and HEARTBEAT_KIND in items or text.lstrip().startswith(HEARTBEAT_TEXT):
                origin = 'notification'
            elif isinstance(items, list) and items and all(isinstance(item, str) and item.startswith(INSERTED_KINDS)
                                                          for item in items):
                origin = 'meta'
            else:
                origin = ('unknown' if not typed else 'program' if source in PROGRAM_SOURCES
                          else 'typed' if source in INTERACTIVE else 'unknown')
            found.append(contract.message(id=order, order=order, role=role, text=text, origin=origin))
    return found
