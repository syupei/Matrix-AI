"""Seal a legacy product display and register only the reviewed scopes it covers."""
import argparse
import importlib.util
import json
import re
from pathlib import Path


def sibling(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ev = sibling('review_evidence')
origin = sibling('handover_origin')
FIELDS = ('goal', 'object', 'behavior', 'experience', 'acceptance')
PAGE = 'matrix-resume-page/1'
BASELINE = 'matrix-resume-baseline/1'
require = ev.require


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def prior_problem(root, record, row):
    prior = row.get('prior')
    if not isinstance(prior, dict) or not all(nonempty(prior.get(k)) for k in
            ('path', 'sha256', 'person', 'date', 'quote', 'subject', 'scope', 'version')):
        return '缺确认依据'
    try:
        original = ev.verify_ref(root, prior)
        artifact = ev.verify_ref(root, row)
        origin.check(root, [prior['path']])
        require(original != artifact and prior['sha256'] != row['sha256'], '原件与成果相同')
        text = original.read_text()
        version = prior['version']
        # Reject longer release numbers, including dotted versions, but allow filename extensions.
        token = re.compile(r'(?<![A-Za-z0-9])(?<![0-9]\.)' + re.escape(version) + r'(?![A-Za-z0-9]|\.[0-9]|[-+][A-Za-z0-9])')
        require(all(prior[k] in text for k in ('quote', 'subject', 'scope')) and token.search(text),
                '原件缺原话或所指')
        require(version == row['sha256'] or token.search(artifact.name) or token.search(artifact.read_text()),
                '成果版本不符')
        for name in origin.snapshot(root):
            require(prior['quote'].encode() not in ev.file(root, name).read_bytes(), '原话出现在外部材料')
    except (ValueError, OSError) as error:
        return str(error)
    return ''


def checked_context(root, reference, kind):
    ctx = verified_context(root, reference, kind)
    ev.use_bundle(root, reference, 'intake')
    return ctx


def verified_context(root, reference, kind):
    ev.registered_project_ref(root, reference, 'bundle')
    _, manifest = ev.verify_bundle(root, reference)
    ctx = manifest['context']
    require(ctx.get('format') == kind and ctx.get('project_id') == ev.project_identity(root)['project_id'],
            '本项目已封存的登记引用必需')
    return ctx


def seal_page(root, records, page):
    scopes, refs, lines = {}, {}, ['# 旧成果沿用确认']
    person = None
    for name in records:
        record_ref = ev.ref(root, name)
        record = json.loads(ev.verify_ref(root, record_ref).read_text())
        scope = record['scope']
        require(nonempty(scope) and scope not in scopes and nonempty(record['person']), '范围或决定人有误')
        require(person is None or person == record['person'], '每页只给一位决定人')
        person = record['person']
        require(set(record['items']) == set(FIELDS), '五项必须列全')
        entries, artifacts, sources = {}, {}, {name: record_ref}
        lines.extend(['', '## ' + scope, '决定人：' + person])
        for key in FIELDS:
            row = record['items'][key]
            require(isinstance(row, dict), '逐项状态必需')
            state = row['state']
            require(state in ('confirmed', 'not_needed', 'missing', 'conflict'), '未知登记状态')
            detail = dict(row)
            if state in ('confirmed', 'not_needed'):
                if state == 'not_needed' and not nonempty(row.get('anchor')):
                    state = 'missing'
                else:
                    artifact = ev.verify_ref(root, row)
                    origin.check(root, [row['path']])
                    require(nonempty(row.get('anchor')) and row['anchor'] in artifact.read_text(), '成果原句不符')
                    reference = ev.ref(root, row['path'])
                    sources[row['path']] = artifacts[row['path']] = reference
                    if state == 'confirmed':
                        problem = prior_problem(root, record, row)
                        if problem:
                            state = 'missing'
                            detail['reason'] = problem
                        else:
                            prior = row['prior']
                            sources[prior['path']] = ev.ref(root, prior['path'])
            detail['state'] = state
            entries[key] = detail
            lines.append(key + '：' + json.dumps(detail, ensure_ascii=False, sort_keys=True))
        refs.update(sources)
        scopes[scope] = dict(record=record_ref, items=entries, artifacts=list(artifacts.values()),
                             sources=list(sources.values()))
    require(scopes and page not in refs, '需要登记记录与独立展示页')
    lines.append('\n请用“沿用 范围名”列明同意的范围，多个用顿号分开。单对话请同时说明由本对话、指定专家还是人工待办核对。')
    display = ev.publish_immutable(root, page, '\n'.join(lines) + '\n')
    return ev.seal_bundle(root, [display, *refs.values()], dict(format=PAGE, scope=list(scopes),
                          person=person, display=display, records=scopes, artifacts=list(refs.values())), follow_refs=False)


def reviewed(root, record, review):
    if not isinstance(review, dict) or review.get('outcome') != 'pass':
        return None
    if not all(nonempty(review.get(k)) for k in ('reviewer', 'conclusion')) or set(review.get('items', {})) != set(FIELDS):
        return None
    try:
        for ref in record['sources']:
            ev.verify_ref(root, ref)
    except (ValueError, OSError):
        return None
    passed, states = {}, []
    for key, row in record['items'].items():
        verdict = review['items'][key]
        if not isinstance(verdict, dict) or not nonempty(verdict.get('basis')):
            return None
        result = verdict.get('outcome')
        if result not in ('missing', 'conflict', 'confirmed', 'not_needed'):
            return None
        if 'conflict' in (result, row['state']):
            return None
        if result != row['state'] or result == 'confirmed' and prior_problem(root, record, row):
            result = 'missing'
        if result in ('confirmed', 'not_needed'):
            passed[row['path']] = row['sha256']
        states.append(result)
    if 'confirmed' in states:
        return dict(record=record['record'], artifacts=passed, complete='missing' not in states)


def reply_scopes(quote, displayed):
    """Read explicit scope names from whole decision clauses, never from a mention."""
    approved, excluded = set(), set()
    for clause in re.split(r'[。！!；;，,\n]+', quote.strip()):
        clause = clause.strip()
        if not clause or re.fullmatch(r'(?:由)?(?:本对话|指定专家|人工待办)(?:负责)?核(?:对)?', clause):
            continue
        decision = re.fullmatch(r'(不沿用|暂不沿用|只沿用|仅沿用|同意沿用|沿用)[:：]?\s*(.+)', clause)
        require(decision, '请从真实答复核对明确沿用的范围')
        names = decision[2].strip()
        selected = [name.strip() for name in names.split('、')]
        require(all(name in displayed for name in selected), '答复未明确指向展示范围')
        (excluded if '不' in decision[1] else approved).update(selected)
    return approved - excluded, excluded


def verify_reply(root, receipt, page, db):
    binding = verified_context(root, receipt, 'matrix-review-binding/1')
    ev.check_review_binding(binding, scope=page['scope'], person=page['person'])
    ev.verify_response_registration(root, binding)
    response = binding['response']
    require(Path(response['path']).parts[0] != 'external' and response['sha256'] not in origin.snapshot(root).values(),
            '外部材料不能作为沿用答复')
    require(binding.get('purpose') == 'resume' and binding['display'] == page['display']
            and binding['artifacts'] == page['artifacts'], '答复与原展示不符')
    if ev._ledger_store().open_store(Path(root), 'tasks').present():
        ev.verify_human_receipt(root, receipt, authority_db=db, resume=True)
    return binding


def registrations(root):
    chain = ev.project_chain(root)
    order = {row['ref']['sha256']: row['seq'] for row in chain if row['kind'] == 'bundle'}
    baselines = []
    latest = {}
    for row in chain:
        if row['kind'] == 'bundle':
            context = json.loads(ev.verify_ref(root, row['ref']).read_text())['context']
            if context.get('format') == BASELINE:
                decision = order[context['page']['sha256']], order[context['receipt']['sha256']]
                valid = {}
                decisions = dict.fromkeys(context.get('withdrawn', []))
                decisions.update(context['coverage'])
                for scope, coverage in decisions.items():
                    previous = latest.get(scope, (0, 0))
                    if decision[0] >= previous[0] and decision[1] >= previous[1]:
                        valid[scope] = coverage
                        latest[scope] = decision
                baselines.append((row['ref'], valid))
    return order, latest, baselines


def register(root, request, *, receipt=None, db=None, authorized_scopes=None, admissions=None):
    with ev.project_lock(root):
        page = checked_context(root, request['page'], PAGE)
        approved = request['approved']
        require(isinstance(approved, list) and approved and len(set(approved)) == len(approved)
                and set(approved) <= set(page['scope']) and request['person'] == page['person'], '同意范围或决定人有误')
        reviews = request['reviews']
        require(isinstance(reviews, dict) and set(approved) <= set(reviews), '缺少产品审阅记录')
        team = ev._ledger_store().open_store(Path(root), 'tasks').present()
        coverage = {}
        for scope in approved:
            result = reviewed(root, page['records'][scope], reviews[scope])
            if result and (team or type(reviews[scope].get('same_instance')) is bool):
                coverage[scope] = result
        require(coverage, '没有仍有效且核过的范围')
        order, latest, _ = registrations(root)
        page_order = order[request['page']['sha256']]
        coverage = {scope: result for scope, result in coverage.items()
                    if page_order >= latest.get(scope, (0, 0))[0]}
        require(coverage, '旧页或旧答复不能取代后来的决定')
        if receipt is None:
            require(not team, '团队登记须用该页实际答复')
            name = request['response']
            rid = request.get('response_id')
            quote = ev.response_message(root, name, rid)
            if rid is not None:
                message = ev.response_row(ev.file(root, name).read_text(encoding='utf-8'), rid)
                require('person' not in message or message['person'] == page['person'],
                        '实际答复人与页上决定人不符')
            origin.check(root, [name])
            require(set(approved) <= reply_scopes(quote, page['scope'])[0], '登记范围超出实际答复')
            response = dict(ev.ref(root, name), response_id=rid, message_sha256=ev.digest(quote))
            binding = dict(format='matrix-review-binding/1', purpose='resume',
                request_id=request['page']['sha256'], scope=page['scope'], display=page['display'],
                response=response, person=page['person'], quote=quote, outcome='approved', artifacts=page['artifacts'])
            ev.use_answer(root, binding, purposes=('intake',))
            receipt = ev.review_receipt(root, binding)
        binding = verify_reply(root, receipt, page, db)
        ev.use_answer(root, binding, receipt, db=db, purposes=('intake',))
        agreed, withdrawn = reply_scopes(binding['quote'], page['scope'])
        require(set(approved) <= agreed, '登记范围超出实际答复')
        if team:
            withdrawn.intersection_update(authorized_scopes or ())
        # A receipt registered by this call comes after every entry in order.
        reply_order = order.get(receipt['sha256'], float('inf'))
        coverage = {scope: result for scope, result in coverage.items()
                    if reply_order >= latest.get(scope, (0, 0))[1]}
        require(coverage, '旧页或旧答复不能取代后来的决定')
        withdrawn = sorted(scope for scope in withdrawn if page_order >= latest.get(scope, (0, 0))[0]
                           and reply_order >= latest.get(scope, (0, 0))[1])
        return ev.seal_bundle(root, [request['page'], receipt], dict(format=BASELINE, page=request['page'],
            receipt=receipt, scope=list(coverage), approved=approved, withdrawn=withdrawn, reviews=reviews, coverage=coverage,
            admissions={key: admissions[key] for key in coverage} if team else {}), follow_refs=False)


def team_coverage(root, db, coverage, reviews, attention, bindings, *, adopt=True):
    with ev.authority_session(root, db) as connection:
        records = [json.loads(raw) for raw, in connection.fetch_all('tasks.input_admissions')]
    latest = {r.get('source_id', r['path']): r for r in sorted(records, key=lambda r: r['sequence'])}
    result = {}
    for scope, item in coverage.items():
        selected = []
        admitted = {}
        for r in records:
            review = r.get('review') or {}
            if (r.get('resume') and r['source'] == 'legacy'
                    and r['profession'] == 'product' and r.get('master')
                    and review.get('outcome') == 'approved' and review.get('resume_attention') == attention
                    and review.get('resume_reviews', {}).get(scope) == reviews[scope]):
                admitted.setdefault(r['path'], []).append(r)
        for path, sha in item['artifacts'].items():
            candidates = [r for r in admitted.get(path, []) if r['sha256'] == sha]
            if bindings is not None:
                bound_id = bindings.get(scope, {}).get(path)
                candidates = [r for r in candidates if r['id'] == bound_id]
            # Older seals lack IDs. An ambiguous history cannot establish which input was reviewed.
            if len(candidates) != 1:
                break
            r = candidates[0]
            selected.append(r)
            if r['state'] != 'admitted' or latest[r.get('source_id', path)]['id'] != r['id']:
                break
        else:
            if adopt:
                for record in selected:
                    ev.use_record(root, 'input_admission', record['id'], record)
            result[scope] = item
    return result


def source(root, reference, *, db=None):
    return _source(root, reference, db, adopt=True)


def historical_source(root, reference, *, db=None):
    return _source(root, reference, db, adopt=False)


def _source(root, reference, db, *, adopt):
    context = checked_context if adopt else verified_context
    ctx = context(root, reference, BASELINE)
    page = context(root, ctx['page'], PAGE)
    reply = verify_reply(root, ctx['receipt'], page, db)
    agreed, _ = reply_scopes(reply['quote'], page['scope'])
    coverage = {}
    later = False
    replaced = set()
    _, _, history = registrations(root)
    for ref, newer in history:
        if ref == reference:
            later = True
            replaced.update(ctx['coverage'].keys() - newer.keys())
        elif later:
            replaced.update(key for key, value in newer.items()
                            if key in ctx['coverage'] and ctx['coverage'][key] != value)
    for scope, stored in ctx['coverage'].items():
        if scope not in replaced and scope in agreed and scope in ctx['approved'] and reviewed(root, page['records'][scope], ctx['reviews'][scope]) == stored:
            coverage[scope] = stored
    if ev._ledger_store().open_store(Path(root), 'tasks').present():
        coverage = team_coverage(root, db, coverage, ctx['reviews'], reply['request_id'], ctx.get('admissions'), adopt=adopt)
    require(coverage, '登记范围均已变化或被取代')
    if adopt:
        ev.use_answer(root, reply, ctx['receipt'], db=db, purposes=('intake',))
    approved = {p: sha for item in coverage.values() for p, sha in item['artifacts'].items()}
    return dict(role='product', next='resume', scope=list(coverage), coverage=coverage,
                shown=[r['path'] for r in page['artifacts']]), approved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--page')
    mode.add_argument('--register')
    parser.add_argument('records', nargs='*')
    args = parser.parse_args()
    if args.page:
        result = seal_page(args.project, args.records, args.page)
    else:
        result = register(args.project, json.loads(ev.file(args.project, args.register).read_text()))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
