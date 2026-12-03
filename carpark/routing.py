"""Deterministic breadth-first search over simultaneous pallet positions."""
from collections import deque
from . import bay, pallet
from .store import require

MAX_NODES = 9
MAX_PALLETS = 7


def resources(step):
    keys = {'node:'+step['src'], 'node:'+step['dst'], 'machine:'+step['machine'], 'pallet:'+step['board'], 'bay:H'}
    if step.get('carrier'):
        keys.add('node:'+step['carrier'])
    if step.get('vehicle'):
        keys.add('vehicle:'+step['vehicle'])
    return keys


def search(ctx, kind, vehicle, target, session, config_version, owner=None):
    config = ctx.get('config:garage')
    require(config['version']==config_version,'STALE_CONFIG')
    current = bay.active(ctx,session)
    require((kind,vehicle)==(current['kind'],current['vehicle']),'SESSION_MISMATCH')
    require((target=='H')==(kind=='retrieve'),'INVALID_TARGET')
    ctx.get('node:'+target)
    boards, nodes = ctx.group('pallet'),ctx.group('node')
    require(len(nodes)<=MAX_NODES and len(boards)<=MAX_PALLETS,'SCALE_UNSUPPORTED')
    main = current['board']
    b = ctx.get('pallet:'+main)
    require(b['vehicle']==vehicle and b['position'] is not None,'VEHICLE_NOT_STABLE')
    ids = sorted(k for k,p in boards.items() if p['position'] is not None)
    size = {k:pallet.combined(boards[k],ctx.get('vehicle:'+boards[k]['vehicle']) if boards[k]['vehicle'] else None) for k in ids}
    initial = tuple(boards[k]['position'] for k in ids)
    queue = deque([initial]); parent = {initial:None}; blocked = set()
    locks = {k for k,v in ctx.group('lock').items() if v['plan']!=owner}
    unknown = pallet.unknown(ctx)
    edges = sorted(config['edges'],key=lambda e:e['id'])
    while queue:
        state = queue.popleft()
        if state[ids.index(main)]==target:
            steps = []
            while parent[state]:
                state, step = parent[state]
                steps.append(step)
            return {'steps':steps[::-1], 'request':dict(kind=kind,vehicle=vehicle,target=target,session=session,
                                                       config_version=config_version)}
        occupied = set(state)
        for i,key in enumerate(ids):
            for edge in edges:
                src,dst = edge['src'],edge['dst']
                if src != state[i]:
                    continue
                step = edge | {'board':key,'vehicle':boards[key]['vehicle'],'combined':size[key],
                               'destination_limit':nodes[dst]['limit']}
                carrier = edge.get('carrier')
                if dst in occupied or (carrier and carrier not in (src,dst) and carrier in occupied):
                    blocked.add(('OCCUPIED',dst if dst in occupied else carrier))
                elif {src,dst,carrier} & unknown:
                    blocked.add(('UNKNOWN_COVERAGE',edge['id']))
                elif resources(step) & locks:
                    blocked.update(('COMMITTED',k) for k in resources(step)&locks)
                elif 'H' in (src,dst) and key!=main:
                    blocked.add(('SESSION_BOARD','H'))
                elif not pallet.fits(size[key],edge['limit']):
                    blocked.add(('EDGE_LIMIT',edge['id']))
                elif not pallet.fits(size[key],nodes[dst]['limit']):
                    blocked.add(('NODE_LIMIT',dst))
                else:
                    next_state = state[:i]+(dst,)+state[i+1:]
                    if next_state not in parent:
                        parent[next_state] = (state,step)
                        queue.append(next_state)
    require(False,'UNREACHABLE',[{'reason':why,'resource':key} for why,key in sorted(blocked)])
