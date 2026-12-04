"""Atomic commitments, simulated instructions and recovery."""
from . import bay, machine, pallet, routing, weighing
from .store import require

ACTIONS={'reserve','issue','arrive','cancel','recover','resume','readiness'}


def owned(ctx,plan):
    return {k for k,v in ctx.group('lock').items() if v['plan']==plan}


def commit_resources(ctx,plan,resources):
    current=owned(ctx,plan)
    for r in sorted(resources-current):
        require('lock:'+r not in ctx.items,'RESOURCE_COMMITTED',r)
        ctx.create('lock:'+r,plan=plan)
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
        info=weighing.gate(ctx,s)
        # A segment still waiting for stop grade evidence keeps its resources
        # at reservation time; mechanical qualification is re-checked at issue.
        if info['weighing_enabled'] and not info['fixed'] and info['state']=='uncertain':
            continue
        machine.qualify(ctx,s['machine'],s['direction'],info['default_grade'])


def clearance_stamp(ctx,session):
    h,s=ctx.get('bay:H'),bay.active(ctx,session)
    return {'opening':h['opening'],'clearance':s['clearance'] and s['clearance']['evidence'],
            'session_version':s['version'],'door_version':h['version']}


def reserve(ctx,plan,kind,vehicle,target,session,config_version,steps=None):
    request=dict(kind=kind,vehicle=vehicle,target=target,session=session,config_version=config_version)
    proposed=routing.search(ctx,**request)['steps']
    require(steps is None or steps==proposed,'STALE_PROPOSAL')
    qualification(ctx,proposed)
    stamp=clearance_stamp(ctx,session)
    p=ctx.create('plan:'+plan,request=request,steps=proposed,cursor=0,revision=1,active=None,
                 status='ready' if proposed else 'completed',stamp=stamp,
                 dependencies=dependencies(ctx,proposed),reason=None)
    commit_resources(ctx,plan,needed(proposed))
    gates=[weighing.gate(ctx,s,plan,i+1) for i,s in enumerate(proposed)]
    return dict(p,gates=gates)


def exact_position(ctx,step):
    b=ctx.get('pallet:'+step['board'])
    require(b['position']==step['src'] and not b['unknown'],'SOURCE_MISMATCH')
    coverage={step['dst']}
    if step.get('carrier') and step['carrier']!=step['src']:
        coverage.add(step['carrier'])
    require(not coverage & pallet.unknown(ctx) and all(pallet.occupant(ctx,n) is None for n in coverage),
            'POSITION_BLOCKED',sorted(coverage))


def record_instruction(ctx,plan,p,step,instruction,grade,fault=None,location_version=None,grade_meta=None):
    m=step['machine']; board=step['board']
    coverage={step['src'],step['dst']}
    if step.get('carrier'):
        coverage.add(step['carrier'])
    if fault:
        coverage.update(ctx.get('pallet:'+board)['unknown']['coverage'])
    weight_fields={}
    if grade_meta:
        gate_info=grade_meta.get('gate') or {}
        weight_fields=dict(grade_source=grade_meta.get('grade_source'),
                           weight_batch=gate_info.get('batch'),
                           weight_candidates=gate_info.get('candidates'))
    record=ctx.create('instruction:'+instruction,**ctx.evidence(plan=plan,revision=p['revision'],
                      segment=p['cursor']+1,step=step,grade=grade,status='issued',fault=fault,
                      location_version=location_version,**weight_fields,
                      **machine.generations(ctx,m)))
    ctx.update('pallet:'+board,position=None,unknown=dict(instruction=instruction,coverage=sorted(coverage),
               last_trusted=(ctx.get('pallet:'+board)['unknown'] or {}).get('last_trusted',step['src'])))
    ctx.update('machine:'+m,active='instruction:'+instruction,stopped=None)
    ctx.update('plan:'+plan,active=instruction)
    return dict(record,instruction=instruction)


def issue(ctx,plan,revision,segment,grade=None):
    p=ctx.get('plan:'+plan)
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
    chosen,grade_meta=weighing.resolve_issue(ctx,s,plan,segment,grade)
    machine.qualify(ctx,s['machine'],s['direction'],chosen)
    ctx.update('plan:'+plan,stamp=stamp)
    return record_instruction(ctx,plan,p,s,ctx.id,chosen,grade_meta=grade_meta)


def readiness(ctx,plan):
    """Project which pending segment can be issued and which observation it awaits."""
    p=ctx.get('plan:'+plan)
    rows=[]
    for i,s in enumerate(p['steps']):
        segment=i+1
        info=weighing.gate(ctx,s,plan,segment)
        rows.append({'segment':segment,'status':'done' if segment<=p['cursor'] else 'pending',
                      'board':s['board'],'vehicle':s.get('vehicle'),'machine':s['machine'],
                      'direction':s['direction'],'src':s['src'],'dst':s['dst'],'gate':info})
    return {'plan':plan,'revision':p['revision'],'plan_status':p['status'],'cursor':p['cursor'],
            'segment_count':len(p['steps']),
            'next_segment':p['cursor']+1 if p['cursor']<len(p['steps']) else None,'segments':rows}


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
    require(p['active']==instruction and ctx.get('machine:'+m)['active']=='instruction:'+instruction and
            b['position'] is None and b['unknown']['instruction']==instruction,'MOVEMENT_NOT_ACTIVE')
    require(pallet.occupant(ctx,dst) is None and 'node:'+dst in owned(ctx,i['plan']),'POSITION_BLOCKED',dst)
    if i['fault']:
        f=ctx.get('fault:'+i['fault'])
        require(f['status']=='recovering' and f['location_version']==i['location_version'],'STALE_LOCATION')
    ctx.update('pallet:'+board,position=dst,unknown=None,last_receipt=receipt)
    machine.cycle(ctx,m,direction,i['grade'],receipt)
    ctx.update('instruction:'+instruction,status='arrived',receipt=receipt,arrival=ctx.evidence(position=dst))
    cursor=p['cursor']+1
    if i['fault']:
        ctx.update('instruction:'+f['instruction'],status='recovered',recovery=instruction)
        ctx.update('fault:'+i['fault'],status='closed',resolution=receipt,owner=ctx.actor)
        ctx.update('order:'+f['order'],status='closed',resolution=receipt)
        commit_resources(ctx,i['plan'],set())
        ctx.update('plan:'+i['plan'],active=None,status='frozen' if p['status']!='cancelled' else 'cancelled',
                   reason='RECOVERED_REPLAN')
    else:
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
    if p['active']:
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
    updated=ctx.update('plan:'+plan,request=request,revision=revision+1,cursor=0,steps=steps,
                      status='ready' if steps else 'completed',reason=None,stamp=clearance_stamp(ctx,session),
                      dependencies=dependencies(ctx,steps))
    return dict(updated,gates=[weighing.gate(ctx,s,plan,i+1) for i,s in enumerate(steps)])


def recover(ctx,fault,edge,location_version):
    f=ctx.get('fault:'+fault)
    require(f['status']=='recovery_ready' and f['location'] and f['location_version']==location_version,'RECOVERY_EVIDENCE')
    require(ctx.time>=max(f['reinstated_time'],f['observations'][-1]['time']),'STALE_TIME')
    i=ctx.get('instruction:'+f['instruction']); plan=i['plan']; p=ctx.get('plan:'+plan)
    require(i['status']=='sealed' and p['active']==f['instruction'],'RECOVERY_BLOCKED')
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
    return record_instruction(ctx,plan,p,s,ctx.id,grade,fault,location_version)
