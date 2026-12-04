"""Isolation-zone release rules for handover parallel to empty-load tests.

A local configuration declares the personnel side (zone H), the test activity
zones and undirected connectivity edges between zones. Edges may be severed by
a named isolation gate; edges without a gate are always open. A gate can only
sever a path when it is currently confirmed locked and no running test requires
that gate to be held open.

When no ``config:isolation`` entity exists the legacy flow (all mechanisms
stopped for doors, release and collection) stays in force.
"""
from .store import require

ACTIONS = {'configure-isolation'}

OPEN_POSITION, LOCKED_POSITION = 'open', 'locked'


def configure(ctx, source, personnel, zones, edges, tests):
    require('config:isolation' not in ctx.items, 'INVALID_ISOLATION')
    require(isinstance(source, str) and source.strip(), 'INVALID_ISOLATION')
    require(isinstance(zones, list) and zones and all(isinstance(z, str) and z.strip() for z in zones)
            and len(set(zones)) == len(zones), 'INVALID_ISOLATION')
    require(personnel in zones, 'INVALID_ISOLATION')
    zone_set = set(zones)
    seen_edges, gate_map = set(), {}
    for edge in edges:
        eid = edge.get('id')
        require(isinstance(eid, str) and eid.strip() and eid not in seen_edges
                and edge.get('src') in zone_set and edge.get('dst') in zone_set
                and edge['src'] != edge['dst'], 'INVALID_ISOLATION')
        seen_edges.add(eid)
        gate = edge.get('gate')
        if gate is not None:
            require(isinstance(gate, str) and gate.strip(), 'INVALID_ISOLATION')
            require(gate_map.setdefault(gate, eid) == eid, 'INVALID_ISOLATION')
    require(isinstance(tests, list) and tests, 'INVALID_ISOLATION')
    seen_tests = set()
    for spec in tests:
        tid = spec.get('test')
        require(isinstance(tid, str) and tid.strip() and tid not in seen_tests, 'INVALID_ISOLATION')
        seen_tests.add(tid)
        require(isinstance(spec.get('machine'), str) and spec['machine'].strip()
                and spec.get('zone') in zone_set
                and isinstance(spec.get('direction'), str) and spec['direction'].strip()
                and isinstance(spec.get('grade'), str) and spec['grade'].strip()
                and isinstance(spec.get('hold_open'), list), 'INVALID_ISOLATION')
        for gate in spec['hold_open']:
            require(gate in gate_map, 'INVALID_ISOLATION')
    ctx.create('config:isolation', source=source, personnel=personnel, zones=list(zones),
               edges=edges, tests=tests)
    return {'personnel': personnel, 'zones': list(zones), 'gates': sorted(gate_map),
            'tests': sorted(seen_tests)}


def config(ctx):
    return ctx.items.get('config:isolation')


def gate_edges(cfg):
    """gate -> id of the edge that gate controls."""
    return {e['gate']: e['id'] for e in cfg['edges'] if e.get('gate')}


def gate_posture(ctx, gate):
    entity = ctx.items.get('gate:' + gate)
    return entity['state'] if entity else None


def test_spec(cfg, test):
    return next((s for s in cfg['tests'] if s['test'] == test), None)


def running_tests(ctx):
    return [(k, t) for k, t in ctx.group('test').items() if t['status'] == 'running']


def held_open_gates(ctx, cfg):
    """Gates that running tests require to stay open for their whole run."""
    held = set()
    for name, t in running_tests(ctx):
        spec = test_spec(cfg, name)
        if spec is None:
            continue
        held.update(spec['hold_open'])
    return held


def running_zones(ctx, cfg):
    """Zones of running tests, or None if one of them has no configuration."""
    zones = []
    for name, t in running_tests(ctx):
        spec = test_spec(cfg, name)
        if spec is None:
            return None
        zones.append(spec['zone'])
    return zones


def passable(cfg, ctx, edge, force_open=()):
    """An edge is passable when its gate is open or forced open.

    A confirmed-locked gate severs the edge; a gate that has never been
    confirmed cannot be trusted to isolate, so it fails safe as passable.
    Gates a running test requires held open are passed via ``force_open`` and
    only open the edge for that test's own connectivity check.
    """
    gate = edge.get('gate')
    if gate is None:
        return True
    if gate in force_open:
        return True
    posture = gate_posture(ctx, gate)
    if posture is None:
        return True
    return posture != LOCKED_POSITION


def connected(cfg, ctx, start, targets, force_open=()):
    """True when zone ``start`` can reach any target over passable edges."""
    targets = set(targets)
    if start in targets:
        return True
    seen, queue = {start}, [start]
    while queue:
        zone = queue.pop()
        for edge in cfg['edges']:
            if not passable(cfg, ctx, edge, force_open):
                continue
            neighbor = edge['dst'] if edge['src'] == zone else edge['src'] if edge['dst'] == zone else None
            if neighbor is None or neighbor in seen:
                continue
            if neighbor in targets:
                return True
            seen.add(neighbor)
            queue.append(neighbor)
    return False


def _reaches_personnel(ctx, cfg, zone, force_open):
    return connected(cfg, ctx, cfg['personnel'], [zone], force_open)


def isolation_holds(ctx, cfg, protected=None, trial_holds=()):
    """Personnel side stays disconnected from every running/admitted test zone.

    A running test's own held-open gates are passable for its own zone check,
    but ``trial_holds`` (gates a prospective test wants open) are applied to
    every running test too, so they can never relax another test's isolation.
    Fails when a running test has no configuration.
    """
    trial = set(trial_holds)
    for name, t in running_tests(ctx):
        spec = test_spec(cfg, name)
        if spec is None:
            return False
        force = set(spec['hold_open']) | trial
        if _reaches_personnel(ctx, cfg, spec['zone'], force):
            return False
    # Protected zones (e.g. an admission not yet started) have no held gates of
    # their own; only the prospective trial gates are forced for them.
    for zone in protected or ():
        if _reaches_personnel(ctx, cfg, zone, trial):
            return False
    return True


def _instruction_active(ctx):
    return any(m['active'] and str(m['active']).startswith('instruction:')
               for m in ctx.group('machine').values())


def require_personnel_safe(ctx):
    """Isolation-aware replacement for the all-mechanisms-stopped predicate."""
    cfg = config(ctx)
    if cfg is None:
        from .bay import stopped
        require(stopped(ctx), 'MACHINE_MOVING')
        return None
    # In-flight pallet instructions and fault recovery keep their door veto.
    require(not _instruction_active(ctx), 'MACHINE_MOVING')
    require(isolation_holds(ctx, cfg), 'ISOLATION_LOST')
    return cfg


def current_admission(ctx, session_id):
    s = ctx.items.get('session:' + session_id)
    h = ctx.items.get('bay:H')
    if s is None or h is None:
        return None
    admission = s.get('admission')
    if admission and admission['opening'] == h['opening']:
        return admission
    return None


def build_admission(ctx, session_id, test):
    """Select a configured test as this outer-door opening's admission."""
    cfg = config(ctx)
    require(cfg is not None, 'TEST_NOT_CONFIGURED')
    spec = test_spec(cfg, test)
    require(spec is not None, 'TEST_NOT_CONFIGURED', test)
    machine_entity = ctx.get('machine:' + spec['machine'])
    require(machine_entity['active'] is None, 'MACHINE_MOVING', spec['machine'])
    require('test:' + test not in ctx.items, 'TEST_ALREADY_RUN', test)
    h = ctx.get('bay:H')
    require(running_zones(ctx, cfg) is not None, 'ISOLATION_LOST')
    # The prospective test's hold-open gates apply to every protected zone,
    # including its own; existing running tests keep their own held gates.
    require(isolation_holds(ctx, cfg, protected=[spec['zone']],
                            trial_holds=spec['hold_open']),
            'ISOLATION_LOST', spec['test'])
    return ctx.evidence(test=test, machine=spec['machine'], zone=spec['zone'],
                        hold_open=list(spec['hold_open']), opening=h['opening'])


def _outer_open(ctx):
    h = ctx.items.get('bay:H')
    return h is not None and h['outer'] == 'open'


def _fresh_locked(ctx, gate, opening, evidence_ids):
    entity = ctx.get('gate:' + gate)
    return any(r['evidence'] in evidence_ids and r['opening'] == opening
               and r['version'] == entity['version'] and r['state'] == LOCKED_POSITION
               for r in entity['history'])


def _load_bearing_locked(cfg, ctx, protected_zones, force_open):
    """Locked gates whose forced opening would connect H to a protected zone."""
    controlled = gate_edges(cfg)
    load_bearing = []
    for gate in controlled:
        if gate in force_open or gate_posture(ctx, gate) != LOCKED_POSITION:
            continue
        if any(connected(cfg, ctx, cfg['personnel'], [zone], set(force_open) | {gate})
               for zone in protected_zones):
            load_bearing.append(gate)
    return load_bearing


def _protected_zones(ctx, cfg, session_id):
    """Zones that must stay isolated: running tests plus the admission zone."""
    zones = []
    for name, _ in running_tests(ctx):
        spec = test_spec(cfg, name)
        if spec is not None:
            zones.append(spec['zone'])
    admission = current_admission(ctx, session_id)
    if admission:
        zones.append(admission['zone'])
    return zones


def confirm_gate(ctx, session_id, gate, state, confirm=None):
    """Record an independently confirmed physical gate position.

    While the outer door is open, opening a gate is accepted only when every
    remaining locked gate carrying the isolation is backed by a fresh
    confirmation (current opening and current gate version); otherwise the
    two-gates-open intermediate state would slip through.
    """
    from .bay import active
    cfg = config(ctx)
    require(cfg is not None, 'INVALID_ISOLATION')
    active(ctx, session_id)
    controlled = gate_edges(cfg)
    require(gate in controlled, 'INVALID_ISOLATION', gate)
    require(state in (OPEN_POSITION, LOCKED_POSITION), 'INVALID_ISOLATION')
    h = ctx.get('bay:H')
    # In-flight pallet instructions and fault recovery keep their veto.
    require(not _instruction_active(ctx), 'MACHINE_MOVING')
    key = 'gate:' + gate
    entity = ctx.items.get(key)
    current = entity['state'] if entity else None
    outer_open = _outer_open(ctx)
    if current == state and not (outer_open and state == LOCKED_POSITION):
        require(False, 'GATE_ALREADY_AT_POSITION', gate)
    if state == LOCKED_POSITION and gate in held_open_gates(ctx, cfg):
        require(False, 'GATE_HELD_OPEN', gate)
    require(running_zones(ctx, cfg) is not None, 'ISOLATION_LOST')
    # Forcing this gate open must not let H reach any protected zone. A gate
    # a running test holds open is exempt for that test's own zone, handled by
    # isolation_holds' per-test force sets; here gate movement is judged on the
    # raw posture, so evaluate each running test with its own held gates plus
    # the moved gate, and the admission zone against the moved gate alone.
    if state == OPEN_POSITION:
        require(isolation_holds(ctx, cfg, protected=_protected_zones(ctx, cfg, session_id),
                                trial_holds=[gate]), 'ISOLATION_LOST')
    else:
        require(isolation_holds(ctx, cfg, protected=_protected_zones(ctx, cfg, session_id)),
                'ISOLATION_LOST')
    if outer_open and state == OPEN_POSITION:
        required = _load_bearing_locked(
            cfg, ctx, _protected_zones(ctx, cfg, session_id), {gate})
        require(isinstance(confirm, list) and len(set(confirm)) == len(confirm),
                'GATE_CONFIRMATION_REQUIRED', required)
        for evidence_id in confirm:
            matched_gate = next((g for g in gate_edges(cfg)
                                 if any(r['evidence'] == evidence_id
                                        for r in (ctx.items.get('gate:' + g) or {}).get('history', []))),
                                None)
            require(matched_gate is not None, 'GATE_CONFIRMATION_REQUIRED', evidence_id)
            ge = ctx.get('gate:' + matched_gate)
            record = next(r for r in ge['history'] if r['evidence'] == evidence_id)
            require(record['opening'] == h['opening'] and record['version'] == ge['version']
                    and record['state'] == LOCKED_POSITION, 'STALE_GATE_CONFIRMATION', evidence_id)
        require(all(_fresh_locked(ctx, g, h['opening'], confirm) for g in required),
                'GATE_CONFIRMATION_REQUIRED', required)
    new_version = (entity['version'] if entity else 0) + 1
    record = ctx.evidence(gate=gate, state=state, opening=h['opening'], version=new_version)
    if entity is None:
        ctx.create(key, gate=gate, edge=controlled[gate], state=state,
                   history=[record], confirmed=record)
    else:
        ctx.update(key, state=state, history=entity['history'] + [record], confirmed=record)
    return {'gate': gate, 'state': state, 'opening': h['opening']}


def authorize_test(ctx, machine, test, direction, grade, confirm=None):
    """Isolation gating for machine.start-test."""
    cfg = config(ctx)
    if cfg is None:
        return
    spec = test_spec(cfg, test)
    require(spec is not None, 'TEST_NOT_CONFIGURED', test)
    require((spec['machine'], spec['direction'], spec['grade']) == (machine, direction, grade),
            'TEST_SCOPE_MISMATCH', test)
    h = ctx.items.get('bay:H')
    require(running_zones(ctx, cfg) is not None, 'ISOLATION_LOST')
    admission = current_admission(ctx, h['session']) if h and h.get('session') else None
    if _outer_open(ctx):
        require(admission is not None and admission['test'] == test, 'TEST_NOT_ADMITTED', test)
    # The candidate's own zone is always protected; an admission zone that is not
    # the candidate itself is added too. Each running test keeps its own held
    # gates, and the candidate's hold-open gates are trial holds on every zone.
    protected = [spec['zone']]
    if admission and admission['zone'] not in protected:
        protected.append(admission['zone'])
    require(isolation_holds(ctx, cfg, protected=protected, trial_holds=spec['hold_open']),
            'ISOLATION_LOST', test)
    if _outer_open(ctx):
        zones = _protected_zones(ctx, cfg, h['session'])
        required = _load_bearing_locked(cfg, ctx, zones, set(spec['hold_open']))
        require(not required or isinstance(confirm, list) and confirm,
                'GATE_CONFIRMATION_REQUIRED', required)
        for gate in required:
            require(_fresh_locked(ctx, gate, h['opening'], confirm or []),
                    'STALE_GATE_CONFIRMATION', gate)
