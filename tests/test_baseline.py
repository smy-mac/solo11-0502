import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from carpark import audit, bay, dispatch, fixtures, machine, pallet, routing, store


class Baseline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root=Path(__file__).resolve().parents[1]
        for module in (audit,bay,dispatch,fixtures,machine,pallet,routing,store):
            print(module.__file__, flush=True)
            if Path(module.__file__).resolve().parent != root/'carpark':
                raise AssertionError(module.__file__)

    def database(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path=Path(directory.name)/'ledger.sqlite'
        db=store.Store(path)
        self.addCleanup(db.db.close)
        db.init()
        return path, db

    def assert_delivered(self,db):
        state=audit.show(db)['entities']
        self.assertEqual(state['vehicle:VA']['position'],'outside')
        self.assertEqual(state['vehicle:VB']['position'],'Q')
        self.assertEqual((state['pallet:A']['position'],state['pallet:A']['vehicle']),('H',None))
        self.assertTrue(all(not m['active'] for k,m in state.items() if k.startswith('machine:')))
        self.assertEqual(state['bay:H']['inner'],'locked')
        self.assertTrue(audit.reconcile(db)['ok'])

    def prepared(self,db):
        s=fixtures.Scenario(db); route=s.start(); s.prepare()
        plan=s.call('pallet','reserve',plan='P',**route)['data']
        self.assertEqual([(x['board'],x['dst']) for x in plan['steps']],[('B','Q'),('A','U'),('A','L'),('A','H')])
        self.assertEqual(s.call('pallet','issue',plan='P',revision=1,segment=1,status='rejected')['reason'],'CLEARANCE_REQUIRED')
        self.assertEqual(db.state()['pallet:B']['position'],'U')
        s.clear()
        return s

    def test_retrieval_wrong_order_and_receipt_idempotence(self):
        _,db=self.database(); s=self.prepared(db)
        self.assertEqual(s.call('pallet','issue',plan='P',revision=1,segment=2,status='rejected')['reason'],'SEGMENT_ORDER')
        first=s.issue(1)
        s.arrive(first,direction='west',status='rejected')
        s.arrive(first,generation=0,status='rejected')
        seq=s.arrive(first)['seq']
        self.assertEqual(s.arrive(first)['seq'],seq)
        s.arrive(first,receipt='another',status='rejected')
        self.assertEqual(db.state()['component:slide/drive']['cycles'],{'east|loaded':1})
        self.assertEqual(audit.show(db,'pallet',seq-1)['entities']['vehicle:VB']['position'],'unknown')
        self.assertTrue(audit.reconcile(db,seq-1)['ok'])
        for n in (2,3):
            s.arrive(s.issue(n))
        s.finish(4)
        self.assert_delivered(db)

    def test_route_rejections_and_mass_boundary(self):
        for blocked,light,reason in ((True,False,'OCCUPIED'),(False,True,'EDGE_LIMIT')):
            with self.subTest(blocked=blocked,light=light):
                _,db=self.database(); s=fixtures.Scenario(db); route=s.start(blocked,light)
                result=s.call('pallet','route',status='rejected',**route)
                self.assertEqual(result['reason'],'UNREACHABLE')
                self.assertIn(reason,{r['reason'] for r in result['detail']})
                self.assertIsNone(db.db.execute("SELECT pallet FROM occupancy WHERE node='node:H'").fetchone())
        _,db=self.database(); s=fixtures.Scenario(db)
        g=fixtures.graph();g['edges'][2]['limit']=[4800,2200,1700,2400]
        s.call('pallet','configure',**g)
        entry=fixtures.registration('A','U','VA');entry['board']['capacity']=fixtures.CAR
        s.call('pallet','register',**entry)
        s.call('bay','open-session',session='S',kind='retrieve',vehicle='VA',board='A',requester='owner',attendant='duty')
        route=s.call('pallet','route',kind='retrieve',vehicle='VA',target='H',session='S',config_version=1)
        self.assertEqual(route['data']['steps'][0]['combined'],[4800,2200,1700,2400])

    def test_independent_fixtures(self):
        for group in ('pallet','bay','machine'):
            for name in ('normal','failure'):
                with self.subTest(group=group,name=name):
                    _,db=self.database(); result=fixtures.independent(db,group,name)
                    self.assertEqual(result['verdict']['status'],'accepted' if name=='normal' else 'rejected')
                    self.assertTrue(result['entities'])
                    if group=='machine' and name=='failure':
                        self.assertEqual(result['entities']['fault:F']['status'],'trial_pending')
                    if group=='bay':
                        self.assertEqual(result['entities']['bay:H']['outer'],'open')
                        self.assertEqual(result['entities']['bay:H']['inner'],'locked')
                    self.assertTrue(audit.reconcile(db)['ok'])

    def test_door_reopen_freezes_only_future_steps(self):
        _,db=self.database(); s=self.prepared(db)
        s.arrive(s.issue(1)); old=db.state()['session:S']['exit']['evidence']; s.prepare()
        self.assertEqual(db.state()['bay:H']['opening'],2)
        self.assertEqual(db.state()['plan:P']['status'],'frozen')
        self.assertEqual(db.state()['pallet:B']['position'],'Q')
        self.assertEqual(db.state()['pallet:A']['position'],'T')
        s.call('bay','witness',session='S',opening=1,exit_id=old,status='rejected')
        s.issue(2,status='rejected'); s.clear(2)
        new=s.call('pallet','resume',plan='P',revision=1)['data']
        self.assertEqual([x['board'] for x in new['steps']],['A','A','A'])
        s.issue(2,status='rejected')
        for n in (1,2):
            s.arrive(s.issue(n,2))
        s.finish(3,2); self.assert_delivered(db)
        self.assertFalse(any(k.startswith('fault:') for k in db.state()))

    def test_incident_during_motion_preserves_arrival(self):
        _,db=self.database(); s=self.prepared(db); flight=s.issue(1)
        s.call('bay','incident',session='S',side='outer',state='open',observation='异常实开')
        self.assertEqual(db.state()['pallet:B']['unknown']['coverage'],['Q','U'])
        self.assertEqual(db.state()['plan:P']['status'],'frozen')
        s.arrive(flight)
        s.call('bay','incident',session='S',side='outer',state='open',observation='现位复核',verify=True,inner='locked',outer='open')
        s.clear(2); s.call('pallet','resume',plan='P',revision=1)
        for n in (1,2):
            s.arrive(s.issue(n,2))
        s.finish(3,2); self.assert_delivered(db)

    def test_fault_conflicting_and_first_round_paths(self):
        for conflict in (False,True):
            with self.subTest(conflict=conflict):
                _,db=self.database(); s=self.prepared(db)
                for n in (1,2):
                    s.arrive(s.issue(n))
                old=s.issue(3)
                s.call('machine','fault',machine='lift',fault='F',direction='down',grade='loaded',
                       generation=old['generation'],components=old['components'],description='训练停机')
                s.arrive(old,status='rejected')
                s.call('pallet','resume',plan='P',revision=1,status='rejected')
                s.call('machine','work-order',order='W',machine='lift',direction='down',grade='loaded',fault='F')
                if conflict:
                    s.call('pallet','cancel',plan='P')
                    s.call('machine','locate',actor='spotter1',fault='F',instruction=old['instruction'],round=1,candidate='U',source='display')
                    s.call('machine','locate',actor='spotter2',fault='F',instruction=old['instruction'],round=1,candidate='L',source='survey')
                    self.assertTrue(db.state()['fault:F']['location_conflict'])
                s.call('machine','repair',order='W',component='brake',replacement=conflict,report='训练维修')
                if conflict:
                    s.call('machine','locate',actor='spotter1',fault='F',instruction=old['instruction'],round=1,candidate='U',source='display',status='rejected')
                round=db.state()['fault:F']['round']
                for index,source in enumerate(('display','survey')):
                    s.call('machine','locate',actor=f'spotter{index}',fault='F',instruction=old['instruction'],round=round,candidate='inside:UL',source=source)
                loc=db.state()['fault:F']['location_version']
                common=dict(order='W',passed=True,method='bench',report='训练台架')
                s.call('machine','trial',trial='self',direction='down',grade='loaded',status='rejected',**common)
                for direction,grade in [('down','empty'),('up','loaded')]:
                    tr=direction+grade
                    s.call('machine','trial',actor='tester',trial=tr,direction=direction,grade=grade,**common)
                    s.call('machine','reinstate',order='W',trial=tr,status='rejected')
                self.assertEqual(db.state()['pallet:A']['position'],None)
                self.assertEqual(db.state()['pallet:A']['unknown']['coverage'],['L','U'])
                self.assertEqual(db.state()['bay:H']['outer'],'locked')
                self.assertEqual(db.state()['lock:machine:lift']['plan'],'P')
                s.call('pallet','recover',fault='F',edge='UL-safe',location_version=loc,status='rejected')
                s.call('machine','trial',actor='tester',trial='proper',direction='down',grade='loaded',**common)
                s.call('machine','reinstate',order='W',trial='proper')
                recovery=s.call('pallet','recover',fault='F',edge='UL-safe',location_version=loc)['data']
                if conflict:
                    self.assertGreater(recovery['generation'],old['generation'])
                    s.arrive(recovery,generation=old['generation'],status='rejected')
                s.arrive(recovery)
                s.arrive(old,status='rejected')
                state=audit.show(db)['entities']
                self.assertEqual(state['vehicle:VA']['position'],'L')
                self.assertEqual(state['fault:F']['status'],'closed')
                self.assertFalse(state['machine:lift']['active'])
                self.assertNotIn('lock:machine:lift',state)
                if conflict:
                    s.call('pallet','reserve',plan='P2',**state['plan:P']['request'])
                    s.door('inner','closed'); s.door('inner','open')
                    landing=s.call('pallet','issue',plan='P2',segment=1,revision=1)['data']
                    s.arrive(landing)
                    s.door('inner','closed'); s.door('inner','locked')
                    s.call('bay','release',session='S'); s.door('outer','closed'); s.door('outer','open','collect')
                    s.call('bay','collect',session='S',vehicle='VA',board='A',recipient='owner',receipt='recovery-pickup')
                else:
                    s.call('pallet','resume',plan='P',revision=1)
                    s.issue(3,status='rejected')
                    s.finish(1,2)
                self.assert_delivered(db)

    def test_storage_failure_rolls_back_entire_arrival(self):
        path,db=self.database(); s=self.prepared(db); issued=s.issue(1)
        def fail(point):
            self.assertEqual(point,'after_position_before_cycle')
            row=db.db.execute("SELECT data FROM entity WHERE key='pallet:B'").fetchone()[0]
            self.assertIn('"position":"Q"',row)
            raise sqlite3.OperationalError('synthetic storage failure')
        db.failpoint=fail
        req=dict(id='retry-arrival',actor='receiver',time=s.time+1,expected={},data=fixtures.arrival(issued,'retry-receipt'))
        with self.assertRaises(sqlite3.OperationalError):
            db.execute('pallet','arrive',req)
        reopened=store.Store(path); self.addCleanup(reopened.db.close)
        self.assertIsNone(reopened.state()['pallet:B']['position'])
        self.assertEqual(reopened.state()['component:slide/drive']['cycles'],{})
        self.assertEqual(reopened.execute('pallet','arrive',req)['status'],'accepted')
        self.assertEqual(reopened.execute('pallet','arrive',req|{'actor':'other'})['reason'],'COMMAND_ID_CONFLICT')
        self.assertTrue(audit.reconcile(reopened)['ok'])

    def test_two_connections_compete_for_machine_and_position(self):
        path,db=self.database(); s=fixtures.Scenario(db); route=s.start(); s.prepare(); s.clear()
        gate=threading.Barrier(2); results=[]
        def contender(plan):
            conn=store.Store(path)
            try:
                gate.wait(timeout=5)
                results.append(fixtures.command(conn,'pallet','reserve',plan,s.time+1,plan=plan,**route))
            finally:
                conn.db.close()
        workers=[threading.Thread(target=contender,args=(p,)) for p in ('P1','P2')]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(5)
        self.assertEqual(sorted(r['status'] for r in results),['accepted','rejected'])
        winner=next(r['data'] for r in results if r['status']=='accepted')
        self.assertEqual(len(winner['steps']),4)
        for resource in ('machine:lift','node:U'):
            rows=db.db.execute('SELECT plan FROM commitment WHERE resource=?',(resource,)).fetchall()
            self.assertEqual(len(rows),1)
        contender_db=store.Store(path); self.addCleanup(contender_db.db.close)
        db.db.execute('BEGIN IMMEDIATE')
        try:
            args=dict(plan='LOCKED',**route)
            busy=fixtures.command(contender_db,'pallet','reserve','busy',s.time+2,**args)
            self.assertEqual(busy['status'],'retry')
        finally:
            db.db.rollback()
        self.assertEqual(fixtures.command(contender_db,'pallet','reserve','busy',s.time+2,**args)['status'],'rejected')

    def test_store_load_capacity_versions_and_custody(self):
        _,db=self.database(); s=fixtures.Scenario(db)
        s.call('pallet','configure',**fixtures.graph())
        for name in ('slide','lift'):
            s.call('machine','register',**fixtures.equipment(name))
        s.call('pallet','register',**fixtures.registration('A','H'))
        s.call('pallet','register',source='训练',revision=1,vehicle={'id':'VA','size':fixtures.CAR})
        s.call('bay','open-session',session='S',kind='store',vehicle='VA',board='A',requester='owner',attendant='duty')
        s.door('outer','closed'); s.door('outer','open')
        entry=dict(session='S',board='A',vehicle='VA',receipt='load-VA')
        s.call('pallet','load',status='rejected',expected={'vehicle:VA':0,'pallet:A':1},**entry)
        self.assertEqual(audit.show(db,'pallet')['entities']['vehicle:VA']['position'],'outside')
        s.call('pallet','load',expected={'vehicle:VA':1,'pallet:A':1},**entry)
        s.clear()
        s.call('pallet','reserve',plan='P',kind='store',vehicle='VA',target='T',session='S',config_version=1)
        s.door('inner','closed');s.door('inner','open')
        s.arrive(s.issue(1))
        s.door('inner','closed');s.door('inner','locked')
        for n in (2,3):
            s.arrive(s.issue(n))
        s.call('bay','close-session',session='S')
        self.assertEqual(audit.show(db)['entities']['vehicle:VA']['position'],'T')
        self.assertIsNone(db.state()['bay:H']['session'])

    def test_threshold_maintenance_retains_lifetime(self):
        _,db=self.database();s=fixtures.Scenario(db)
        s.call('machine','register',**(fixtures.equipment('lift')|{'components':{'brake':1}}))
        scope=dict(machine='lift',direction='down',grade='empty')
        s.call('machine','start-test',test='N',**scope)
        s.call('machine','complete-test',test='N',receipt='completed-N')
        result=s.call('machine','start-test',test='M',status='rejected',**scope)
        self.assertEqual(result['reason'],'CYCLE_THRESHOLD')
        s.call('machine','work-order',order='W',**scope)
        s.call('machine','repair',order='W',component='brake',replacement=False,report='训练依据',status='rejected')
        s.call('machine','repair',order='W',component='brake',replacement=False,report='训练依据',reset=True)
        self.assertEqual(s.call('machine','start-test',test='M',status='rejected',**scope)['reason'],'TRIAL_REQUIRED')
        s.call('machine','trial',actor='observer',order='W',trial='TR',direction='down',grade='empty',passed=True,method='bench',report='训练试验')
        s.call('machine','reinstate',order='W',trial='TR')
        s.call('machine','start-test',test='M',**scope)
        s.call('machine','complete-test',test='M',receipt='completed-M')
        brake=db.state()['component:lift/brake']
        self.assertEqual(brake['cycles'],{'down|empty':1})
        self.assertEqual(brake['lifetime'],{'down|empty':2})
        self.assertEqual(brake['history'][0]['count'],1)

    def test_conflicting_outer_observation_during_handover(self):
        _,db=self.database(); s=self.prepared(db)
        for n in (1,2,3):
            s.arrive(s.issue(n))
        s.door('inner','closed'); s.door('inner','open')
        flight=s.issue(4)
        s.call('bay','incident',session='S',side='outer',state='open',observation='交接间异常观察')
        h=db.state()['bay:H']
        self.assertTrue(h['incident']['conflict'])
        self.assertEqual((h['inner'],h['outer']),('open','unknown'))
        self.assertIsNone(db.state()['pallet:A']['position'])
        s.call('bay','incident',session='S',side='outer',state='open',observation='过早复核',
               verify=True,inner='locked',outer='open',status='rejected')
        s.arrive(flight)
        self.assertEqual(db.state()['pallet:A']['position'],'H')
        s.call('bay','release',session='S',status='rejected')
        s.call('bay','incident',session='S',side='outer',state='open',observation='停稳后复核',
               verify=True,inner='locked',outer='open')
        s.clear(2)
        s.call('bay','release',session='S')
        s.door('outer','closed'); s.door('outer','open','collect')
        s.call('bay','collect',session='S',vehicle='VA',board='A',recipient='owner',receipt='after-isolation')
        self.assert_delivered(db)
