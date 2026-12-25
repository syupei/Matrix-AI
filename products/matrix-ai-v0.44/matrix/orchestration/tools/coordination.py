#!/usr/bin/env python3
"""Local request ledger. Host tools, not this script, start/wake agents.

Standalone tool requires Python 3.9+; JSON command from --input FILE or stdin. No network calls.
Actor labels and human-message evidence are cooperative assertions, not authentication.
"""
import argparse
from datetime import date
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import time
import uuid


spec = importlib.util.spec_from_file_location('matrix_ledger_guard', Path(__file__).with_name('write_guard.py'))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class CoordinationError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise CoordinationError(message)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def local(root, relative):
    require(isinstance(relative, str) and relative and not Path(relative).is_absolute(), 'use a project-relative path')
    path = (root / relative).resolve()
    require(path == root or root in path.parents, 'path escapes project')
    return path


def leased(request):
    return request.get('lease_active', request['state'] in {'dispatching', 'inflight'})


def same_endpoint(a, b):
    if a is None or b is None:
        return False
    keys = ('kind', 'id') if a.get('kind') == 'thread' else ('kind', 'id', 'session')
    return all(a.get(k) == b.get(k) for k in keys)


def fingerprint(root, relative):
    path = local(root, relative)
    require(path.is_file(), 'missing source file: ' + relative)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fields(value, allowed, name):
    require(isinstance(value, dict), name + ' must be an object')
    extra = sorted(set(value) - set(allowed))
    require(not extra, name + ' has unknown fields: ' + ', '.join(extra))
    return value


def iso_date(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


def binding_allowed(root, skill):
    # Skills sit at <skills dir>/<name>/SKILL.md; a role outside every profession registry is not limited.
    name = Path(skill).parent.name
    for path in sorted(local(root, 'matrix/professions').glob('*/profession.json')):
        registry = json.loads(path.read_text(encoding='utf-8'))
        if name in registry.get('skills', []):
            return bool((registry.get('decisions') or {}).get('binding'))
    return True


def execute(project, command):
    root = Path(project).resolve()
    require(root.is_dir(), 'project does not exist')
    op = command.get('op')
    folder = local(root, 'management/runtime')
    dbpath = local(root, 'management/runtime/coordination.sqlite3')
    if op == 'init':
        guard.ledger_evidence().maintenance(root)
        folder.mkdir(parents=True, exist_ok=True)
    require(dbpath.exists() or op == 'init', 'runtime not initialized')
    store = guard.ledger_store_for(root, 'coordination', path=dbpath, schema='''
      CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS roles (id TEXT PRIMARY KEY, body TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, body TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, request_id TEXT, kind TEXT NOT NULL, body TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS topics (id TEXT PRIMARY KEY, body TEXT NOT NULL);
    ''')
    query = op in ('status', 'topics', 'show', 'packet')
    options = {} if query else dict(existing=op != 'init')
    with store.session(readonly=query, timeout=15, named=True, immediate=not query, **options) as con:

        def event(rid, kind, body):
            con.apply('coordination.add_event', time.time(), rid, kind, encoded(body))

        def role(name):
            row = con.fetch_one('coordination.role', name)
            require(row is not None, 'role not registered: ' + str(name))
            return json.loads(row['body'])

        def all_requests():
            return [json.loads(row['body']) for row in con.fetch_all('coordination.requests')]

        def save(request, kind):
            request['updated_at'] = time.time()
            con.apply('coordination.save_request', request['id'], encoded(request))
            event(request['id'], kind, {'state': request['state'], 'round': request['round'], 'actor': command.get('actor')})
            return request

        def legacy_without_topics():
            return not con.has_table('topics') and guard.legacy_topics(root, con, store.schema)

        def topic_of(tid):
            if query and legacy_without_topics():
                raise CoordinationError('unknown topic')
            row = con.fetch_one('coordination.topic', tid)
            require(row is not None, 'unknown topic')
            return json.loads(row['body'])

        def internal(topic):
            return [p['id'] for p in topic['participants'] if p['tier'] == 'internal']

        def save_topic(topic, kind):
            topic['updated_at'] = time.time()
            con.apply('coordination.save_topic', topic['id'], encoded(topic))
            event(None, 'topic_' + kind, {'topic': topic['id'], 'state': topic['state'], 'round': topic['round'], 'actor': command.get('actor')})
            return topic

        if op == 'init':
            cfg = command['config']
            require(cfg.get('protocol') == 'professional-collaboration/0.1', 'unsupported professional protocol')
            require(isinstance(cfg.get('authorization'), str) and cfg['authorization'].strip(), 'authorization required')
            require(isinstance(cfg.get('frontdoor_id'), str) and cfg['frontdoor_id'].strip(), 'real human-facing task id required (frontdoor_id)')
            require(isinstance(cfg.get('max_rounds', 3), int) and 1 <= cfg.get('max_rounds', 3) <= 10, 'max_rounds must be 1..10')
            require(isinstance(cfg.get('max_attempts', 3), int) and 1 <= cfg.get('max_attempts', 3) <= 10, 'max_attempts must be 1..10')
            old = con.fetch_one('coordination.config')
            if old:
                require(json.loads(old['value']) == cfg, 'configuration already exists; do not overwrite live routes')
            else:
                con.apply('coordination.add_config', 'config', encoded(cfg))
                event(None, 'initialized', cfg)
            con.commit()
            return {'initialized': True, 'config': cfg}

        cfg = json.loads(con.fetch_one('coordination.config')['value'])
        actor = command.get('actor')
        if op == 'status':
            result = {'config': cfg, 'roles': [json.loads(x['body']) for x in con.fetch_all('coordination.roles')], 'requests': all_requests()}
            con.commit()
            return result
        require(actor, 'actor required')
        if op == 'register':
            require(actor == 'coordinator', 'only coordinator registers routes')
            spec = command['role']
            require(spec.get('id') and spec.get('skill'), 'role id and skill required')
            require(local(root, spec['skill']).is_file(), 'role skill missing')
            for prefix in spec.get('write_roots', []):
                require(prefix not in {'', '.', './'}, 'role may not own entire project')
                require(local(root, prefix) != root, 'role may not own entire project')
            endpoint = spec.get('endpoint')
            require(endpoint is None or endpoint.get('kind') in {'subagent', 'thread', 'inline'}, 'invalid endpoint')
            if endpoint is not None:
                require(endpoint.get('id') and endpoint.get('session'), 'actual endpoint id and session required')
            oldrow = con.fetch_one('coordination.role', spec['id'])
            if oldrow:
                oldspec = json.loads(oldrow['body'])
                active = [x for x in all_requests() if (x['target'] == spec['id'] or x['source'] == spec['id']) and leased(x)]
                require(not active or oldspec == spec, 'cannot replace an active role endpoint')
            con.apply('coordination.save_role', spec['id'], encoded(spec))
            event(None, 'role_registered', spec)
            con.commit()
            return spec

        if op == 'request':
            payload = command['request']
            require(actor == payload.get('source'), 'source must equal actor')
            src, target = role(actor), role(payload.get('target'))
            require(actor != target['id'], 'same-role self-call is not a collaboration request')
            require(payload.get('question') and payload.get('expected_output') and payload.get('authorization'), 'question/output/authorization required')
            require(payload.get('sources'), 'provide actual baseline source paths')
            for prefix in payload.get('write_allowed', []):
                p = local(root, prefix)
                require(any(local(root, owned) == p or local(root, owned) in p.parents for owned in target.get('write_roots', [])), 'requested write scope exceeds target ownership')
            rid = payload.get('id') or 'REQ-' + uuid.uuid4().hex[:12]
            previous = con.fetch_one('coordination.request', rid)
            ph = digest(payload)
            if previous:
                result = json.loads(previous['body'])
                require(result['payload_hash'] == ph, 'same request id with different payload')
                con.commit()
                return result
            if payload.get('topic'):
                linked = topic_of(payload['topic'])
                require(linked['state'] == 'open', 'linked topic is not open')
                require(actor in internal(linked), 'requester must be a participant of the linked topic')
            # Detect pending wait cycles across role boundaries, including nested requests.
            open_states = {'ready', 'dispatching', 'inflight', 'needs_human', 'answered'}
            graph = {}
            for old in all_requests():
                if old['state'] in open_states:
                    graph.setdefault(old['source'], set()).add(old['target'])
            todo, seen = [target['id']], set()
            while todo:
                node = todo.pop()
                require(node != actor, 'cyclic wait: answer existing request or let coordinator resolve')
                if node not in seen:
                    seen.add(node)
                    todo.extend(graph.get(node, []))
            sources = {p: fingerprint(root, p) for p in payload['sources']}
            result = save({'id': rid, 'source': actor, 'target': target['id'], 'payload': payload, 'payload_hash': ph,
                           'sources': sources, 'expected_sources': sources, 'state': 'ready', 'round': 1,
                           'attempts': [], 'responses': [], 'human_answers': [], 'created_at': time.time()}, 'request_created')
            con.commit()
            return result

        if op == 'topics':
            # Need-to-know filtering by actor label, not encryption: insiders see everything, others a header.
            requests, result = all_requests(), []
            if legacy_without_topics():
                return {'topics': []}
            for x in con.fetch_all('coordination.topics'):
                topic = json.loads(x['body'])
                c = topic['conclusion'] or {}
                if actor == topic['decider'] or actor in internal(topic):
                    result.append(dict(topic, view='full', requests=[r['id'] for r in requests if r['payload'].get('topic') == topic['id']]))
                    continue
                head = {'id': topic['id'], 'initiator': topic['initiator'], 'item': topic['cause']['item'], 'kind': topic['kind'],
                        'state': topic['state'], 'effect': c.get('effect'), 'plan_impact': c.get('plan_impact'), 'view': 'header'}
                if c and not topic['visibility']['confidential'] and actor in topic['visibility']['affected_owners']:
                    head.update(view='owner', conclusion=c['text'], lands_in=c['lands_in'])
                result.append(head)
            con.commit()
            return {'topics': result}

        if op == 'topic_open':
            spec = fields(command.get('topic'), ('id', 'kind', 'cause', 'purpose', 'participants', 'decider', 'visibility', 'max_rounds', 'deadline'), 'topic')
            require(spec.get('kind') in {'consult', 'handle', 'review', 'discuss', 'notify'}, 'kind must be consult, handle, review, discuss or notify')
            cause = fields(spec.get('cause'), ('item', 'version'), 'cause')
            require(cause.get('item') and cause.get('version') and spec.get('purpose'), 'cause item, version and purpose required')
            people = spec.get('participants')
            require(isinstance(people, list) and all(isinstance(p, dict) and isinstance(p.get('id'), str) and p['id'] and p.get('tier') in {'internal', 'external'}
                                                     for p in people), 'participants are [{id, tier: internal|external}]')
            ids = [p['id'] for p in people]
            require(len(set(ids)) == len(ids), 'duplicate participant')
            require(actor in [p['id'] for p in people if p['tier'] == 'internal'], 'initiator must be an internal participant')
            require(len(ids) > 1, 'a topic needs another participant')
            for p in people:
                if p['tier'] == 'internal':
                    role(p['id'])  # external ids are only recorded; their excerpts travel in task packets
            decider = spec.get('decider')
            if isinstance(decider, str) and decider.startswith('human:'):
                require(decider[6:], 'human decider needs a person id')
            else:
                role(decider)
            vis = fields(spec.get('visibility'), ('affected_owners', 'confidential'), 'visibility')
            owners = vis.get('affected_owners')
            require(isinstance(owners, list) and all(isinstance(o, str) for o in owners) and len(set(owners)) == len(owners)
                    and isinstance(vis.get('confidential'), bool), 'visibility needs distinct affected_owners and confidential true/false')
            for owner in owners:
                role(owner)
            rounds = spec.get('max_rounds', 3)
            require(isinstance(rounds, int) and 1 <= rounds <= 10, 'max_rounds must be 1..10')
            require(spec.get('deadline') is None or iso_date(spec['deadline']), 'deadline must be an ISO date YYYY-MM-DD')
            tid = spec.get('id') or 'TOP-' + uuid.uuid4().hex[:12]
            ph = digest(dict(spec, initiator=actor))
            previous = con.fetch_one('coordination.topic', tid)
            if previous:
                result = json.loads(previous['body'])
                require(result['payload_hash'] == ph, 'same topic id with different content')
                con.commit()
                return result
            result = save_topic(dict(spec, id=tid, initiator=actor, max_rounds=rounds, deadline=spec.get('deadline'), payload_hash=ph, state='open', round=0,
                                     notes=[], escalations=[], conclusion=None, adoptions={}, created_at=time.time()), 'opened')
            con.commit()
            return result

        if op in {'topic_note', 'topic_conclude', 'topic_adopt', 'topic_escalate', 'topic_close'}:
            topic = topic_of(command.get('id'))
            c = topic['conclusion']
            human = str(topic['decider']).startswith('human:')
            decider = topic['initiator'] if human else topic['decider']  # the initiator records a person's decision
            if op == 'topic_note':
                require(actor in internal(topic), 'only internal participants post notes')
                note = fields(command.get('note'), ('id', 'summary', 'references'), 'note')
                nid = note.get('id') or 'NOTE-' + uuid.uuid4().hex[:12]
                nh = digest(dict(note, by=actor))
                old = [n for n in topic['notes'] if n['id'] == nid]
                if old:
                    require(old[0]['hash'] == nh, 'same note id with different content')
                    con.commit()
                    return topic
                require(topic['state'] == 'open', 'notes are only accepted while the topic is open')
                require(not topic['deadline'] or date.today().isoformat() <= topic['deadline'], 'deadline passed; the topic must be concluded or escalated')
                summary, refs = note.get('summary'), note.get('references', [])
                require(isinstance(summary, str) and summary.strip() and len(summary) <= 500, 'note needs a summary of at most 500 characters; keep details in referenced files')
                require(isinstance(refs, list), 'references are [{path, sha256}]')
                pinned = []
                for ref in refs:
                    sha = fingerprint(root, fields(ref, ('path', 'sha256'), 'reference').get('path'))
                    require(ref.get('sha256') in (None, sha), 'reference hash does not match current file: ' + ref['path'])
                    pinned.append({'path': ref['path'], 'sha256': sha})
                # Each initiator note opens the next round; the others reply within it.
                if actor == topic['initiator']:
                    require(topic['round'] < topic['max_rounds'], 'round limit reached; the topic must be concluded or escalated')
                    topic['round'] += 1
                require(topic['round'] > 0, 'the initiator opens the first round')
                topic['notes'].append({'id': nid, 'round': topic['round'], 'by': actor, 'summary': summary, 'references': pinned, 'hash': nh, 'at': time.time()})
                result = save_topic(topic, 'noted')
            elif op == 'topic_conclude':
                require(actor == decider, 'only the decider concludes; the initiator records a human decision')
                record = fields(command.get('conclusion'), ('text', 'effect', 'applies_to', 'lands_in', 'plan_impact', 'promote', 'quote'), 'conclusion')
                ch = digest(record)
                if c:
                    require(c['hash'] == ch, 'topic already concluded; open a new topic to revise it')
                    con.commit()
                    return topic
                require(topic['state'] != 'closed', 'closed topic is immutable')
                require(record.get('text') and record.get('effect') in {'binding', 'advice', 'decision', 'disagreement'},
                        'conclusion needs text and effect binding, advice, decision or disagreement')
                items = record.get('applies_to')
                require(isinstance(items, list) and items and all(isinstance(i, str) and i for i in items), 'applies_to lists the items the conclusion applies to')
                lands = fields(record.get('lands_in'), ('path', 'version'), 'lands_in')
                require(lands.get('version') and local(root, lands.get('path')).is_file(), 'lands_in needs the formal file holding the conclusion and its version')
                require(isinstance(record.get('plan_impact'), bool), 'plan_impact must be true or false')
                promote = record.get('promote')
                require(promote is None or all(fields(promote, ('id', 'text', 'scope'), 'promote').get(k) for k in ('id', 'text', 'scope')), 'promote needs id, text and scope')
                require(not human or record.get('quote'), "a human decision needs the person's quote")
                require(human or record['effect'] != 'binding' or binding_allowed(root, role(actor)['skill']),
                        'profession registry allows no binding conclusions for this role; give advice or escalate')
                topic['conclusion'] = dict(record, by=actor, hash=ch, at=time.time())
                topic['state'] = 'concluded'
                result = save_topic(topic, 'concluded')
            elif op == 'topic_adopt':
                require(actor in topic['visibility']['affected_owners'], 'only affected owners adopt a conclusion')
                require(c and c['effect'] in {'binding', 'advice'}, 'only binding or advice conclusions are adopted')
                record = fields(command.get('adoption'), ('outcome', 'how', 'reason', 'person', 'quote'), 'adoption')
                ah = digest(record)
                if actor in topic['adoptions']:
                    require(topic['adoptions'][actor]['hash'] == ah, 'adoption already recorded for this owner')
                    con.commit()
                    return topic
                require(topic['state'] != 'closed', 'closed topic is immutable')
                outcome = record.get('outcome')
                require(outcome in {'satisfied', 'risk_accepted', 'declined'}, 'outcome must be satisfied, risk_accepted or declined')
                require(outcome != 'satisfied' or record.get('how'), 'satisfied needs a short note of how')
                require(outcome != 'declined' or c['effect'] == 'advice' and record.get('reason'), 'only advice can be declined, with a reason')
                require(outcome != 'risk_accepted' or c['effect'] == 'binding' and record.get('person') and record.get('quote'),
                        'risk acceptance is for binding conclusions and needs the person and their quote')
                topic['adoptions'][actor] = dict(record, hash=ah, at=time.time())
                result = save_topic(topic, 'adopted')
            elif op == 'topic_escalate':
                require(actor in {topic['initiator'], decider}, 'only the initiator or decider escalates')
                record = {'to': command.get('to'), 'summary': command.get('summary')}
                eh = digest(record)
                if any(e['hash'] == eh for e in topic['escalations']):
                    con.commit()
                    return topic
                require(topic['state'] != 'closed', 'closed topic is immutable')
                require(record['to'] in {'owner', 'change', 'human'} and record['summary'], 'escalate to owner, change or human with a summary')
                topic['escalations'].append(dict(record, by=actor, hash=eh, at=time.time()))
                topic['state'] = 'escalated'
                result = save_topic(topic, 'escalated')
            else:
                require(actor == topic['initiator'], 'only the initiator closes a topic')
                if topic['state'] == 'closed':
                    con.commit()
                    return topic
                if topic['state'] != 'escalated':
                    require(c, 'conclude or escalate before closing')
                    waiting = [o for o in topic['visibility']['affected_owners'] if o not in topic['adoptions']]
                    require(c['effect'] not in {'binding', 'advice'} or not waiting, 'waiting for adoption by: ' + ', '.join(waiting))
                topic['state'] = 'closed'
                result = save_topic(topic, 'closed')
            con.commit()
            return result

        row = con.fetch_one('coordination.request', command.get('id'))
        require(row is not None, 'unknown request')
        req = json.loads(row['body'])
        require(actor in {'coordinator', req['source'], req['target']}, 'actor not part of request')

        def check_sources(expected):
            for name, sha in expected.items():
                try:
                    if fingerprint(root, name) != sha:
                        return False
                except CoordinationError:
                    return False
            return True

        def check_token():
            require(req.get('attempt') == command.get('attempt'), 'stale or missing dispatch attempt token')

        if op == 'packet':
            require(actor == 'coordinator' and req['state'] == 'dispatching', 'claim before constructing dispatch packet')
        if op in ('show', 'packet') and req['payload'].get('topic'):
            topic_of(req['payload']['topic'])
        if op == 'show':
            con.commit()
            return req
        if op == 'packet':
            result = {'protocol': cfg['protocol'], 'project_root': '.', 'request': req, 'source_role': role(req['source']), 'target_role': role(req['target']), 'frontdoor_id': cfg['frontdoor_id'],
                      'instruction': 'Read the target role skill and collaboration runtime skill. Process only this request; use respond with this attempt token. Do not ask the human directly. Do not assume business facts or expand authorization.'}
            con.commit()
            return result
        if op == 'claim':
            require(actor == 'coordinator' and req['state'] == 'ready', 'only coordinator can claim a ready request')
            require(req['round'] <= cfg.get('max_rounds', 3), 'round limit reached; summarize remaining decision')
            target_spec = role(req['target'])
            endpoint = target_spec.get('endpoint')
            require(not same_endpoint(endpoint, role(req['source']).get('endpoint')), 'cannot dispatch different roles to the same live endpoint')
            roots = [local(root, p) for p in target_spec.get('write_roots', [])]
            for active in all_requests():
                if not leased(active):
                    continue
                other = role(active['target'])
                overlap = any(a == b or a in b.parents or b in a.parents for a in roots for b in [local(root, p) for p in other.get('write_roots', [])])
                require(active['target'] != req['target'] and not same_endpoint(endpoint, other.get('endpoint')) and not overlap, 'active request holds target, endpoint or overlapping write ownership; confirm worker stopped before release')
            if not check_sources(req['expected_sources']):
                req['state'] = 'stale'
                result = save(req, 'input_changed_before_dispatch')
            else:
                endpoint = role(req['target']).get('endpoint')
                require(endpoint is not None, 'bind a real role endpoint before claim; use on-demand bootstrap handshake')
                require(endpoint['kind'] != 'thread' or endpoint['id'] != cfg['frontdoor_id'], 'cannot send to the current frontdoor task; bind an independent subagent or process inline without self-message')
                require(endpoint['kind'] != 'inline', 'inline roles answer directly; cannot dispatch a self-call')
                req['attempt'] = uuid.uuid4().hex
                req['state'] = 'dispatching'
                req['lease_active'] = True
                req['attempts'].append({'token': req['attempt'], 'round': req['round'], 'endpoint': endpoint, 'at': time.time()})
                result = save(req, 'dispatch_claimed')
        elif op == 'receipt':
            require(actor == 'coordinator', 'only coordinator records delivery')
            check_token()
            require(command.get('evidence'), 'actual host tool result reference required')
            outcome = command.get('outcome')
            require(outcome in {'sent', 'uncertain', 'not_sent'}, 'invalid outcome')
            if req['state'] in {'answered', 'needs_human', 'closed'}:
                event(req['id'], 'late_delivery_receipt', {'outcome': outcome, 'evidence': command['evidence']})
                result = req
            else:
                require(req['state'] in {'dispatching', 'inflight'}, 'request no longer dispatchable')
                require(not (req['state'] == 'inflight' and outcome != 'sent'), 'cannot retract confirmed delivery')
                req['delivery'] = {'outcome': outcome, 'evidence': command['evidence']}
                req['lease_active'] = outcome != 'not_sent'
                req['state'] = {'sent': 'inflight', 'uncertain': 'dispatching', 'not_sent': 'failed'}[outcome]
                result = save(req, 'delivery_' + outcome)
        elif op == 'retry':
            require(actor == 'coordinator' and req['state'] == 'failed', 'only a confirmed not-sent failure can retry automatically')
            require(req.get('delivery', {}).get('outcome') == 'not_sent', 'responded/unavailable requests require new evidence, not transport retry')
            require(sum(a['round'] == req['round'] for a in req['attempts']) < cfg.get('max_attempts', 3), 'delivery retry limit reached')
            req['state'] = 'ready'
            result = save(req, 'retry_prepared')
        elif op == 'respond':
            require(actor == req['target'], 'only target role responds')
            check_token()
            answer = command['response']
            ah = digest(answer)
            old = [x for x in req['responses'] if x['attempt'] == req['attempt']]
            if old:
                require(old[-1]['hash'] == ah, 'conflicting duplicate response')
                con.commit()
                return req
            require(req['state'] in {'dispatching', 'inflight'}, 'request cancelled, stale or not running')
            require(answer.get('kind') in {'explanation', 'decision', 'needs_human', 'unavailable'}, 'invalid response kind; proposals needing approval use needs_human')
            require(answer.get('summary') and answer.get('evidence'), 'response must include conclusion and evidence/limits')
            expected = dict(req['expected_sources'])
            owned = role(actor).get('write_roots', [])
            for path, after_sha in answer.get('updated_sources', {}).items():
                require(path in expected, 'updated source must be part of request baseline')
                p = local(root, path)
                require(any(local(root, prefix) == p or local(root, prefix) in p.parents for prefix in owned), 'target cannot claim edits to another role source')
                require(any(local(root, prefix) == p or local(root, prefix) in p.parents for prefix in req['payload'].get('write_allowed', [])), 'source change outside this request write scope')
                require(answer.get('change_authorization'), 'upstream source change requires authority reference')
                require(fingerprint(root, path) == after_sha, 'declared updated hash does not match source')
                expected[path] = after_sha
            record = {'attempt': req['attempt'], 'round': req['round'], 'hash': ah, 'answer': answer, 'at': time.time()}
            req['responses'].append(record)
            req['lease_active'] = False
            req['expected_sources'] = expected
            if not check_sources(expected):
                req['state'] = 'stale'
            elif answer['kind'] == 'needs_human':
                question = answer.get('question', {})
                require(question.get('prompt') and question.get('why') and question.get('scope'), 'human question needs prompt, why and scope')
                req['question'] = question
                req['question_hash'] = digest({'request': req['id'], 'round': req['round'], 'question': question, 'sources': expected})
                req.pop('presented', None)
                req['state'] = 'needs_human'
            elif answer['kind'] == 'unavailable':
                req['state'] = 'failed'
                req['delivery'] = {'outcome': 'responded_unavailable'}
            else:
                if answer['kind'] == 'decision':
                    require(answer.get('decision_authorization'), 'professional decision needs existing delegated authority')
                req['state'] = 'answered'
            result = save(req, 'response_recorded')
        elif op == 'presented':
            require(actor == 'coordinator' and req['state'] == 'needs_human', 'only frontdoor presents human questions')
            require(command.get('question_hash') == req['question_hash'], 'question changed')
            require(command.get('evidence'), 'actual conversation display evidence required')
            if req.get('presented'):
                con.commit()
                return req
            req['presented'] = {'hash': req['question_hash'], 'evidence': command['evidence'], 'at': time.time()}
            result = save(req, 'human_question_presented')
        elif op == 'human_answer':
            require(actor == 'coordinator' and req['state'] == 'needs_human', 'only coordinator records a real human response')
            require(req.get('presented') and command.get('question_hash') == req['question_hash'], 'must answer the actually presented question revision')
            ev = command.get('evidence', {})
            require(ev.get('kind') == 'user_message' and ev.get('frontdoor_id') == cfg['frontdoor_id'] and ev.get('quote'), 'real frontdoor user-message evidence required; no timeout/default/agent consent')
            require(command.get('answer'), 'human answer missing')
            if not check_sources(req['expected_sources']):
                req['state'] = 'stale'
                result = save(req, 'input_changed_before_human_answer')
            else:
                req['human_answers'].append({'question_hash': req['question_hash'], 'question': req['question'], 'answer': command['answer'], 'evidence': ev})
                req['round'] += 1
                req['state'] = 'ready' if req['round'] <= cfg.get('max_rounds', 3) else 'failed'
                result = save(req, 'human_answer_recorded_for_owner')
        elif op == 'accept':
            require(actor == req['source'] and req['state'] == 'answered', 'only requesting role accepts an answered request')
            require(command.get('result'), 'record actual adoption/result before closing')
            if check_sources(req['expected_sources']):
                req['state'] = 'closed'
                req['adoption'] = command['result']
            else:
                req['state'] = 'stale'
            result = save(req, 'request_processed')
        elif op == 'settle_cancel':
            require(actor == 'coordinator' and req['state'] == 'cancelled', 'only coordinator settles a cancelled worker')
            check_token()
            require(command.get('evidence') and command.get('outcome') in {'stopped', 'completed', 'not_sent'}, 'actual host stop/completion/non-delivery proof required')
            require(not (req.get('delivery', {}).get('outcome') == 'sent' and command['outcome'] == 'not_sent'), 'cannot retract confirmed delivery; obtain stop/completion evidence')
            req['lease_active'] = False
            req['stop_receipt'] = {'outcome': command['outcome'], 'evidence': command['evidence']}
            result = save(req, 'cancelled_worker_settled')
        elif op == 'cancel':
            require(actor in {'coordinator', req['source']}, 'target cannot cancel requester work')
            require(req['state'] != 'closed', 'closed request is immutable; create a new revision')
            require(command.get('reason'), 'cancel reason required')
            req['lease_active'] = leased(req)
            req['state'] = 'cancelled'
            req['cancel_reason'] = command['reason']
            result = save(req, 'cancelled')
        else:
            raise CoordinationError('unknown operation: ' + str(op))
        con.commit()
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--input', help='JSON command file; otherwise read stdin')
    args = parser.parse_args()
    try:
        command = json.loads(Path(args.input).read_text() if args.input else sys.stdin.read())
        print(json.dumps(execute(args.project, command), ensure_ascii=False, indent=2))
    except (CoordinationError, KeyError, ValueError, OSError, guard.load_store().LedgerError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        sys.exit(1)


if __name__ == '__main__':
    main()
