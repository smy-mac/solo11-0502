"""Synthetic local training scenarios installed through public commands."""
from . import audit

LIMIT=[6000,2600,2600,4200]
CAR=[4300,1800,1500,1800]
BOARD=[4800,2200,200,600]
CAPACITY=[4600,1900,1700,2000]


def command(store,group,action,identifier,time,actor='operator',expected=None,**data):
    return store.execute(group,action,dict(id=identifier,actor=actor,time=time,expected=expected or {},data=data))


def graph(light=False):
    nodes={n:{'limit':LIMIT, 'level':1 if n in ('T','U','Q') else 0,
              'kind':'carrier' if n in ('U','L') else 'bay' if n=='H' else 'buffer' if n=='Q' else 'storage'}
           for n in 'TUQLRH'}
    for n in ('U','L'):
        nodes[n]['machine']='lift'
    nodes['R']['limit']=[6000,2600,2600,1000]
    links=[('U','Q','slide','east'),('T','U','slide','east'),('U','L','lift','down'),('L','H','slide','east'),
           ('H','L','slide','west'),('L','U','lift','up'),('U','T','slide','west'),('Q','U','slide','west'),
           ('L','R','slide','east'),('R','L','slide','west')]
    edges=[dict(id=a+b,src=a,dst=b,machine=m,direction=d,limit=LIMIT) for a,b,m,d in links]
    if light:
        edges[2]['limit']=[6000,2600,2600,2399]
    recovery=[dict(id='UL-safe',original='UL',src='inside:UL',dst='L',machine='lift',direction='down',limit=LIMIT)]
    return dict(nodes=nodes,edges=edges,recovery=recovery,source='训练拓扑')


def equipment(name):
    return dict(machine=name,model='合成-'+name,components={'drive':60,'brake':60},
                directions=['up','down'] if name=='lift' else ['east','west'],
                grades=[dict(id='empty',loaded=False,max_mass=1000),dict(id='loaded',loaded=True,max_mass=4200)])


def registration(board,pos,vehicle=None):
    return dict(source='合成车板',revision=1,opening=bool(vehicle),
                board=dict(id=board,position=pos,vehicle=vehicle,size=BOARD,capacity=CAPACITY),
                vehicle=dict(id=vehicle,size=CAR) if vehicle else None)


def arrival(record,receipt):
    data={k:record[k] for k in ('instruction','segment','generation','components')}
    return data | {k:record['step'][k] for k in ('board','src','dst','direction')} | {'receipt':receipt}


class Scenario:
    def __init__(self,store,prefix='sample'):
        self.store,self.prefix,self.time=store,prefix,0

    def call(self,group,action,actor='operator',status='accepted',expected=None,**data):
        self.time+=1
        result=command(self.store,group,action,f'{self.prefix}-{self.time}',self.time,actor,expected,**data)
        if result['status']!=status:
            raise AssertionError(result)
        return result

    def start(self,blocked=False,light=False):
        self.call('pallet','configure',**graph(light))
        for name in ('slide','lift'):
            self.call('machine','register',**equipment(name))
        for board,pos,vehicle in (('A','T','VA'),('B','U','VB')):
            self.call('pallet','register',**registration(board,pos,vehicle))
        if blocked:
            self.call('pallet','register',**registration('C','Q','VC'))
        self.call('bay','open-session',session='S',kind='retrieve',vehicle='VA',board='A',requester='owner',attendant='duty')
        return dict(session='S',kind='retrieve',vehicle='VA',target='H',config_version=1)

    def door(self,side,state,purpose=None,**extra):
        return self.call('bay','door',session='S',side=side,state=state,purpose=purpose,**extra)

    def clear(self,opening=1):
        event=self.call('bay','exit',actor='porter',session='S',opening=opening)
        self.call('bay','witness',actor='observer',session='S',opening=opening,
                  exit_id=event['data']['exit']['evidence'])
        self.door('outer','closed')
        self.door('outer','locked')

    def prepare(self):
        self.door('outer','closed')
        self.door('outer','open','prepare')

    def issue(self,segment,revision=1,**extra):
        return self.call('pallet','issue',plan='P',segment=segment,revision=revision,**extra).get('data')

    def arrive(self,record,**overrides):
        return self.call('pallet','arrive',**(arrival(record,'arrival:'+record['instruction'])|overrides))

    def finish(self,segment,revision=1):
        self.door('inner','closed')
        self.door('inner','open')
        self.arrive(self.issue(segment,revision))
        self.door('inner','closed')
        self.door('inner','locked')
        self.call('bay','release',session='S')
        self.door('outer','closed')
        self.door('outer','open','collect')
        self.call('bay','collect',session='S',vehicle='VB',board='A',recipient='owner',receipt='pickup-wrong',status='rejected')
        self.call('bay','collect',session='S',vehicle='VA',board='A',recipient='owner',receipt='pickup-VA')


def demo(store):
    s=Scenario(store,'demo')
    route=s.start()
    s.prepare()
    s.call('pallet','reserve',plan='P',**route)
    s.issue(1,status='rejected')
    s.clear()
    for n in (1,2,3):
        s.arrive(s.issue(n))
    s.finish(4)
    return audit.reconcile(store)


def independent(store,group,name):
    failure=name=='failure'
    s=Scenario(store,f'{group}-{name}')
    if group=='pallet':
        s.call(group,'configure',**graph())
        entry=registration('A','T','VA')
        if failure:
            entry['vehicle']['size']=[4300,1800,1500,2001]
        verdict=s.call(group,'register',status='rejected' if failure else 'accepted',**entry)
    elif group=='bay':
        s.call(group,'open-session',session='S',kind='retrieve',vehicle='VA',board='A',requester='owner',attendant='duty')
        s.prepare()
        if failure:
            verdict=s.door('inner','closed',status='rejected')
        else:
            s.clear()
            s.prepare()
            verdict={'status':'accepted','reason':'OK'}
    else:
        s.call(group,'register',**equipment('lift'))
        if failure:
            s.call(group,'fault',machine='lift',fault='F',direction='down',grade='loaded',generation=1,
                   components={'drive':1,'brake':1},description='合成停机')
            s.call(group,'work-order',order='W',machine='lift',direction='down',grade='loaded',fault='F')
            s.call(group,'repair',order='W',component='drive',replacement=True,report='合成换件')
            s.call(group,'trial',order='W',trial='self',direction='down',grade='loaded',passed=True,
                   method='bench',report='自验',status='rejected')
            s.call(group,'trial',actor='tester',order='W',trial='empty',direction='down',grade='empty',passed=True,
                   method='bench',report='空载')
            verdict=s.call(group,'reinstate',order='W',trial='empty',status='rejected')
        else:
            s.call(group,'start-test',machine='lift',test='N',direction='down',grade='empty')
            verdict=s.call(group,'complete-test',test='N',receipt='trial-N')
    return audit.show(store,group) | {'fixture':name,'verdict':verdict}
