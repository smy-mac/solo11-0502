"""Handover evidence, door interlock and transfer of custody."""
from . import isolation
from .store import require

ACTIONS = {'open-session','door','exit','witness','incident','release','collect','close-session','gate'}
LOCKED, CLOSED, OPEN = 'locked','closed','open'


def active(ctx, session):
    s = ctx.get('session:'+session)
    require(s['status']=='active' and ctx.get('bay:H')['session']==session,'INACTIVE_SESSION')
    return s


def stopped(ctx):
    return not any(m['active'] for m in ctx.group('machine').values())


def personnel_access(ctx):
    h=ctx.get('bay:H')
    require(not h['incident'] and h['inner']==LOCKED and h['outer']==OPEN,'PERSONNEL_INTERLOCK')
    isolation.require_personnel_safe(ctx)


def open_session(ctx, session, kind, vehicle, board, requester, attendant):
    require(kind in ('store','retrieve') and all(isinstance(v,str) and v.strip() for v in
            (session,vehicle,board,requester,attendant)), 'INVALID_SESSION')
    if 'bay:H' not in ctx.items:
        ctx.create('bay:H',inner=LOCKED,outer=LOCKED,opening=0,session=None,incident=None,last_time=-1)
    h=ctx.get('bay:H')
    require(h['session'] is None and not h['incident'] and h['inner']==h['outer']==LOCKED,'BAY_BUSY')
    isolation.require_personnel_safe(ctx)
    require(ctx.time >= h['last_time'],'STALE_TIME')
    ctx.create('session:'+session,kind=kind,vehicle=vehicle,board=board,requester=requester,
               attendant=attendant,status='active',exit=None,clearance=None,release=None,eligible=None,
               admission=None,opened=ctx.time)
    ctx.update('bay:H',session=session,last_time=ctx.time)
    return {'session':session}


def freeze(ctx,session,reason):
    for pid,p in ctx.group('plan').items():
        if p['request']['session']==session and p['status'] in ('ready','frozen'):
            ctx.update('plan:'+pid,status='frozen',reason=reason)


def clear(h,s):
    return bool(s['clearance'] and s['clearance']['opening']==h['opening'])


def authorize(ctx,session,step):
    h,s = ctx.get('bay:H'),active(ctx,session)
    require(not h['incident'] and h['outer']==LOCKED and clear(h,s),'CLEARANCE_REQUIRED')
    require(ctx.time>=max(h['last_time'],s['clearance']['time']),'STALE_TIME')
    crosses = step.get('crosses_h',False) or 'H' in (step['src'],step['dst'])
    require(h['inner']==(OPEN if crosses else LOCKED),'INNER_INTERLOCK')
    require(not crosses or step['board']==s['board'],'SESSION_BOARD')


def transfer_ready(ctx,s):
    b=ctx.get('pallet:'+s['board'])
    h=ctx.get('bay:H')
    require(s['kind']=='retrieve' and b['position']=='H' and b['vehicle']==s['vehicle'] and
            h['inner']==LOCKED and not h['incident'],'RELEASE_BLOCKED')
    isolation.require_personnel_safe(ctx)


def door(ctx,session,side,state,purpose=None):
    from .pallet import occupant, unknown
    h,s=ctx.get('bay:H'),ctx.get('session:'+session)
    require(h['session']==session and (s['status']=='active' or s['status']=='collected' and
            side=='outer' and state in (CLOSED,LOCKED)), 'INACTIVE_SESSION')
    require(side in ('inner','outer') and state in (OPEN,CLOSED,LOCKED),'INVALID_DOOR')
    require(ctx.time >= h['last_time'],'STALE_TIME')
    require(not h['incident'],'BAY_ISOLATED')
    require((h[side],state) in {(LOCKED,CLOSED),(CLOSED,LOCKED),(CLOSED,OPEN),(OPEN,CLOSED)},'DOOR_TRANSITION')
    isolation.require_personnel_safe(ctx)
    if side=='outer' or h['outer']!=LOCKED:
        require(h['inner']==LOCKED or side=='inner' and state==LOCKED,'PERSONNEL_INTERLOCK')
    if side=='inner' and state in (OPEN,CLOSED) and h[side]!=OPEN:
        require(h['outer']==LOCKED and clear(h,s),'CLEARANCE_REQUIRED')
    if state==OPEN:
        require(h['outer' if side=='inner' else 'inner']==LOCKED,'DOOR_INTERLOCK')
    if side=='outer' and state==OPEN:
        eligible=None; admission=None
        # The current physical isolation is re-judged at the moment the outer
        # door actually opens, independent of any previously granted credential.
        cfg=isolation.config(ctx)
        if cfg is not None:
            protected=[]
            current_adm=s.get('admission')
            if current_adm and current_adm['opening']==h['opening']:
                protected.append(current_adm['zone'])
            require(isolation.isolation_holds(ctx,cfg,protected),'ISOLATION_LOST')
        if purpose=='collect':
            require(s['release'] and s['release']['opening']==h['opening'],'RELEASE_REQUIRED')
            require(ctx.time>=s['release']['time'],'STALE_TIME')
            transfer_ready(ctx,s)
            eligible=ctx.evidence(opening=h['opening']+1,release=s['release']['evidence'])
            admission=s.get('admission')
            if admission:
                require(admission['opening']==h['opening'],'RELEASE_REQUIRED')
                admission=admission | {'opening':h['opening']+1}
        elif s['kind']=='retrieve':
            require(purpose=='prepare' and occupant(ctx,'H') is None and 'H' not in unknown(ctx),'PREPARATION_BLOCKED')
        h=ctx.update('bay:H',opening=h['opening']+1)
        ctx.update('session:'+session,exit=None,clearance=None,release=None,eligible=eligible,admission=admission)
        freeze(ctx,session,'OUTER_REOPENED')
    elif side=='outer' and state==CLOSED:
        ctx.update('session:'+session,eligible=None)
    return ctx.update('bay:H',**{side:state,'last_time':ctx.time,'door_evidence':ctx.id})


def exit(ctx,session,opening):
    h=ctx.get('bay:H'); s=active(ctx,session)
    require(h['outer']==OPEN and h['opening']==opening and not h['incident'],'EXIT_WINDOW')
    require(ctx.time>=h['last_time'] and (not s['exit'] or ctx.time>s['exit']['time']),'STALE_TIME')
    return ctx.update('session:'+session,exit=ctx.evidence(opening=opening),clearance=None)


def witness(ctx,session,opening,exit_id):
    h,s=ctx.get('bay:H'),active(ctx,session)
    e=s['exit']
    require(not h['incident'] and e and e['evidence']==exit_id and e['opening']==opening==h['opening'],'STALE_EXIT')
    require(ctx.actor!=e['actor'],'WITNESS_NOT_INDEPENDENT')
    require(ctx.time>e['time'] and ctx.time>=h['last_time'],'STALE_TIME')
    return ctx.update('session:'+session,clearance=ctx.evidence(opening=opening,exit_id=exit_id))


def incident(ctx,session,side,state,observation,verify=False,inner=None,outer=None):
    h=ctx.get('bay:H'); active(ctx,session)
    require(side in ('inner','outer') and state in (OPEN,CLOSED,LOCKED) and observation,'INVALID_OBSERVATION')
    require(ctx.time>=h['last_time'],'STALE_TIME')
    if verify:
        require(h['incident'] and stopped(ctx) and inner in (OPEN,CLOSED,LOCKED) and outer in (OPEN,CLOSED,LOCKED)
                and (inner==LOCKED or outer==LOCKED),'VERIFICATION_BLOCKED')
        return ctx.update('bay:H',inner=inner,outer=outer,incident=None,last_time=ctx.time,door_evidence=ctx.id)
    ctx.update('session:'+session,exit=None,clearance=None,release=None,eligible=None)
    freeze(ctx,session,'DOOR_INCIDENT')
    conflict=state==OPEN and h['outer' if side=='inner' else 'inner']!=LOCKED
    return ctx.update('bay:H',**{side:'unknown' if conflict else state},
                      opening=h['opening']+(side=='outer' and state==OPEN),last_time=ctx.time,
                      incident=ctx.evidence(side=side,state=state,observation=observation,conflict=conflict))


def release(ctx,session,test=None):
    h,s=ctx.get('bay:H'),active(ctx,session)
    transfer_ready(ctx,s)
    require(h['outer']==LOCKED and ctx.time>=h['last_time'],'RELEASE_BLOCKED')
    admission=isolation.build_admission(ctx,session,test) if test is not None else None
    return ctx.update('session:'+session,release=ctx.evidence(opening=h['opening']),admission=admission)


def gate(ctx,session,gate,state,confirm=None):
    return isolation.confirm_gate(ctx,session,gate,state,confirm)


def collect(ctx,session,vehicle,board,recipient,receipt):
    h,s=ctx.get('bay:H'),active(ctx,session)
    require((vehicle,board,recipient)==(s['vehicle'],s['board'],s['requester']),'COLLECTION_MISMATCH')
    require(isinstance(receipt,str) and receipt.strip(),'INVALID_RECEIPT')
    transfer_ready(ctx,s)
    require(s['eligible'] and h['outer']==OPEN and s['eligible']['opening']==h['opening']
            and ctx.time>=s['eligible']['time'],'COLLECTION_NOT_AUTHORIZED')
    ctx.update('pallet:'+board,vehicle=None)
    ctx.update('vehicle:'+vehicle,custody='departed',basis=receipt)
    ctx.update('bay:H',last_time=ctx.time)
    ctx.update('session:'+session,status='collected',eligible=None,collection=ctx.evidence(receipt=receipt,recipient=recipient))
    return {'vehicle':vehicle,'position':'outside','board':board,'board_position':'H','receipt':receipt}


def close_session(ctx,session):
    h,s=ctx.get('bay:H'),ctx.get('session:'+session)
    require(h['session']==session and h['inner']==h['outer']==LOCKED and not h['incident']
            and ctx.time>=h['last_time'],'SESSION_CLOSE_BLOCKED')
    isolation.require_personnel_safe(ctx)
    require(not any(p['request']['session']==session and p['status'] in ('ready','frozen')
                    for p in ctx.group('plan').values()),'SESSION_HAS_PLAN')
    require(s['status']=='collected' or s['kind']=='store' and any(
            p['request']['session']==session and p['status']=='completed' for p in ctx.group('plan').values()),
            'SESSION_CLOSE_BLOCKED')
    ctx.update('bay:H',session=None,last_time=ctx.time)
    return ctx.update('session:'+session,status='closed',closed=ctx.evidence())
