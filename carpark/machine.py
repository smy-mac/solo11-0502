"""Configuration, component cycles, fault evidence and scoped reinstatement."""
from .store import require

ACTIONS = {'register','start-test','complete-test','fault','work-order','repair','trial','reinstate','locate',
           'spare-register','spare-claim','spare-release','spare-install','spare-remove','cancel-order'}


def register(ctx,machine,model,components,directions,grades,rotating=None):
    require(model and components and directions and grades,'INVALID_MACHINE')
    require(len(set(components))==len(components) and len(set(directions))==len(directions),'INVALID_MACHINE')
    rotating=rotating or []
    require(isinstance(rotating,list) and len(set(rotating))==len(rotating) and
            all(isinstance(r,str) and r in components for r in rotating),'INVALID_MACHINE')
    covered=set()
    for g in grades:
        require(type(g['loaded']) is bool and type(g['max_mass']) is int and g['max_mass']>0 and g['id'] not in covered,
                'INVALID_GRADE')
        covered.add(g['id'])
    ctx.create('machine:'+machine,model=model,components=sorted(components),directions=sorted(directions),
               grades=grades,generation=1,active=None,stopped=ctx.id,qualification=1)
    for part,limit in components.items():
        require(type(limit) is int and limit>0,'INVALID_THRESHOLD')
        extra={'rotating':True,'installed':None} if part in rotating else {}
        ctx.create('component:'+machine+'/'+part, generation=1,revision=0,threshold=limit,cycles={},lifetime={},
                   history=[],**extra)
    return {'machine':machine}


def component_keys(machine,m):
    return ['component:'+machine+'/'+p for p in m['components']]


def generations(ctx,machine):
    m=ctx.get('machine:'+machine)
    return {'generation':m['generation'],'components':{k.split('/')[-1]:ctx.get(k)['generation']
                                                       for k in component_keys(machine,m)}}


def scope(ctx, machine, direction, grade):
    m=ctx.get('machine:'+machine)
    require(direction in m['directions'] and any(g['id']==grade for g in m['grades']),'INVALID_SCOPE')
    return direction+'|'+grade


def classify(ctx,step):
    m=ctx.get('machine:'+step['machine'])
    eligible=[g for g in m['grades'] if g['loaded']==bool(step['vehicle']) and step['combined'][3]<=g['max_mass']]
    require(bool(eligible),'MACHINE_LOAD_LIMIT')
    return min(eligible,key=lambda g:(g['max_mass'],g['id']))['id']


def faults(ctx,machine):
    return {k:f for k,f in ctx.group('fault').items() if f['machine']==machine and f['status']!='closed'}


def qualify(ctx,machine,direction,grade,recovery=None):
    m=ctx.get('machine:'+machine); key=scope(ctx,machine,direction,grade)
    for f_id,f in faults(ctx,machine).items():
        if f['scope']==key or f['instruction']:
            require(recovery==f_id and f['status']=='recovery_ready' and f['scope']==key,
                    'MACHINE_FAULT',f_id)
    require(not any(o['machine']==machine and o['scope']==key and o['status']=='trial_pending'
                    for o in ctx.group('order').values()),'TRIAL_REQUIRED',key)
    for part in component_keys(machine,m):
        c=ctx.get(part)
        if c.get('rotating'):
            serial=c['installed']
            require(serial is not None,'COMPONENT_VACANT',part)
            s=ctx.get('spare:'+serial)
            require(s['cycles'].get(key,0)<s['threshold'],'CYCLE_THRESHOLD',part)
        else:
            require(c['cycles'].get(key,0)<c['threshold'],'CYCLE_THRESHOLD',part)
    require(not m['active'] or recovery is not None,'MACHINE_MOVING',machine)


def cycle(ctx,machine,direction,grade,receipt):
    m=ctx.get('machine:'+machine); key=scope(ctx,machine,direction,grade)
    spares={p.split('/')[-1]:ctx.get(p)['installed'] for p in component_keys(machine,m)
            if ctx.get(p).get('rotating')}
    ctx.create('cycle:'+receipt,**ctx.evidence(machine=machine,direction=direction,grade=grade,
                                                generations=generations(ctx,machine),spares=spares))
    for part in component_keys(machine,m):
        c=ctx.get(part)
        if c.get('rotating'):
            serial=c['installed']
            s=ctx.get('spare:'+serial)
            count=s['cycles'].get(key,0)+1
            ctx.update('spare:'+serial,cycles=s['cycles'] | {key:count},
                       usage=s['usage']+[ctx.evidence(machine=machine,scope=key,receipt=receipt,count=count)])
        else:
            ctx.update(part,cycles=c['cycles'] | {key:c['cycles'].get(key,0)+1},
                       lifetime=c['lifetime'] | {key:c['lifetime'].get(key,0)+1})
    ctx.update('machine:'+machine,active=None,stopped=receipt)


def start_test(ctx,machine,test,direction,grade):
    from . import pallet
    m=ctx.get('machine:'+machine)
    require(any(g['id']==grade and not g['loaded'] for g in m['grades']),'TEST_REQUIRES_EMPTY')
    carriers={k for k,n in ctx.group('node').items() if n.get('machine')==machine}
    require(not (carriers & pallet.unknown(ctx)) and all(pallet.occupant(ctx,k) is None for k in carriers),
            'MACHINE_OCCUPIED')
    require('lock:machine:'+machine not in ctx.items,'RESOURCE_COMMITTED')
    qualify(ctx,machine,direction,grade)
    ctx.create('test:'+test,**ctx.evidence(machine=machine,direction=direction,grade=grade,
                                         status='running',generations=generations(ctx,machine)))
    return ctx.update('machine:'+machine,active='test:'+test,stopped=None)


def complete_test(ctx,test,receipt):
    t=ctx.get('test:'+test); m=t['machine']
    require(isinstance(receipt,str) and receipt.strip(),'INVALID_RECEIPT')
    require(t['status']=='running' and t['generations']==generations(ctx,m) and
            ctx.get('machine:'+m)['active']=='test:'+test and ctx.time>=t['time'],'TEST_NOT_RUNNING')
    cycle(ctx,m,t['direction'],t['grade'],receipt)
    return ctx.update('test:'+test,status='completed',receipt=receipt)


def invalidate(ctx,machine,reason):
    for pid,p in ctx.group('plan').items():
        if p['status'] in ('ready','frozen') and any(s['machine']==machine for s in p['steps'][p['cursor']:]):
            ctx.update('plan:'+pid,status='frozen',reason=reason)


def fault(ctx,machine,fault,direction,grade,generation,components,description):
    m=ctx.get('machine:'+machine); key=scope(ctx,machine,direction,grade)
    require(generations(ctx,machine)==dict(generation=generation,components=components),'STALE_GENERATION')
    require(not any(f['scope']==key for f in faults(ctx,machine).values()),'FAULT_ALREADY_OPEN')
    active=m['active']; pos=None; sealed=None
    if active and active.startswith('instruction:'):
        i=ctx.get(active)
        if (direction,grade)==(i['step']['direction'],i['grade']):
            require(ctx.time>=i['time'],'STALE_TIME')
            require(not i.get('fault'),'RECOVERY_ALREADY_ACTIVE')
            ctx.update(active,status='sealed',sealed_by=fault)
            pos=i['step']['src']; sealed=active.split(':',1)[1]
            ctx.create('interruption:'+sealed,**ctx.evidence(fault=fault,last_trusted=pos,position='unknown'))
    elif active and active.startswith('test:'):
        t=ctx.get(active)
        if (direction,grade)==(t['direction'],t['grade']):
            require(ctx.time>=t['time'],'STALE_TIME')
            ctx.update(active,status='interrupted',fault=fault)
            ctx.update('machine:'+machine,active=None,stopped=ctx.id)
    invalidate(ctx,machine,'MACHINE_FAULT')
    return ctx.create('fault:'+fault,**ctx.evidence(machine=machine,scope=key,direction=direction,grade=grade,
                      description=description,instruction=sealed,last_trusted=pos,status='pending',
                      round=1,observations=[],location=None,location_version=0,owner=ctx.actor,
                      generations=generations(ctx,machine)))


def work_order(ctx,order,machine,direction,grade,fault=None):
    m=ctx.get('machine:'+machine); key=scope(ctx,machine,direction,grade)
    if fault:
        f=ctx.get('fault:'+fault)
        require((f['machine'],f['scope'],f['status'])==(machine,key,'pending') and ctx.time>=f['time'],'FAULT_SCOPE')
        ctx.update('fault:'+fault,status='repair',owner=ctx.actor,order=order)
    else:
        def due(part):
            c=ctx.get(part)
            if not c.get('rotating'):
                return c['cycles'].get(key,0)>=c['threshold']
            if c['installed'] is None:
                return True
            s=ctx.get('spare:'+c['installed'])
            return s['cycles'].get(key,0)>=s['threshold']
        require(not m['active'] and any(due(p) for p in component_keys(machine,m)),'WORK_ORDER_NOT_DUE')
    return ctx.create('order:'+order,**ctx.evidence(machine=machine,direction=direction,grade=grade,
                      scope=key,fault=fault,status='open',spare=None,generations=generations(ctx,machine)))


def repair(ctx,order,component,replacement,report,reset=False):
    o=ctx.get('order:'+order); machine=o['machine']; m=ctx.get('machine:'+machine)
    require(o['status']=='open' and ctx.time>=o['time'] and report and type(replacement) is bool and
            type(reset) is bool and o['generations']==generations(ctx,machine),'REPAIR_BLOCKED')
    f=ctx.get('fault:'+o['fault']) if o['fault'] else None
    require(m['active'] is None or f and f['instruction'] and m['active']=='instruction:'+f['instruction'],
            'MACHINE_MOVING')
    key='component:'+machine+'/'+component
    c=ctx.get(key)
    require(not c.get('rotating'),'SERIAL_REQUIRED',key)
    count=c['cycles'].get(o['scope'],0)
    require(count<c['threshold'] or reset,'COUNTER_RESET_REQUIRED')
    history=c['history']+([ctx.evidence(scope=o['scope'],count=count,order=order,report=report)] if reset else [])
    ctx.update(key,generation=c['generation']+int(replacement),revision=c['revision']+1,history=history,
               cycles=c['cycles'] | ({o['scope']:0} if reset else {}))
    ctx.update('machine:'+machine,generation=m['generation']+int(replacement),qualification=m['qualification']+1)
    invalidate(ctx,machine,'REPAIR_REVISION')
    if f:
        ctx.update('fault:'+o['fault'],status='trial_pending',owner=ctx.actor,round=f['round']+1,
                   observations=[],location=None,location_version=f['location_version']+1,location_since=ctx.time,
                   location_conflict=False)
    return ctx.update('order:'+order,status='trial_pending',repair=ctx.evidence(component=component,report=report,
                         revision=c['revision']+1,generations=generations(ctx,machine)))


def trial(ctx,order,trial,direction,grade,passed,method,report):
    o=ctx.get('order:'+order); scope(ctx,o['machine'],direction,grade)
    require(o['status']=='trial_pending','TRIAL_BLOCKED')
    r=o['repair']; key='component:'+o['machine']+'/'+r['component']
    require(ctx.actor!=r['actor'],'SELF_INSPECTION')
    require(ctx.time>r['time'] and generations(ctx,o['machine'])==r['generations'] and
            ctx.get(key)['revision']==r['revision'],'STALE_REPAIR')
    require(type(passed) is bool and method in ('bench','isolated') and report,'INVALID_TRIAL')
    return ctx.create('trial:'+trial,**ctx.evidence(order=order,direction=direction,grade=grade,
                      passed=passed,method=method,report=report,repair=r['evidence'],generations=r['generations']))


def reinstate(ctx,order,trial):
    o,t=ctx.get('order:'+order),ctx.get('trial:'+trial)
    require(o['status']=='trial_pending' and t['order']==order and t['passed'] and
            (t['direction'],t['grade'])==(o['direction'],o['grade']),'TRIAL_SCOPE')
    r=o['repair']; c=ctx.get('component:'+o['machine']+'/'+r['component'])
    require(t['repair']==r['evidence'] and t['generations']==generations(ctx,o['machine']) and
            c['revision']==r['revision'] and ctx.time>t['time'],'STALE_TRIAL')
    m=ctx.get('machine:'+o['machine'])
    ctx.update('machine:'+o['machine'],qualification=m['qualification']+1)
    status='closed'
    if o['fault']:
        f=ctx.get('fault:'+o['fault'])
        status='recovery_ready' if f['instruction'] else 'closed'
        ctx.update('fault:'+o['fault'],status=status,owner=ctx.actor,trial=trial,reinstated=ctx.id,reinstated_time=ctx.time)
    return ctx.update('order:'+order,status=status,trial=trial)


def locate(ctx,fault,instruction,round,candidate=None,source=None,restart=False):
    f=ctx.get('fault:'+fault)
    require(f['instruction']==instruction and instruction and f['status'] not in ('closed','recovering') and
            f['round']==round,'LOCATION_ROUND')
    i=ctx.get('instruction:'+instruction); s=i['step']
    require(ctx.time>=f.get('location_since',f['time']) and
            all(ctx.time>=e['time'] for e in f['observations']),'STALE_TIME')
    if restart:
        return ctx.update('fault:'+fault,round=round+1,observations=[],location=None,
                          location_version=f['location_version']+1,location_since=ctx.time,location_conflict=False)
    require(candidate is not None and candidate in (s['src'],s['dst'],s.get('carrier'),'inside:'+s['id']) and source,
            'INVALID_LOCATION')
    evidence=f['observations']
    require(len(evidence)<2 and all(e['source']!=source and e['actor']!=ctx.actor for e in evidence),
            'LOCATION_NOT_INDEPENDENT')
    evidence=evidence+[ctx.evidence(candidate=candidate,source=source)]
    match=len(evidence)==2 and evidence[0]['candidate']==candidate
    return ctx.update('fault:'+fault,observations=evidence,location=candidate if match else None,
                      location_version=f['location_version']+1,location_conflict=len(evidence)==2 and not match)


def spare_register(ctx,spare,component,direction,grade,threshold,cycles,source):
    require(all(isinstance(v,str) and v.strip() for v in (spare,component,direction,grade,source)),'INVALID_SPARE')
    require(type(threshold) is int and threshold>0 and type(cycles) is int and 0<=cycles<threshold,'INVALID_SPARE')
    key=direction+'|'+grade
    ctx.create('spare:'+spare,component=component,direction=direction,grade=grade,scope=key,threshold=threshold,
               cycles={key:cycles} if cycles else {},status='stock',machine=None,order=None,
               history=[ctx.evidence(kind='registered',count=cycles,source=source)],
               usage=[ctx.evidence(kind='opening',scope=key,count=cycles,source=source)] if cycles else [])
    return {'spare':spare,'status':'stock','scope':key}


def adaptable(ctx,machine,scope,spare):
    key='component:'+machine+'/'+spare['component']
    if key not in ctx.items or not ctx.items[key].get('rotating') or spare['scope']!=scope:
        return 'SPARE_INCOMPATIBLE'
    if spare['cycles'].get(scope,0)>=spare['threshold']:
        return 'SPARE_NO_MARGIN'
    return None


def spare_claim(ctx,order,spare):
    o=ctx.get('order:'+order)
    require(o['status']=='open','ORDER_NOT_OPEN',o['status'])
    require(o['spare'] is None,'ORDER_HAS_SPARE',o['spare'])
    s=ctx.get('spare:'+spare)
    require(s['status']=='stock','SPARE_UNAVAILABLE',s['status'])
    reason=adaptable(ctx,o['machine'],o['scope'],s)
    require(reason is None,reason,spare)
    ctx.update('spare:'+spare,status='sealed',order=order,
               history=s['history']+[ctx.evidence(kind='sealed',order=order)])
    ctx.update('order:'+order,spare=spare)
    return {'order':order,'spare':spare,'status':'sealed'}


def spare_release(ctx,order):
    o=ctx.get('order:'+order)
    serial=o['spare']
    require(serial is not None,'SPARE_NOT_SEALED',order)
    s=ctx.get('spare:'+serial)
    require(s['status']=='sealed' and s['order']==order,'SPARE_NOT_SEALED',serial)
    ctx.update('spare:'+serial,status='stock',order=None,
               history=s['history']+[ctx.evidence(kind='released',order=order)])
    ctx.update('order:'+order,spare=None)
    return {'order':order,'spare':serial,'status':'stock'}


def cancel_order(ctx,order):
    o=ctx.get('order:'+order)
    require(o['status']=='open' and not o['fault'],'ORDER_NOT_CANCELLABLE',o['status'])
    if o['spare']:
        s=ctx.get('spare:'+o['spare'])
        ctx.update('spare:'+o['spare'],status='stock',order=None,
                   history=s['history']+[ctx.evidence(kind='released',order=order)])
    return ctx.update('order:'+order,status='cancelled',spare=None)


def spare_install(ctx,order,component,report):
    o=ctx.get('order:'+order); machine=o['machine']; m=ctx.get('machine:'+machine)
    require(o['status']=='open' and ctx.time>=o['time'] and isinstance(report,str) and report.strip() and
            o['generations']==generations(ctx,machine),'REPAIR_BLOCKED')
    require(m['active'] is None,'MACHINE_MOVING',machine)
    serial=o['spare']
    require(serial is not None,'SPARE_NOT_SEALED',order)
    s=ctx.get('spare:'+serial)
    require(s['status']=='sealed' and s['order']==order,'SPARE_OWNERSHIP',serial)
    require(s['component']==component,'SPARE_INCOMPATIBLE',component)
    key='component:'+machine+'/'+component
    c=ctx.get(key)
    require(c.get('rotating'),'SPARE_INCOMPATIBLE',key)
    require(c['installed'] is None,'SLOT_OCCUPIED',key)
    ctx.update(key,generation=c['generation']+1,revision=c['revision']+1,installed=serial)
    ctx.update('spare:'+serial,status='installed',machine=machine,order=None,
               history=s['history']+[ctx.evidence(kind='installed',machine=machine,order=order)])
    ctx.update('machine:'+machine,generation=m['generation']+1,qualification=m['qualification']+1)
    invalidate(ctx,machine,'REPAIR_REVISION')
    if o['fault']:
        f=ctx.get('fault:'+o['fault'])
        ctx.update('fault:'+o['fault'],status='trial_pending',owner=ctx.actor,round=f['round']+1,
                   observations=[],location=None,location_version=f['location_version']+1,
                   location_since=ctx.time,location_conflict=False)
    return ctx.update('order:'+order,status='trial_pending',
                      repair=ctx.evidence(component=component,report=report,serial=serial,
                                          revision=c['revision']+1,generations=generations(ctx,machine)))


def spare_remove(ctx,machine,component,report):
    m=ctx.get('machine:'+machine)
    require(m['active'] is None,'MACHINE_MOVING',machine)
    require(isinstance(report,str) and report.strip(),'INVALID_REPORT')
    key='component:'+machine+'/'+component
    c=ctx.get(key)
    require(c.get('rotating'),'SPARE_INCOMPATIBLE',key)
    serial=c['installed']
    require(serial is not None,'SLOT_VACANT',key)
    s=ctx.get('spare:'+serial)
    require(s['status']=='installed' and s['machine']==machine,'SPARE_OWNERSHIP',serial)
    ctx.update(key,revision=c['revision']+1,installed=None)
    ctx.update('spare:'+serial,status='stock',machine=None,
               history=s['history']+[ctx.evidence(kind='removed',machine=machine,report=report)])
    ctx.update('machine:'+machine,generation=m['generation']+1)
    invalidate(ctx,machine,'REPAIR_REVISION')
    return {'spare':serial,'machine':machine,'component':component,'status':'stock'}
