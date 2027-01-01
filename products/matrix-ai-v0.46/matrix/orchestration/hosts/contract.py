"""Host adapter contract host-adapter/1: adapters report facts, the core decides.

An adapter turns one host's configuration, hook events and conversation records
into the shapes below. It never judges, never writes a ledger and has no
"approved" field. The core caps the control tier by the capabilities an adapter
declares; a missing capability lowers the tier, it is never assumed.

Two capabilities are reserved for an outer platform; no adapter in this package declares them:
- authenticated_speaker: the platform names who spoke. A message then carries
  speaker = {platform, speaker, method}. The core takes it only from an adapter the
  person registered as a platform adapter at install time; from any other adapter it
  counts as absent.
- pre_execution_gate: the platform asks the core before every file write or command
  (the managed write channel), instead of host hooks.
The core's tier table (write_guard.CEILINGS, tier_ceiling) caps the tier line by line:
only a line whose speaker the core accepted (registered adapter, valid speaker) reaches
the platform rows, "受控：平台认证发话人，写前判定" with the gate and "部分受控：写入只在交付时核"
without it; any other line takes its record's evidence row, and a program-driven line
never rises above the external-driver row. The adapter's capabilities alone raise nothing.

Each adapter declares where its evidence comes from and how writes reach the core
before they happen, so a new host needs no change to the core:
- RECORD_SUFFIXES: its conversation records are files with these suffixes under
  transcript_root(); read_messages turns one into messages.
- PRE_WRITE: 'hooks' (the host runs the core's hook before each tool call; the adapter
  then also supplies HOOK_ENTRY), 'platform_gate' (the platform asks the core itself;
  needs pre_execution_gate) or None (nothing reaches the core before a write: never
  granted, every write is checked only at delivery).
- SKILLS_DIRS: the project folders this host loads skills from; the core protects them.
The adapters are the modules in this protected folder of the installed package: adding
or changing one is a change to protected files and stops work until the person checks. Existing entries: the matrix-platform/1 command line
does not authenticate its caller and counts only as an external driver; the Python
handle's principal is authenticated by its host and is what a platform adapter would
turn into a speaker; a remote API wrapper is not scheduled.

The contract uses host-adapter/<integer major version>. The core rejects a
different contract name or a higher major version. New capabilities and fields
must default to the most conservative tier when absent. Additions keep the major version.
"""
import importlib.util
from pathlib import Path

CONTRACT = 'host-adapter/1'
CAPABILITIES = ('origin_marks', 'resume_marker', 'control_answers', 'post_tool_use', 'authenticated_speaker',
                'pre_execution_gate')
SPEAKER = ('platform', 'speaker', 'method')
REQUIRED = ('NAME', 'CONTRACT', 'CAPABILITIES', 'PRE_WRITE', 'RECORD_SUFFIXES', 'SKILLS_DIRS', 'PROGRAMS',
            'SHELL_TOOLS', 'NO_WRITE_TOOLS', 'AFFAIR_TOOLS', 'SHELL_WORKDIR', 'record_roots', 'transcript_root',
            'classify', 'read_messages', 'env_findings')
# What a hook-based adapter adds: its project configuration and the hook plumbing.
HOOK_ENTRY = ('PROJECT_CONFIG', 'PROJECT_LAYERS', 'config_paths', 'install_hooks', 'hook_policy', 'parse_event',
              'deny_output')
PRE_WRITE = ('hooks', 'platform_gate', None)
ROLES = ('user', 'assistant')
KINDS = ('text', 'control_question', 'control_answer')
# Where a user-role line came from. Only the core decides which of these may confirm.
ORIGINS = ('human', 'typed', 'program', 'peer', 'notification', 'meta', 'tool', 'sidechain', 'compact', 'agent',
           'unknown')
CLASSES = ('read', 'shell', 'write', 'unknown')


class Unreadable(ValueError):
    """The record exists but its format is not what this adapter knows."""


def load(path):
    spec = importlib.util.spec_from_file_location('matrix_host_' + Path(path).stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    missing = [name for name in REQUIRED if not hasattr(module, name)]
    if not missing and getattr(module, 'PRE_WRITE', None) == 'hooks':
        missing = [name for name in HOOK_ENTRY if not hasattr(module, name)]
    if missing or module.CONTRACT.split('/')[0] != CONTRACT.split('/')[0]:
        raise ValueError(f'{Path(path).name}: not a {CONTRACT} adapter ({", ".join(missing) or module.CONTRACT})')
    if int(module.CONTRACT.split('/')[1]) > int(CONTRACT.split('/')[1]):
        raise ValueError(f'{Path(path).name}: adapter needs a newer core ({module.CONTRACT})')
    if set(module.CAPABILITIES) - set(CAPABILITIES):
        raise ValueError(f'{Path(path).name}: unknown capability')
    if module.PRE_WRITE not in PRE_WRITE or (module.PRE_WRITE == 'platform_gate'
                                             and 'pre_execution_gate' not in module.CAPABILITIES):
        raise ValueError(f'{Path(path).name}: PRE_WRITE is hooks, platform_gate (with pre_execution_gate) or None')
    if not (module.RECORD_SUFFIXES and all(isinstance(s, str) and s.startswith('.') for s in module.RECORD_SUFFIXES)
            and all(isinstance(d, str) and d and not d.startswith('/') and '..' not in d.split('/')
                    for d in module.SKILLS_DIRS)):
        raise ValueError(f'{Path(path).name}: RECORD_SUFFIXES are file suffixes; SKILLS_DIRS are project folders')
    # 可选声明只细分已有只读工具。缺声明时无法举证，不能自行跳过子路。
    spawn, resume = (getattr(module, key, ()) for key in ('SPAWN_TOOLS', 'RESUME_TOOLS'))
    if (any(not isinstance(names, (tuple, list, set, frozenset)) or
            any(not isinstance(n, str) or not n or n not in module.NO_WRITE_TOOLS for n in names)
            for names in (spawn, resume)) or set(spawn).intersection(resume)):
        raise ValueError(f'{path}: 子代理创建、续派须为互斥的只读工具名')
    if getattr(module, 'SPAWN_PROMPT', None) not in (None, 'message', 'prompt'):
        raise ValueError(f'{path}: 未知探测任务字段')
    if getattr(module, 'CHILD_STOP', None) not in (None, 'SubagentStop'):
        raise ValueError(f'{path}: 未知子代理停止事件')
    if hasattr(module, 'CHILD_UNAVAILABLE'):
        reason = module.CHILD_UNAVAILABLE
        if spawn or resume or not isinstance(reason, str) or not reason.strip():
            raise ValueError(f'{path}: 子路不适用须注明原因且无派发工具')
    if hasattr(module, 'contract'):
        module.contract.Unreadable = Unreadable  # one class for the core and every adapter it loads
    return module


def adapters(folder=None, allowed=None):
    """Every adapter module in the (protected) adapter folder; this file is the contract, not an adapter.
    allowed: when given, only these files may run; any other is skipped before it is executed."""
    folder = Path(folder or Path(__file__).resolve().parent)
    found = {}
    for path in sorted(folder.glob('*.py')):
        if path.name == Path(__file__).name or path.name.startswith('_'):
            continue
        if allowed is not None and path not in allowed:
            continue
        module = load(path)
        if module.NAME in found:
            raise ValueError('two adapters for one host: ' + module.NAME)
        found[module.NAME] = module
    return found


def hooked(adapter):
    """True when this adapter's host runs the core's hook before each tool call."""
    return adapter.PRE_WRITE == 'hooks'


def message(*, id, order, role, kind='text', text='', origin='unknown', person=None, question_id=None,
            questions=None, answers=None, speaker=None):
    """The one message shape every adapter returns."""
    return dict(id=id, order=order, role=role, kind=kind, text=text, origin=origin, person=person,
                question_id=question_id, questions=questions or [], answers=answers or {}, speaker=speaker)


def speaker_problem(adapter, speaker):
    """Why a reported speaker breaks the contract, or None. Absent is always allowed."""
    if speaker is None:
        return None
    if 'authenticated_speaker' not in adapter.CAPABILITIES:
        return 'a speaker needs the authenticated_speaker capability'
    if not isinstance(speaker, dict) or set(speaker) != set(SPEAKER) or not all(
            isinstance(speaker[k], str) and speaker[k].strip() and '\n' not in speaker[k] for k in SPEAKER):
        return 'a speaker names platform, speaker and method'
    return None


def conformance(adapter, path, session):
    """Shared self-test for an adapter and its real-format fixtures; returns the problems found."""
    problems, last = [], 0
    for item in adapter.read_messages(Path(path), session):
        where = f'{Path(path).name}:{item.get("order")}'
        if set(item) != set(message(id=0, order=0, role='user')):
            problems.append(where + ' fields differ from the contract')
            continue
        if type(item['order']) is not int or item['order'] < last:
            problems.append(where + ' order must be a non-decreasing line number')
        last = item['order'] if type(item['order']) is int else last
        if item['role'] not in ROLES or item['kind'] not in KINDS or item['origin'] not in ORIGINS:
            problems.append(where + ' role, kind or origin outside the contract')
        if not isinstance(item['text'], str):
            problems.append(where + ' text must be a string')
        if (item['role'] == 'assistant') != (item['origin'] == 'agent' or item['role'] == 'assistant'
                                              and item['origin'] == 'sidechain'):
            problems.append(where + ' only the agent writes assistant lines')
        if item['kind'] == 'control_answer' and (item['role'] != 'user' or not item['question_id']):
            problems.append(where + ' a control answer names its question')
        if item['person'] is not None and not (isinstance(item['person'], str) and item['person'].strip()):
            problems.append(where + ' an author is a host-authenticated name or absent')
        if problem := speaker_problem(adapter, item['speaker']):
            problems.append(where + ' ' + problem)
    return problems
