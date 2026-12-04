"""Weighing slips, shared zero-correction batches and uncertainty-aware gates.

A weighing slip names a batch, the net reading of every weighed vehicle and
the integer zero-correction candidates still possible for that batch.  The
actual net mass is ``reading + correction``; one correction is shared by the
whole batch while different batches are independent.  Stop-stable automatic
grade evidence filters the candidate corrections through the machine's
original minimum-sufficiency grade rule, and the narrowing applies to every
vehicle of the batch.

The gate never guesses a favourable weight: an auto-only machine issues only
when all remaining candidates map to one explicitly qualified grade.  A
machine whose configuration explicitly allows manual grade assignment may
instead run a grade that covers every remaining possible mass; that choice
changes the run/cycle grade only and is never treated as a weight reading.
"""
from . import machine, pallet, routing
from .store import Refusal, require


def _int(value):
    return type(value) is int and not isinstance(value, bool)


def register_slip(ctx, batch, items, corrections, source=None):
    require(isinstance(batch, str) and batch.strip(), 'INVALID_BATCH')
    require(isinstance(items, list) and bool(items), 'INVALID_WEIGHING')
    require(isinstance(corrections, list) and bool(corrections)
            and all(_int(c) for c in corrections), 'INVALID_CORRECTION')
    norm_corrections = sorted(set(corrections))
    readings = {}
    for item in items:
        require(isinstance(item, dict), 'INVALID_WEIGHING')
        vid, reading = item.get('vehicle'), item.get('reading')
        require(isinstance(vid, str) and vid.strip() and _int(reading) and reading > 0,
                'INVALID_WEIGHING')
        require(vid not in readings, 'INVALID_WEIGHING')
        require('vehicle:' + vid in ctx.items, 'VEHICLE_NOT_FOUND', vid)
        readings[vid] = reading
    for name, other in ctx.group('batch').items():
        clash = sorted(set(readings) & set(other.get('readings', {})))
        require(not clash, 'BATCH_VEHICLE_CONFLICT', {'vehicle': clash, 'batch': name})
    require('batch:' + batch not in ctx.items, 'BATCH_EXISTS', batch)
    return ctx.create('batch:' + batch, name=batch, corrections=norm_corrections,
                      readings=readings, source=source or '合成过磅单', observations=[])


def load_model(ctx, board):
    """Possible combined (board self mass + vehicle net) masses for a board."""
    b = ctx.get('pallet:' + board)
    board_mass = b['size'][3]
    vid = b.get('vehicle')
    if not vid:
        return {'board': board, 'vehicle': None, 'batch': None, 'fixed': True,
                'combined': [board_mass], 'net': [0], 'reading': None, 'corrections': []}
    car = ctx.get('vehicle:' + vid)
    batch_name, batch = None, None
    for name, entity in ctx.group('batch').items():
        if vid in entity.get('readings', {}):
            batch_name, batch = name, entity
            break
    registered_combined = pallet.combined(b, car)[3]
    if batch is None:
        return {'board': board, 'vehicle': vid, 'batch': None, 'fixed': True,
                'combined': [registered_combined], 'net': [car['size'][3]],
                'reading': None, 'corrections': []}
    reading = batch['readings'][vid]
    return {'board': board, 'vehicle': vid, 'batch': batch_name, 'fixed': False,
            'combined': sorted({board_mass + reading + c for c in batch['corrections']}),
            'net': sorted({reading + c for c in batch['corrections']}),
            'reading': reading, 'corrections': list(batch['corrections'])}


def limit_problems(ctx, step, model):
    """Every remaining possible mass must pass board capacity, edge and node."""
    b = ctx.get('pallet:' + step['board'])
    problems = []
    capacity_mass = b['capacity'][3]
    for net in model['net']:
        if net > capacity_mass:
            problems.append({'reason': 'PALLET_CAPACITY', 'resource': 'pallet:' + step['board'],
                              'limit': capacity_mass, 'mass': net})
    edge_limit = step['limit']
    node_limit = step['destination_limit']
    for mass in model['combined']:
        if mass > edge_limit[3]:
            problems.append({'reason': 'EDGE_LIMIT', 'resource': 'edge:' + step['id'],
                             'limit': edge_limit[3], 'mass': mass})
        if mass > node_limit[3]:
            problems.append({'reason': 'NODE_LIMIT', 'resource': 'node:' + step['dst'],
                             'limit': node_limit[3], 'mass': mass})
    return problems


def gate(ctx, step, plan_id=None, segment=None):
    """Projection of the grade/weight gate for one planned segment (no mutation)."""
    m = ctx.get('machine:' + step['machine'])
    model = load_model(ctx, step['board'])
    enabled = bool(m.get('weighing'))
    manual_allowed = bool(m.get('manual_grade'))
    info = {'segment': segment, 'plan': plan_id, 'board': step['board'],
            'vehicle': step.get('vehicle'), 'machine': step['machine'],
            'direction': step['direction'], 'src': step['src'], 'dst': step['dst'],
            'batch': model['batch'], 'fixed': model['fixed'],
            'candidates': model['combined'], 'net_candidates': model['net'],
            'weighing_enabled': enabled, 'manual_allowed': manual_allowed,
            'problems': limit_problems(ctx, step, model)}
    if not enabled or model['fixed'] or model['batch'] is None:
        grade = machine.classify(ctx, step)
        info.update(state='fixed', resolved_grade=grade, default_grade=grade,
                    auto_grades=[grade], uncertain=False, covering_grade=grade,
                    needed_observation=None)
    else:
        auto_grades = sorted({machine.grade_for_mass(m, mass, True) for mass in model['combined']})
        cover = machine.grade_for_mass(m, max(model['combined']), True)
        info['auto_grades'] = auto_grades
        info['covering_grade'] = cover
        if len(auto_grades) == 1:
            grade = auto_grades[0]
            info.update(state='resolved', resolved_grade=grade, default_grade=grade,
                        uncertain=False, needed_observation=None)
        elif manual_allowed:
            info.update(state='uncertain', resolved_grade=None, uncertain=True,
                        default_grade=cover)
            info['needed_observation'] = None
        else:
            info.update(state='uncertain', resolved_grade=None, uncertain=True,
                        default_grade=None)
            info['needed_observation'] = _needed(ctx, step, model, plan_id, segment, auto_grades)
    default_grade = info.get('default_grade')
    if default_grade is not None:
        info['qualification'] = machine.qualify_status(
            ctx, step['machine'], step['direction'], default_grade)
    else:
        info['qualification'] = {'qualified': False, 'reason': 'GRADE_UNCERTAIN'}
    info['issuable'] = (default_grade is not None and not info['problems']
                        and info['qualification'].get('qualified', False))
    if info['state'] == 'fixed':
        info['decision'] = {'default': 'registered-rule',
                             'can_issue_now': info['issuable'], 'default_grade': default_grade,
                             'note': '无待核过磅单或机构未启用判档受理，按登记重量的原最小够用规则选档'}
    elif info['state'] == 'resolved':
        info['decision'] = {'default': 'evidence-resolved',
                            'can_issue_now': info['issuable'], 'default_grade': default_grade,
                            'note': '剩余修正量对应的最小够用档唯一'}
    elif manual_allowed:
        info['decision'] = {
            'default': 'cover-all-candidates', 'can_issue_now': info['issuable'],
            'default_grade': default_grade,
            'note': '自动判档尚不能确定唯一档位；默认发令选用承受全部剩余可能重量的最小带载档，'
                    '该选择只决定实际运行与计次档位，不收敛批次修正量',
            'alternatives': [
                {'path': 'wait-stop-evidence',
                 'observation': 'pallet grade-evidence',
                 'then_issue_grade': machine.grade_for_mass(m, min(model['combined']), True),
                 'note': '先登记停稳自动判档观察；观察与某修正量相容后批次收敛，再按唯一档发令'},
                {'path': 'explicit-manual-grade', 'issue_field': 'grade',
                 'grade': cover, 'note': '值班员也可在 issue 数据中显式指定覆盖全部可能重量的档位'}]}
    else:
        info['decision'] = {'default': 'await-evidence', 'can_issue_now': False,
                            'needed_observation': info['needed_observation'],
                            'note': '机构只支持自动判档且当前证据不能确定档位，须等待本次待发段的停稳判档证据'}
    return info


def _needed(ctx, step, model, plan_id, segment, auto_grades):
    m = ctx.get('machine:' + step['machine'])
    return {'command': 'pallet grade-evidence',
            'fields': {'machine': step['machine'], 'board': step['board'],
                       'batch': model['batch'], 'plan': plan_id, 'segment': segment,
                       'direction': step['direction'],
                       'generation': machine.generations(ctx, step['machine'])['generation'],
                       'components': machine.generations(ctx, step['machine'])['components']},
            'possible_grades': auto_grades,
            'candidates': model['combined'],
            'description': '登记该板停稳时在本机按原最小够用规则落入的带载档；观察须核对车板绑定、'
                          '过磅批次、机构代次和本次待发段'}


def resolve_issue(ctx, step, plan_id, segment, explicit_grade=None):
    """Authoritative issue-time grade decision. Raises Refusal on any blocker."""
    info = gate(ctx, step, plan_id, segment)
    if info['problems']:
        first = info['problems'][0]
        raise Refusal(first['reason'], info['problems'])
    m = ctx.get('machine:' + step['machine'])
    if explicit_grade is not None:
        require(isinstance(explicit_grade, str) and explicit_grade.strip(), 'INVALID_GRADE')
        require(m.get('manual_grade') is True, 'MANUAL_GRADE_DISABLED', step['machine'])
        grade_spec = next((g for g in m['grades'] if g['id'] == explicit_grade), None)
        require(grade_spec is not None and grade_spec['loaded'] is True, 'INVALID_GRADE',
                explicit_grade)
        top = max(info['candidates'])
        require(top <= grade_spec['max_mass'], 'GRADE_NOT_COVERING',
                {'grade': explicit_grade, 'grade_max_mass': grade_spec['max_mass'],
                 'required_mass': top, 'candidates': info['candidates']})
        return explicit_grade, {'grade_source': 'manual', 'gate': info}
    if not info['weighing_enabled'] or info['fixed']:
        return machine.classify(ctx, step), {'grade_source': 'registered', 'gate': info}
    if info['state'] == 'resolved':
        return info['resolved_grade'], {'grade_source': 'auto', 'gate': info}
    if m.get('manual_grade'):
        return info['covering_grade'], {'grade_source': 'covering', 'gate': info}
    raise Refusal('GRADE_UNCERTAIN', {
        'plan': plan_id, 'segment': segment, 'board': step['board'],
        'vehicle': step.get('vehicle'), 'machine': step['machine'],
        'direction': step['direction'], 'batch': info['batch'],
        'candidates': info['candidates'], 'auto_grades': info['auto_grades'],
        'covering_grade': info['covering_grade'], 'manual_allowed': False,
        'needed': info['needed_observation']})


def register_evidence(ctx, observation, machine_name, board, batch_name, plan_id, segment,
                      direction, grade, generation, components, source, revision=None):
    require(isinstance(observation, str) and observation.strip(), 'INVALID_EVIDENCE')
    require(isinstance(source, str) and source.strip(), 'INVALID_EVIDENCE')
    require(isinstance(grade, str) and grade.strip(), 'INVALID_GRADE')
    require(_int(segment), 'INVALID_SEGMENT')
    m = ctx.get('machine:' + machine_name)
    require(m.get('weighing') is True, 'WEIGHING_DISABLED', machine_name)
    require(machine.generations(ctx, machine_name)
            == {'generation': generation, 'components': components}, 'STALE_GENERATION')
    b = ctx.get('pallet:' + board)
    require(bool(b.get('vehicle')), 'EVIDENCE_BINDING',
            {'issue': 'board-without-vehicle', 'board': board})
    batch = ctx.get('batch:' + batch_name)
    require(b['vehicle'] in batch.get('readings', {}), 'EVIDENCE_BINDING',
            {'issue': 'batch-vehicle-mismatch', 'board': board, 'vehicle': b['vehicle'],
             'batch': batch_name})
    p = ctx.get('plan:' + plan_id)
    require(p['status'] == 'ready' and not p['active'], 'EVIDENCE_BINDING',
            {'issue': 'plan-not-pending', 'plan': plan_id, 'status': p['status'],
             'active': p.get('active')})
    if revision is not None:
        require(_int(revision) and revision == p['revision'], 'STALE_VERSION', 'plan:' + plan_id)
    require(segment == p['cursor'] + 1 and 1 <= segment <= len(p['steps']), 'EVIDENCE_BINDING',
            {'issue': 'segment-not-pending', 'segment': segment, 'cursor': p['cursor']})
    s = p['steps'][p['cursor']]
    require((s['board'], s['machine'], s['direction']) == (board, machine_name, direction),
            'EVIDENCE_BINDING',
            {'expected': {'board': s['board'], 'machine': s['machine'], 'direction': s['direction']},
             'got': {'board': board, 'machine': machine_name, 'direction': direction}})
    from . import dispatch
    require(routing.resources(s) <= dispatch.owned(ctx, plan_id), 'COMMITMENT_LOST', plan_id)
    require(b['position'] == s['src'] and not b.get('unknown'), 'EVIDENCE_BINDING',
            {'issue': 'board-not-stopped', 'position': b['position'], 'src': s['src']})
    require(m.get('active') is None, 'MACHINE_MOVING', machine_name)
    grade_spec = next((g for g in m['grades'] if g['id'] == grade), None)
    require(grade_spec is not None and grade_spec['loaded'] is True, 'INVALID_GRADE', grade)
    machine.scope(ctx, machine_name, direction, grade)
    reading = batch['readings'][b['vehicle']]
    board_mass = b['size'][3]
    predictions = {}
    survivors = []
    for correction in batch['corrections']:
        mass = board_mass + reading + correction
        predicted = machine.grade_for_mass(m, mass, True)
        predictions[str(correction)] = predicted
        if predicted == grade:
            survivors.append(correction)
    require(bool(survivors), 'EVIDENCE_INCOMPATIBLE',
            {'batch': batch_name, 'observed_grade': grade,
             'candidates': list(batch['corrections']), 'predictions': predictions,
             'surviving_corrections': []})
    key = 'grade-evidence:' + observation
    require(key not in ctx.items, 'EVIDENCE_EXISTS', observation)
    before = list(batch['corrections'])
    record = ctx.create(key, **ctx.evidence(
        machine=machine_name, board=board, batch=batch_name, plan=plan_id, segment=segment,
        direction=direction, grade=grade, source=source, observation=observation,
        corrections_before=before, corrections_after=list(survivors),
        predictions=predictions, generations=machine.generations(ctx, machine_name)))
    ctx.update('batch:' + batch_name, corrections=list(survivors),
               observations=batch.get('observations', []) + [
                   {'observation': observation, 'command': ctx.id, 'grade': grade,
                    'board': board, 'time': ctx.time}])
    return {'observation': observation, 'evidence_key': key, 'batch': batch_name,
            'grade': grade, 'corrections_before': before, 'corrections_after': list(survivors),
            'converged': len(survivors) == 1, 'record': record}
