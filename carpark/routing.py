"""Deterministic best-first search over simultaneous pallet positions."""
from collections import deque
from heapq import heappop, heappush
from . import bay, pallet
from .store import require

MAX_NODES = 9
MAX_PALLETS = 7
MAX_RETAINED = 4
UNBOUNDED = 1 << 30


def resources(step):
    keys = {'node:'+step['src'], 'node:'+step['dst'], 'machine:'+step['machine'], 'pallet:'+step['board'], 'bay:H'}
    if step.get('carrier'):
        keys.add('node:'+step['carrier'])
    if step.get('vehicle'):
        keys.add('vehicle:'+step['vehicle'])
    return keys


def inputs(ctx, session):
    """Version of every entity the joint-occupancy search can read."""
    keys = ['config:garage', 'bay:H', 'session:'+session]
    for prefix in ('node', 'pallet', 'vehicle', 'lock'):
        keys += sorted(prefix+':'+k for k in ctx.group(prefix))
    return {k: ctx.get(k)['version'] for k in keys}


def _walk(config, source, reverse):
    dist = {source: 0}
    queue = deque([source])
    while queue:
        node = queue.popleft()
        for edge in config['edges']:
            src, dst = (edge['dst'], edge['src']) if reverse else (edge['src'], edge['dst'])
            if src == node and dst not in dist:
                dist[dst] = dist[node]+1
                queue.append(dst)
    return dist


def static_estimate(config, target):
    """Directed edge-count distance from every node to the target."""
    return _walk(config, target, reverse=True)


def retained_estimate(config, nodes, ids, main, initial, target):
    """Exact remaining-segment counts for a relaxation that keeps the main
    board plus the pallets currently sitting on its static shortest paths.

    Dropped pallets and the dropped SESSION_BOARD, size, commitment and
    unknown-coverage checks only remove refusals, so every move sequence
    legal in the full joint problem stays legal in this smaller space and
    the relaxed count never overestimates the true remainder (admissible).
    One legal full move shifts the kept projection by at most one relaxed
    move, so the estimate is consistent as well."""
    start = initial[ids.index(main)]
    to_target = static_estimate(config, target)
    if start not in to_target:
        return None
    from_start = _walk(config, start, reverse=False)
    shortest = to_target[start]
    on_path = {n for n in from_start if n in to_target and from_start[n]+to_target[n] == shortest}
    keep = [main]+[k for k in ids if k != main and initial[ids.index(k)] in on_path]
    index = [ids.index(k) for k in keep[:MAX_RETAINED]]
    by_dst = {}
    for edge in config['edges']:
        by_dst.setdefault(edge['dst'], []).append(edge['src'])
    names = sorted(nodes)
    dist, queue = {}, deque()

    def enroll(prefix):
        if len(prefix) == len(index):
            dist[tuple(prefix)] = 0
            queue.append(tuple(prefix))
            return
        for node in names:
            if node != target and node not in prefix:
                enroll(prefix+[node])

    enroll([target])
    while queue:
        state = queue.popleft()
        for j, pos in enumerate(state):
            for src in by_dst.get(pos, ()):
                if src not in state:
                    prev = state[:j]+(src,)+state[j+1:]
                    if prev not in dist:
                        dist[prev] = dist[state]+1
                        queue.append(prev)
    return index, dist


def search(ctx, kind, vehicle, target, session, config_version, owner=None, budget=None,
           estimate='retained'):
    config = ctx.get('config:garage')
    require(config['version'] == config_version, 'STALE_CONFIG')
    current = bay.active(ctx, session)
    require((kind, vehicle) == (current['kind'], current['vehicle']), 'SESSION_MISMATCH')
    require((target == 'H') == (kind == 'retrieve'), 'INVALID_TARGET')
    ctx.get('node:'+target)
    boards, nodes = ctx.group('pallet'), ctx.group('node')
    require(len(nodes) <= MAX_NODES and len(boards) <= MAX_PALLETS, 'SCALE_UNSUPPORTED')
    main = current['board']
    b = ctx.get('pallet:'+main)
    require(b['vehicle'] == vehicle and b['position'] is not None, 'VEHICLE_NOT_STABLE')
    ids = sorted(k for k, p in boards.items() if p['position'] is not None)
    size = {k: pallet.combined(boards[k], ctx.get('vehicle:'+boards[k]['vehicle'])
                               if boards[k]['vehicle'] else None) for k in ids}
    initial = tuple(boards[k]['position'] for k in ids)
    locks = {k for k, v in ctx.group('lock').items() if v['plan'] != owner}
    unknown = pallet.unknown(ctx)
    edges = sorted(config['edges'], key=lambda e: e['id'])
    main_index = ids.index(main)
    if estimate == 'static':
        table = static_estimate(config, target)

        def remaining(state):
            return table.get(state[main_index], UNBOUNDED)
    else:
        relaxed = retained_estimate(config, nodes, ids, main, initial, target)
        if relaxed is None:
            def remaining(state):
                return UNBOUNDED
        else:
            index, table = relaxed

            def remaining(state):
                return table.get(tuple(state[i] for i in index), UNBOUNDED)
    # Complete occupancies are checked in ascending estimated total segments,
    # ties broken by the original pallet-id/edge-id route order, so the first
    # goal checked is the shortest route and the first of its length in that
    # order. Each occupancy counts once, the first time it is checked for the
    # goal or for successors, the target occupancy included.
    parent = {initial: None}
    best = {initial: ()}
    queue = [(remaining(initial), (), initial)]
    blocked = set()
    checks = 0
    while queue:
        _, rank, state = heappop(queue)
        if rank != best.get(state):
            continue
        require(budget is None or checks < budget, 'SEARCH_INCOMPLETE', {'checks': checks})
        checks += 1
        if state[main_index] == target:
            steps = []
            while parent[state]:
                state, step = parent[state]
                steps.append(step)
            return {'steps': steps[::-1], 'checks': checks,
                    'request': dict(kind=kind, vehicle=vehicle, target=target, session=session,
                                    config_version=config_version)}
        occupied = set(state)
        for i, key in enumerate(ids):
            for edge in edges:
                src, dst = edge['src'], edge['dst']
                if src != state[i]:
                    continue
                step = edge | {'board': key, 'vehicle': boards[key]['vehicle'], 'combined': size[key],
                               'destination_limit': nodes[dst]['limit']}
                carrier = edge.get('carrier')
                if dst in occupied or (carrier and carrier not in (src, dst) and carrier in occupied):
                    blocked.add(('OCCUPIED', dst if dst in occupied else carrier))
                elif {src, dst, carrier} & unknown:
                    blocked.add(('UNKNOWN_COVERAGE', edge['id']))
                elif resources(step) & locks:
                    blocked.update(('COMMITTED', k) for k in resources(step) & locks)
                elif 'H' in (src, dst) and key != main:
                    blocked.add(('SESSION_BOARD', 'H'))
                elif not pallet.fits(size[key], edge['limit']):
                    blocked.add(('EDGE_LIMIT', edge['id']))
                elif not pallet.fits(size[key], nodes[dst]['limit']):
                    blocked.add(('NODE_LIMIT', dst))
                else:
                    next_state = state[:i]+(dst,)+state[i+1:]
                    nrank = rank+((i, edge['id']),)
                    current = best.get(next_state)
                    if current is None or (len(nrank), nrank) < (len(current), current):
                        left = remaining(next_state)
                        if left < UNBOUNDED:
                            best[next_state] = nrank
                            parent[next_state] = (state, step)
                            heappush(queue, (len(nrank)+left, nrank, next_state))
    require(False, 'UNREACHABLE', [{'reason': why, 'resource': key} for why, key in sorted(blocked)])
