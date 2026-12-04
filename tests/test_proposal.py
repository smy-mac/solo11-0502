import tempfile
import unittest
from pathlib import Path

from carpark import audit, fixtures, routing, store

LIMIT = [6000, 2600, 2600, 4200]
FULL = [4800, 2200, 1700, 2400]


def haul():
    return dict(machine='haul', model='合成-haul', components={'drive': 60}, directions=['shift'],
                grades=[dict(id='empty', loaded=False, max_mass=1000),
                        dict(id='loaded', loaded=True, max_mass=4200)])


def pickup_graph():
    nodes = {n: {'limit': list(LIMIT), 'level': 0, 'kind': 'storage'} for n in 'SJDKL'}
    nodes['H'] = {'limit': list(LIMIT), 'level': 0, 'kind': 'bay'}
    links = [('E1', 'S', 'J'), ('E2', 'J', 'H'), ('E3', 'S', 'D'), ('E4', 'D', 'J'),
             ('E5', 'S', 'K'), ('E6', 'K', 'L'), ('E7', 'L', 'H')]
    edges = [dict(id=eid, src=a, dst=b, machine='haul', direction='shift', limit=list(LIMIT))
             for eid, a, b in links]
    return dict(nodes=nodes, edges=edges, source='取车小图')


def storage_graph():
    nodes = {n: {'limit': list(FULL), 'level': 0, 'kind': 'storage'} for n in 'KLT'}
    nodes['H'] = {'limit': list(LIMIT), 'level': 0, 'kind': 'bay'}
    nodes['J'] = {'limit': list(LIMIT), 'level': 0, 'kind': 'storage'}
    nodes['Q'] = {'limit': list(LIMIT), 'level': 0, 'kind': 'buffer'}
    links = [('N1', 'H', 'K'), ('N2', 'K', 'L'), ('N3', 'L', 'T'),
             ('N4', 'H', 'J'), ('N5', 'J', 'T'), ('N6', 'J', 'Q')]
    edges = [dict(id=eid, src=a, dst=b, machine='haul', direction='shift',
                  limit=list(LIMIT if eid == 'N6' else FULL)) for eid, a, b in links]
    return dict(nodes=nodes, edges=edges, source='存车小图')


class Proposal(unittest.TestCase):
    def database(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'ledger.sqlite'
        db = store.Store(path)
        self.addCleanup(db.db.close)
        db.init()
        return path, db

    def direct(self, db, estimate='retained', budget=None, **route):
        ctx = store.Context(db.state(), dict(id='direct', actor='tester', time=1, expected={}))
        return routing.search(ctx, budget=budget, estimate=estimate, **route)

    def pickup(self, db, blocked=True):
        s = fixtures.Scenario(db)
        s.call('pallet', 'configure', **pickup_graph())
        s.call('machine', 'register', **haul())
        s.call('pallet', 'register', **fixtures.registration('A', 'S', 'VA'))
        if blocked:
            s.call('pallet', 'register', **fixtures.registration('B', 'J'))
        s.call('bay', 'open-session', session='S', kind='retrieve', vehicle='VA', board='A',
               requester='owner', attendant='duty')
        return s, dict(session='S', kind='retrieve', vehicle='VA', target='H', config_version=1)

    def test_budget_counts_joint_occupancy_checks(self):
        _, db = self.database()
        self.pickup(db, blocked=False)
        route = dict(session='S', kind='retrieve', vehicle='VA', target='H', config_version=1)
        for estimate in ('static', 'retained'):
            with self.subTest(estimate=estimate):
                result = self.direct(db, estimate, 4, **route)
                self.assertEqual([(x['src'], x['dst']) for x in result['steps']],
                                 [('S', 'J'), ('J', 'H')])
                self.assertEqual(result['checks'], 3)

        _, db = self.database()
        self.pickup(db, blocked=True)
        # 仅用静态距离：S、D、K、L 各计一次，第四次查到 L 仍交不出提案
        with self.assertRaises(store.Refusal) as caught:
            self.direct(db, 'static', 4, **route)
        self.assertEqual(caught.exception.reason, 'SEARCH_INCOMPLETE')
        self.assertEqual(caught.exception.detail, {'checks': 4})
        # 保留 B 占位的估计排除 D 支路，四次内查完 S、K、L、H
        retained = self.direct(db, 'retained', 4, **route)
        self.assertEqual([(x['src'], x['dst']) for x in retained['steps']],
                         [('S', 'K'), ('K', 'L'), ('L', 'H')])
        self.assertEqual(retained['checks'], 4)
        # 两种估计受同一最短路规则约束，额度足够时给出同一条路线
        static = self.direct(db, 'static', None, **route)
        self.assertEqual(static['steps'], retained['steps'])
        self.assertEqual(static['checks'], 5)
        # 额度不足时明确尚未算完，加额度重查得到 S→K→L→H
        with self.assertRaises(store.Refusal) as caught:
            self.direct(db, 'retained', 3, **route)
        self.assertEqual(caught.exception.reason, 'SEARCH_INCOMPLETE')
        self.assertEqual(caught.exception.detail, {'checks': 3})

    def test_route_command_reports_budget_outcome(self):
        _, db = self.database()
        s, route = self.pickup(db, blocked=True)
        short = s.call('pallet', 'route', status='rejected', budget=3, **route)
        self.assertEqual(short['reason'], 'SEARCH_INCOMPLETE')
        self.assertEqual(short['detail'], {'checks': 3})
        self.assertFalse(any(k.startswith('proposal:') for k in db.state()))
        bad = s.call('pallet', 'route', status='rejected', budget=0, **route)
        self.assertEqual(bad['reason'], 'INVALID_BUDGET')
        result = s.call('pallet', 'route', budget=4, **route)['data']
        self.assertEqual([(x['src'], x['dst']) for x in result['steps']],
                         [('S', 'K'), ('K', 'L'), ('L', 'H')])
        self.assertEqual(result['checks'], 4)
        self.assertEqual(db.state()['proposal:'+result['proposal']]['steps'], result['steps'])
        reserved = s.call('pallet', 'reserve', plan='P', proposal=result['proposal'], **route)['data']
        self.assertEqual(reserved['steps'], result['steps'])

    def test_unbudgeted_sample_keeps_original_route_and_order(self):
        _, db = self.database()
        s = fixtures.Scenario(db)
        route = s.start()
        result = s.call('pallet', 'route', **route)['data']
        self.assertEqual([(x['board'], x['dst']) for x in result['steps']],
                         [('B', 'Q'), ('A', 'U'), ('A', 'L'), ('A', 'H')])
        self.assertEqual(result['checks'], 5)

    def test_reserve_reuses_verdict_across_connections(self):
        path, db = self.database()
        s, route = self.pickup(db, blocked=True)
        verdict = s.call('pallet', 'route', budget=4, **route)['data']
        proposal = verdict['proposal']
        db.db.close()
        reopened = store.Store(path)
        self.addCleanup(reopened.db.close)
        rejected = fixtures.command(reopened, 'bay', 'door', 'between-1', s.time+1,
                                    session='S', side='outer', state='open')
        self.assertEqual(rejected['status'], 'rejected')
        wrong = fixtures.command(reopened, 'pallet', 'reserve', 'rs-wrong', s.time+2,
                                 plan='P0', steps=[], proposal=proposal, **route)
        self.assertEqual(wrong['reason'], 'STALE_PROPOSAL')
        self.assertNotIn('plan:P0', reopened.state())

        def forbidden(*args, **kwargs):
            raise AssertionError('reserve must reuse the retained verdict')

        original = routing.search
        routing.search = forbidden
        try:
            reserved = fixtures.command(reopened, 'pallet', 'reserve', 'rs-1', s.time+3,
                                        plan='P', proposal=proposal, **route)
        finally:
            routing.search = original
        self.assertEqual(reserved['status'], 'accepted')
        self.assertEqual(reserved['data']['steps'], verdict['steps'])
        state = reopened.state()
        self.assertEqual(state['plan:P']['steps'], verdict['steps'])
        for resource in ('node:S', 'node:K', 'node:L', 'node:H',
                         'machine:haul', 'pallet:A', 'vehicle:VA', 'bay:H'):
            self.assertEqual(state['lock:'+resource]['plan'], 'P')
        rows = reopened.db.execute("SELECT resource FROM commitment WHERE plan='plan:P'").fetchall()
        self.assertEqual(len(rows), 8)
        self.assertTrue(audit.reconcile(reopened)['ok'])

    def test_reserve_with_reference_still_checks_qualification(self):
        path, db = self.database()
        s, route = self.pickup(db, blocked=True)
        verdict = s.call('pallet', 'route', budget=4, **route)['data']
        db.db.close()
        reopened = store.Store(path)
        self.addCleanup(reopened.db.close)
        stopped = fixtures.command(reopened, 'machine', 'fault', 'flt-1', s.time+1,
                                   machine='haul', fault='F', direction='shift', grade='loaded',
                                   generation=1, components={'drive': 1}, description='合成停用')
        self.assertEqual(stopped['status'], 'accepted')
        reserved = fixtures.command(reopened, 'pallet', 'reserve', 'rs-1', s.time+2,
                                    plan='P', proposal=verdict['proposal'], **route)
        self.assertEqual(reserved['status'], 'rejected')
        self.assertEqual(reserved['reason'], 'MACHINE_FAULT')
        shown = audit.show(reopened, 'pallet')['entities']
        self.assertFalse(any(k.startswith('plan:') or k.startswith('lock:') for k in shown))
        self.assertTrue(audit.reconcile(reopened)['ok'])

    def test_storage_stale_reference_must_be_requeried(self):
        _, db = self.database()
        s = fixtures.Scenario(db)
        s.call('pallet', 'configure', **storage_graph())
        s.call('machine', 'register', **haul())
        s.call('pallet', 'register', **fixtures.registration('A', 'H'))
        s.call('pallet', 'register', source='合成车板', revision=1,
               vehicle={'id': 'VA', 'size': fixtures.CAR})
        s.call('pallet', 'register', source='合成车板', revision=1, opening=False,
               board=dict(id='B', position='J', vehicle=None, size=[5000, 2300, 200, 700],
                          capacity=[5200, 2400, 1700, 2000]))
        s.call('bay', 'open-session', session='S', kind='store', vehicle='VA', board='A',
               requester='owner', attendant='duty')
        s.door('outer', 'closed')
        s.door('outer', 'open')
        s.call('pallet', 'load', session='S', board='A', vehicle='VA', receipt='load-VA',
               expected={'vehicle:VA': 1, 'pallet:A': 1})
        s.clear()
        route_t = dict(session='S', kind='store', vehicle='VA', target='T', config_version=1)
        first = s.call('pallet', 'route', **route_t)['data']
        self.assertEqual([(x['board'], x['dst']) for x in first['steps']],
                         [('A', 'K'), ('A', 'L'), ('A', 'T')])
        self.assertEqual(first['checks'], 4)
        plan_j = s.call('pallet', 'reserve', plan='PJ', **(route_t | {'target': 'J'}))['data']
        self.assertEqual([(x['board'], x['dst']) for x in plan_j['steps']], [('B', 'Q'), ('A', 'J')])
        issued = s.call('pallet', 'issue', plan='PJ', revision=1, segment=1)['data']
        s.call('pallet', 'arrive', **fixtures.arrival(issued, 'arrival:'+issued['instruction']))
        s.call('pallet', 'cancel', plan='PJ')
        stale = s.call('pallet', 'reserve', plan='PT', proposal=first['proposal'],
                       status='rejected', **route_t)
        self.assertEqual(stale['reason'], 'STALE_ROUTE')
        self.assertEqual(stale['detail'], ['pallet:B'])
        self.assertNotIn('plan:PT', db.state())
        second = s.call('pallet', 'route', **route_t)['data']
        self.assertEqual([(x['board'], x['dst']) for x in second['steps']], [('A', 'J'), ('A', 'T')])
        self.assertEqual(second['checks'], 3)
        done = s.call('pallet', 'reserve', plan='PT', proposal=second['proposal'], **route_t)['data']
        self.assertEqual([(x['board'], x['dst']) for x in done['steps']], [('A', 'J'), ('A', 'T')])
        state = db.state()
        self.assertEqual(state['pallet:B']['position'], 'Q')
        self.assertEqual(state['component:haul/drive']['cycles'], {'shift|empty': 1})
        self.assertEqual([k for k in state if k.startswith('cycle:')],
                         ['cycle:arrival:'+issued['instruction']])
        self.assertEqual(db.db.execute("SELECT pallet FROM occupancy WHERE node='node:Q'").fetchone(),
                         ('pallet:B',))
        self.assertTrue(audit.reconcile(db)['ok'])


if __name__ == '__main__':
    unittest.main()
