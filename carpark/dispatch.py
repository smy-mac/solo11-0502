"""Atomic commitments, simulated instructions and recovery."""
from . import bay, machine, pallet, routing
from .store import require

ACTIONS={'reserve','issue','arrive','cancel','recover','resume'}


def owned(ctx,plan):
    return {k for k,v in ctx.group('lock').items() if v['plan']==plan}


def commit_resources(ctx,plan,resources):
    current=owned(ctx,plan)
    for r in sorted(resources-current):
        require('lock:'+r not in ctx.items,'RESOURCE_COMMITTED',r)
        ctx.create('lock:'+r,plan=plan,**ctx.evidence())
    for r in current-resources:
        del ctx.items['lock:'+r]


def needed(steps):
    return set().union(*(routing.resources(s) for s in steps))


def dependencies(ctx,steps):
    keys=needed(steps)-{'bay:H'}
    keys.add('config:garage')
    for s in steps:
        m=ctx.get('machine:'+s['machine'])
        keys.update(machine.component_keys(s['machine'],m))
    return {k:ctx.get(k)['version'] for k in sorted(keys)}


def qualification(ctx,steps):
    for s in steps:
        machine.qualify(ctx,s['machine'],s['direction'],machine.classify(ctx,s))


def clearance_stamp(ctx,session):
    h,s=ctx.get('bay:H'),bay.active(ctx,session)
    return {'opening':h['opening'],'clearance':s['clearance'] and s['clearance']['evidence'],
            'session_version':s['version'],'door_version':h['version']}


def reserve(ctx,plan,kind,vehicle,target,session,config_version,steps=None,parallel=False):
    require(type(parallel) is bool,'INVALID_DATA')
    request=dict(kind=kind,vehicle=vehicle,target=target,session=session,config_version=config_version)
    proposed=routing.search(ctx,**request)['steps']
    require(steps is None or steps==proposed,'STALE_PROPOSAL')
    qualification(ctx,proposed)
    stamp=clearance_stamp(ctx,session)
    p=ctx.create('plan:'+plan,request=request,steps=proposed,cursor=0,revision=1,parallel=parallel,
                 active=[] if parallel else None,
                 status='ready' if proposed else 'completed',stamp=stamp,
                 dependencies=dependencies(ctx,proposed),reason=None,
                 **({'done':[]} if parallel else {}))
    commit_resources(ctx,plan,needed(proposed))
    return p


def exact_position(ctx,step):
    b=ctx.get('pallet:'+step['board'])
    require(b['position']==step['src'] and not b['unknown'],'SOURCE_MISMATCH')
    coverage={step['dst']}
    if step.get('carrier') and step['carrier']!=step['src']:
        coverage.add(step['carrier'])
    require(not coverage & pallet.unknown(ctx) and all(pallet.occupant(ctx,n) is None for n in coverage),
            'POSITION_BLOCKED',sorted(coverage))


def record_instruction(ctx,plan,p,step,instruction,grade,fault=None,location_version=None,segment=None):
    m=step['machine']; board=step['board']
    coverage={step['src'],step['dst']}
    if step.get('carrier'):
        coverage.add(step['carrier'])
    if fault:
        coverage.update(ctx.get('pallet:'+board)['unknown']['coverage'])
    record=ctx.create('instruction:'+instruction,**ctx.evidence(plan=plan,revision=p['revision'],
                      segment=p['cursor']+1 if segment is None else segment,step=step,grade=grade,
                      status='issued',fault=fault,location_version=location_version,
                      **machine.generations(ctx,m)))
    ctx.update('pallet:'+board,position=None,unknown=dict(instruction=instruction,coverage=sorted(coverage),
               last_trusted=(ctx.get('pallet:'+board)['unknown'] or {}).get('last_trusted',step['src'])))
    ctx.update('machine:'+m,active='instruction:'+instruction,stopped=None)
    if p.get('parallel'):
        ctx.update('plan:'+plan,active=p['active']+[instruction])
    else:
        ctx.update('plan:'+plan,active=instruction)
    return dict(record,instruction=instruction)


def issue(ctx,plan,revision,segment):
    p=ctx.get('plan:'+plan)
    parallel=bool(p.get('parallel'))
    if parallel:
        require(p['status']=='ready','PLAN_NOT_READY',p['reason'])
        flying={ctx.get('instruction:'+x)['segment'] for x in p['active']}
        require(revision==p['revision'] and 1<=segment<=len(p['steps']) and
                segment not in p['done'] and segment not in flying,'SEGMENT_ORDER')
        s=p['steps'][segment-1]
    else:
        require(p['status']=='ready' and not p['active'],'PLAN_NOT_READY',p['reason'])
        require((revision,segment)==(p['revision'],p['cursor']+1),'SEGMENT_ORDER')
        s=p['steps'][p['cursor']]
    require(routing.resources(s)<=owned(ctx,plan),'COMMITMENT_LOST')
    exact_position(ctx,s)
    stamp=clearance_stamp(ctx,p['request']['session'])
    require(stamp['opening']==p['stamp']['opening'] and (p['stamp']['clearance'] is None or
            stamp['clearance']==p['stamp']['clearance']),'CLEARANCE_CHANGED')
    bay.authorize(ctx,p['request']['session'],s)
    for key,v in p['dependencies'].items():
        require(ctx.get(key)['version']==v,'STALE_AUTHORIZATION',key)
    grade=machine.classify(ctx,s)
    machine.qualify(ctx,s['machine'],s['direction'],grade)
    ctx.update('plan:'+plan,stamp=stamp)
    record=record_instruction(ctx,plan,p,s,ctx.id,grade,segment=segment if parallel else None)
    if parallel:
        # This plan's own issue bumped its machine and board. Track those
        # versions so they are not mistaken for external change later.
        deps=dict(p['dependencies'])
        deps['machine:'+s['machine']]=ctx.get('machine:'+s['machine'])['version']
        deps['pallet:'+s['board']]=ctx.get('pallet:'+s['board'])['version']
        ctx.update('plan:'+plan,dependencies=deps)
    return record


def arrive(ctx,instruction,segment,generation,components,board,src,dst,direction,receipt):
    i=ctx.get('instruction:'+instruction); s=i['step']; m=s['machine']
    require(isinstance(receipt,str) and receipt.strip(),'INVALID_RECEIPT')
    require(i['status']=='issued','INSTRUCTION_NOT_OPEN',i['status'])
    require((segment,board,src,dst,direction)==(i['segment'],s['board'],s['src'],s['dst'],s['direction']),
            'RECEIPT_MISMATCH')
    g=dict(generation=generation,components=components)
    require(g==machine.generations(ctx,m)=={k:i[k] for k in g},'STALE_GENERATION')
    require(ctx.time>=i['time'],'STALE_TIME')
    p=ctx.get('plan:'+i['plan']); b=ctx.get('pallet:'+board)
    parallel=bool(p.get('parallel'))
    require((instruction in p['active'] if parallel else p['active']==instruction) and
            ctx.get('machine:'+m)['active']=='instruction:'+instruction and
            b['position'] is None and b['unknown']['instruction']==instruction,'MOVEMENT_NOT_ACTIVE')
    require(pallet.occupant(ctx,dst) is None and 'node:'+dst in owned(ctx,i['plan']),'POSITION_BLOCKED',dst)
    if i['fault']:
        f=ctx.get('fault:'+i['fault'])
        require(f['status']=='recovering' and f['location_version']==i['location_version'],'STALE_LOCATION')
    ctx.update('pallet:'+board,position=dst,unknown=None,last_receipt=receipt)
    machine.cycle(ctx,m,direction,i['grade'],receipt)
    ctx.update('instruction:'+instruction,status='arrived',receipt=receipt,arrival=ctx.evidence(position=dst))
    if i['fault']:
        f=ctx.get('fault:'+i['fault'])
        ctx.update('instruction:'+f['instruction'],status='recovered',recovery=instruction)
        ctx.update('fault:'+i['fault'],status='closed',resolution=receipt,owner=ctx.actor)
        ctx.update('order:'+f['order'],status='closed',resolution=receipt)
        if parallel:
            remaining=[x for x in p['active'] if x not in (instruction,f['instruction'])]
            keep=set().union(*(routing.resources(ctx.get('instruction:'+x)['step']) for x in remaining))
            commit_resources(ctx,i['plan'],keep)
            ctx.update('plan:'+i['plan'],active=remaining,
                       status='frozen' if p['status']!='cancelled' else 'cancelled',reason='RECOVERED_REPLAN')
        else:
            commit_resources(ctx,i['plan'],set())
            ctx.update('plan:'+i['plan'],active=None,status='frozen' if p['status']!='cancelled' else 'cancelled',
                       reason='RECOVERED_REPLAN')
    elif parallel:
        # Completion is tracked per segment identity, never by counting
        # receipts: a later segment arriving first must not mark earlier
        # segments done.
        done=sorted(p['done']+[i['segment']])
        remaining=[x for x in p['active'] if x!=instruction]
        prior=p['dependencies'].copy()
        # This plan's own issues and arrivals advanced the versions they
        # changed. Any other gap is external and fails the next issue.
        for key in prior:
            if ctx.before[key]['version']==prior[key]:
                prior[key]=ctx.items[key]['version']
        status=p['status']
        if status=='cancelled':
            if not remaining:
                commit_resources(ctx,i['plan'],set())
        elif len(done)==len(p['steps']):
            commit_resources(ctx,i['plan'],set())
            status='completed'
        ctx.update('plan:'+i['plan'],active=remaining,done=done,cursor=len(done),
                   dependencies=prior,status=status)
    else:
        cursor=p['cursor']+1
        prior=p['dependencies'].copy()
        # This instruction changed its board and machine once on issue. Only
        # advance those dependencies if no external change intervened.
        for key in prior:
            before=ctx.before[key]['version']
            expected=prior[key]+int(key in ('pallet:'+board,'machine:'+m))
            if before==expected:
                prior[key]=ctx.items[key]['version']
        status=p['status']
        if status=='cancelled' or cursor==len(p['steps']):
            commit_resources(ctx,i['plan'],set())
            if status!='cancelled':
                status='completed'
        ctx.update('plan:'+i['plan'],active=None,cursor=cursor,dependencies=prior,status=status)
    return {'board':board,'position':dst,'receipt':receipt,'stopped':receipt,'instruction':instruction}


def cancel(ctx,plan):
    p=ctx.get('plan:'+plan)
    require(p['status'] in ('ready','frozen'),'PLAN_NOT_READY')
    if p.get('parallel'):
        flying=[ctx.get('instruction:'+x) for x in p['active']]
        if not flying:
            keep=set()
        elif any(i['status']=='sealed' or i['fault'] for i in flying):
            keep=owned(ctx,plan)
        else:
            keep=set().union(*(routing.resources(i['step']) for i in flying))
        commit_resources(ctx,plan,keep)
    elif p['active']:
        i=ctx.get('instruction:'+p['active'])
        commit_resources(ctx,plan,owned(ctx,plan) if i['status']=='sealed' or i['fault'] else routing.resources(i['step']))
    else:
        commit_resources(ctx,plan,set())
    return ctx.update('plan:'+plan,status='cancelled',reason='CANCELLED')


def resume(ctx,plan,revision):
    p=ctx.get('plan:'+plan)
    require(p['revision']==revision and p['status'] in ('ready','frozen') and not p['active'],'RESUME_BLOCKED')
    session=p['request']['session']; h=ctx.get('bay:H'); s=bay.active(ctx,session)
    require(not h['incident'] and h['outer']==bay.LOCKED and bay.clear(h,s),'CLEARANCE_REQUIRED')
    request=p['request'] | {'config_version':ctx.get('config:garage')['version']}
    steps=routing.search(ctx,**request,owner=plan)['steps']
    qualification(ctx,steps)
    commit_resources(ctx,plan,needed(steps))
    fields=dict(request=request,revision=revision+1,cursor=0,steps=steps,
                status='ready' if steps else 'completed',reason=None,stamp=clearance_stamp(ctx,session),
                dependencies=dependencies(ctx,steps))
    if p.get('parallel'):
        fields['done']=[]
    return ctx.update('plan:'+plan,**fields)


def recover(ctx,fault,edge,location_version):
    f=ctx.get('fault:'+fault)
    require(f['status']=='recovery_ready' and f['location'] and f['location_version']==location_version,'RECOVERY_EVIDENCE')
    require(ctx.time>=max(f['reinstated_time'],f['observations'][-1]['time']),'STALE_TIME')
    i=ctx.get('instruction:'+f['instruction']); plan=i['plan']; p=ctx.get('plan:'+plan)
    parallel=bool(p.get('parallel'))
    open_instruction=f['instruction'] in p['active'] if parallel else p['active']==f['instruction']
    require(i['status']=='sealed' and open_instruction,'RECOVERY_BLOCKED')
    config=ctx.get('config:garage')
    edge=next((r for r in config['recovery'] if r['id']==edge and r['original']==i['step']['id'] and
               r['src']==f['location']),None)
    require(edge is not None,'RECOVERY_EDGE')
    s=i['step'] | edge | {'destination_limit':ctx.get('node:'+edge['dst'])['limit'],
                          'crosses_h':'H' in (i['step']['src'],i['step']['dst'])}
    require(pallet.fits(s['combined'],s['limit']) and pallet.fits(s['combined'],ctx.get('node:'+s['dst'])['limit']),
            'RECOVERY_LIMIT')
    b=ctx.get('pallet:'+s['board'])
    require(b['unknown']['instruction']==f['instruction'] and pallet.occupant(ctx,s['dst']) is None and
            all(not other['unknown'] or s['dst'] not in other['unknown']['coverage'] for key,other in
                ctx.group('pallet').items() if key!=s['board']),'POSITION_BLOCKED',s['dst'])
    grade=machine.classify(ctx,s)
    machine.qualify(ctx,s['machine'],s['direction'],grade,recovery=fault)
    order=ctx.get('order:'+f['order']); trial=ctx.get('trial:'+f['trial'])
    require(trial['generations']==machine.generations(ctx,s['machine']) and
            ctx.get('component:'+s['machine']+'/'+order['repair']['component'])['revision']==order['repair']['revision'],
            'STALE_TRIAL')
    bay.authorize(ctx,p['request']['session'],s)
    commit_resources(ctx,plan,owned(ctx,plan)|routing.resources(s))
    ctx.update('fault:'+fault,status='recovering',owner=ctx.actor,recovery=ctx.id)
    return record_instruction(ctx,plan,p,s,ctx.id,grade,fault,location_version,
                              segment=i['segment'] if parallel else None)
