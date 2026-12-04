"""Vehicle custody and fixed-orientation geometry."""
from .store import require

ACTIONS = {'configure','register','load','route','weigh','grade-evidence'}


def dimensions(values):
    require(isinstance(values,list) and len(values)==4 and
            all(type(v) is int and v>0 for v in values),'INVALID_SPEC')
    return values


def fits(size, limit):
    return all(a <= b for a,b in zip(size,limit))


def combined(board, vehicle=None):
    length,width,height,mass = board['size']
    if vehicle is None:
        return list(board['size'])
    a,b,c,d = vehicle['size']
    return [max(a,length),max(b,width),height+c,mass+d]


def configure(ctx, nodes, edges, source, recovery=None):
    require('H' in nodes and bool(source), 'INVALID_GRAPH')
    ctx.create('config:garage', source=source, edges=edges, recovery=recovery or [])
    for key, spec in nodes.items():
        ctx.create('node:'+key, **(spec | {'limit':dimensions(spec['limit'])}))
    ids = set()
    for edge in edges:
        dimensions(edge['limit'])
        require(edge['id'] not in ids and edge['src'] in nodes and edge['dst'] in nodes
                and edge['src'] != edge['dst'] and edge['machine'] and edge['direction'],'INVALID_EDGE')
        ids.add(edge['id'])
    recovery_ids = set()
    for edge in recovery or []:
        original = next((e for e in edges if e['id']==edge['original']),None)
        require(original and edge['id'] not in recovery_ids and edge['machine']==original['machine']
                and edge['src'] in (original['src'],original['dst'],original.get('carrier'), 'inside:'+original['id'])
                and edge['dst'] in (original['src'],original['dst'],original.get('carrier'))
                and edge['dst'] in nodes and edge['src']!=edge['dst'],'INVALID_EDGE')
        dimensions(edge['limit'])
        recovery_ids.add(edge['id'])
    return {'nodes': sorted(nodes)}


def occupant(ctx, node):
    return next((k for k,p in ctx.group('pallet').items() if p['position']==node),None)


def unknown(ctx):
    return {node for p in ctx.group('pallet').values() if p['unknown'] for node in p['unknown']['coverage']}


def register(ctx, source, revision, vehicle=None, board=None, opening=False):
    require(bool(source) and type(revision) is int and revision>0 and (vehicle or board),'INVALID_SPEC')
    if vehicle:
        ctx.create('vehicle:'+vehicle['id'],size=dimensions(vehicle['size']),source=source,revision=revision,
                   custody='outside')
    if board:
        p = board['id']
        pos = board['position']
        v = board.get('vehicle')
        require(not v or opening is True,'OPENING_FACT_REQUIRED')
        require(occupant(ctx,pos) is None and pos not in unknown(ctx) and 'lock:node:'+pos not in ctx.items,
                'POSITION_BLOCKED',pos)
        entry = dict(size=dimensions(board['size']),capacity=dimensions(board['capacity']), source=source,
                     revision=revision, position=pos, vehicle=v, unknown=None, opening=opening)
        car = ctx.get('vehicle:'+v) if v else None
        if car:
            require(car['custody']=='outside','ALREADY_BOUND')
            require(fits(car['size'],entry['capacity']),'PALLET_CAPACITY')
            ctx.update('vehicle:'+v,custody='stored', basis=ctx.id)
        require(fits(combined(entry,car),ctx.get('node:'+pos)['limit']),'NODE_LIMIT',pos)
        ctx.create('pallet:'+p,**entry)
    return {'vehicle':vehicle and vehicle['id'], 'pallet':board and board['id']}


def load(ctx, session, vehicle, board, receipt):
    from . import bay
    current = bay.active(ctx,session)
    require((current['kind'],current['vehicle'],current['board'])==('store',vehicle,board),'SESSION_MISMATCH')
    bay.personnel_access(ctx)
    b, v = ctx.get('pallet:'+board),ctx.get('vehicle:'+vehicle)
    for key in ('pallet:'+board,'vehicle:'+vehicle):
        require(key in ctx.expected,'EXPECTED_VERSION_REQUIRED',key)
    require(b['position']=='H' and b['vehicle'] is None and v['custody']=='outside','LOAD_STATE')
    require(fits(v['size'],b['capacity']),'PALLET_CAPACITY')
    require(fits(combined(b,v),ctx.get('node:H')['limit']),'NODE_LIMIT','H')
    require(isinstance(receipt,str) and receipt.strip(),'INVALID_RECEIPT')
    ctx.create('load:'+receipt,**ctx.evidence(board=board,vehicle=vehicle,session=session))
    ctx.update('pallet:'+board,vehicle=vehicle)
    ctx.update('vehicle:'+vehicle,custody='stored',basis=receipt)
    return {'position':'H','vehicle':vehicle,'board':board}


def route(ctx, kind, vehicle, target, session, config_version):
    from .routing import search
    return search(ctx, kind, vehicle, target, session, config_version)


def weigh(ctx, batch, items, corrections, source=None):
    """Register a named weighing slip: per-vehicle net readings and the
    batch's remaining integer zero-correction candidates."""
    from . import weighing
    return weighing.register_slip(ctx, batch, items, corrections, source)


def grade_evidence(ctx, observation, machine, board, batch, plan, segment, direction, grade,
                   generation, components, source, evidence=None, revision=None):
    """Register independent stopped-state automatic grade evidence."""
    from . import weighing
    return weighing.register_evidence(
        ctx, observation or evidence, machine, board, batch, plan, segment, direction, grade,
        generation, components, source, revision=revision)
