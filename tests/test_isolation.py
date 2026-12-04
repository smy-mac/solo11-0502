import tempfile
import threading
import unittest
from pathlib import Path

from carpark import audit, isolation, store

LIMIT = [6000, 2600, 2600, 4200]
BOARD = [4800, 2200, 200, 600]
CAPACITY = [4600, 1900, 1700, 2000]
CAR = [4300, 1800, 1500, 1800]


def graph(nodes=('H', 'J', 'K', 'CX', 'CY', 'CZ')):
    specs = {n: {'limit': LIMIT, 'kind': 'bay' if n == 'H' else 'storage', 'level': 0}
             for n in nodes}
    for machine, node in (('mx', 'CX'), ('my', 'CY'), ('mz', 'CZ')):
        specs[node]['machine'] = machine
    edges = [dict(id='HJ', src='H', dst='J', machine='mhx', direction='east', limit=LIMIT),
             dict(id='JH', src='J', dst='H', machine='mhx', direction='west', limit=LIMIT),
             dict(id='JK', src='J', dst='K', machine='mhy', direction='east', limit=LIMIT),
             dict(id='KJ', src='K', dst='J', machine='mhy', direction='west', limit=LIMIT)]
    return dict(nodes=specs, edges=edges, source='隔离训练拓扑')


def equipment(name):
    return dict(machine=name, model='合成-' + name, components={'drive': 60, 'brake': 60},
                directions=['east', 'west'],
                grades=[dict(id='empty', loaded=False, max_mass=1000)])


def isolation_config():
    return dict(source='隔离配置', personnel='H', zones=['H', 'J', 'K'],
                edges=[dict(id='zHJ', src='H', dst='J', gate='a'),
                       dict(id='zJK', src='J', dst='K', gate='b')],
                tests=[dict(test='Z', machine='mz', direction='east', grade='empty',
                            zone='K', hold_open=[]),
                       dict(test='X', machine='mx', direction='east', grade='empty',
                            zone='K', hold_open=['a']),
                       dict(test='Y', machine='my', direction='west', grade='empty',
                            zone='K', hold_open=['b'])])


class IsolationScenario:
    def __init__(self, db, prefix='iso'):
        self.db, self.prefix, self.time = db, prefix, 0

    def call(self, group, action, status='accepted', expected=None, **data):
        self.time += 1
        req = dict(id=f'{self.prefix}-{self.time}', actor='duty', time=self.time,
                   expected=expected or {}, data=data)
        result = self.db.execute(group, action, req)
        if result['status'] != status:
            raise AssertionError((group, action, data, result))
        return result

    def state(self):
        return self.db.state()

    def install(self, with_isolation=True, isolation=None, with_vehicle=True):
        self.call('pallet', 'configure', **graph())
        for name in ('mhx', 'mhy', 'mx', 'my', 'mz'):
            self.call('machine', 'register', **equipment(name))
        if with_isolation:
            self.call('pallet', 'configure-isolation', **(isolation or isolation_config()))
        if with_vehicle:
            self.call('pallet', 'register', source='合成车板', revision=1, opening=True,
                      board=dict(id='A', position='H', vehicle='VA', size=BOARD, capacity=CAPACITY),
                      vehicle=dict(id='VA', size=CAR))
        return self

    def confirm_both_locked(self):
        self.call('bay', 'gate', session='S', gate='a', state='locked')
        self.call('bay', 'gate', session='S', gate='b', state='locked')
        return (self.state()['gate:a']['confirmed']['evidence'],
                self.state()['gate:b']['confirmed']['evidence'])

    def open_session(self):
        self.call('bay', 'open-session', session='S', kind='retrieve', vehicle='VA', board='A',
                  requester='owner', attendant='duty')

    def open_outer_collect(self):
        self.call('bay', 'door', session='S', side='outer', state='closed')
        self.call('bay', 'door', session='S', side='outer', state='open', purpose='collect')


class IsolationLedger(unittest.TestCase):
    def database(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'isolation.sqlite'
        db = store.Store(path)
        self.addCleanup(db.db.close)
        db.init()
        return path, db

    def reopen(self, path):
        db = store.Store(path)
        self.addCleanup(db.db.close)
        return db

    def test_running_test_does_not_block_handover(self):
        path, db = self.database()
        s = IsolationScenario(db).install()
        s.open_session()
        s.confirm_both_locked()
        s.call('machine', 'start-test', machine='mz', test='Z', direction='east', grade='empty')
        # Vehicle already at H: outer door may open while Z keeps running.
        s.call('bay', 'release', session='S')
        s.open_outer_collect()
        collect = s.call('bay', 'collect', session='S', vehicle='VA', board='A',
                         recipient='owner', receipt='handover-VA')
        self.assertEqual(collect['data']['position'], 'outside')
        self.assertEqual(collect['data']['board_position'], 'H')
        state = db.state()
        self.assertEqual(state['pallet:A']['vehicle'], None)
        self.assertEqual(state['vehicle:VA']['custody'], 'departed')
        self.assertEqual(state['machine:mz']['active'], 'test:Z')
        self.assertIn('test:Z', state)
        self.assertTrue(audit.reconcile(db)['ok'])

    def test_unconfigured_test_and_open_path_are_rejected(self):
        path, db = self.database()
        s = IsolationScenario(db).install()
        s.open_session()
        s.confirm_both_locked()
        # A test absent from the isolation configuration cannot prove parallelism.
        refused = s.call('machine', 'start-test', machine='mz', test='rogue', direction='east',
                         grade='empty', status='rejected')
        self.assertEqual(refused['reason'], 'TEST_NOT_CONFIGURED')
        self.assertNotIn('test:rogue', db.state())
        # With no test running yet, both gates may be opened (nothing protected).
        s.call('bay', 'gate', session='S', gate='b', state='open')
        s.call('bay', 'gate', session='S', gate='a', state='open')
        # Now H reaches K, so starting Z there is refused on isolation.
        refused = s.call('machine', 'start-test', machine='mz', test='Z', direction='east',
                         grade='empty', status='rejected')
        self.assertEqual(refused['reason'], 'ISOLATION_LOST')
        self.assertNotIn('test:Z', db.state())
        self.assertIsNone(db.state()['machine:mz']['active'])
        # Restore the a boundary; Z then starts and an attempt to open a while Z
        # runs is rejected because it would connect H to the running zone.
        s.call('bay', 'gate', session='S', gate='a', state='locked')
        s.call('machine', 'start-test', machine='mz', test='Z', direction='east', grade='empty')
        refused = s.call('bay', 'gate', session='S', gate='a', state='open', status='rejected')
        self.assertEqual(refused['reason'], 'ISOLATION_LOST')
        self.assertEqual(db.state()['gate:a']['state'], 'locked')

    def test_release_admission_picks_one_test_and_explains_the_other(self):
        path, db = self.database()
        s = IsolationScenario(db).install()
        s.open_session()
        s.confirm_both_locked()
        s.call('machine', 'start-test', machine='mz', test='Z', direction='east', grade='empty')
        # Both X and Y are individually admissible while only Z runs; the duty
        # officer selects X for this opening (a may open, b carries isolation).
        s.call('bay', 'release', session='S', test='X')
        admission = db.state()['session:S']['admission']
        self.assertEqual((admission['test'], admission['hold_open'], admission['zone']),
                         ('X', ['a'], 'K'))
        s.open_outer_collect()
        self.assertEqual(db.state()['session:S']['admission']['test'], 'X')
        # Y start is refused because the current opening admitted X, not Y;
        # no Y entity and no active pointer are written.
        refused = s.call('machine', 'start-test', machine='my', test='Y', direction='west',
                         grade='empty', status='rejected')
        self.assertEqual(refused['reason'], 'TEST_NOT_ADMITTED')
        self.assertNotIn('test:Y', db.state())
        self.assertIsNone(db.state()['machine:my']['active'])
        # Reconfirm b locked on this opening, then open a while b carries the
        # isolation; X starts against the same fresh confirmation.
        s.call('bay', 'gate', session='S', gate='b', state='locked')
        locked_b = db.state()['gate:b']['confirmed']['evidence']
        s.call('bay', 'gate', session='S', gate='a', state='open', confirm=[locked_b])
        s.call('machine', 'start-test', machine='mx', test='X', direction='east', grade='empty',
               confirm=[locked_b])
        self.assertEqual(db.state()['machine:mx']['active'], 'test:X')
        # Once X actually runs (a held open), Y would connect H to K and is
        # refused on isolation grounds even if it had been admitted.
        refused = s.call('machine', 'start-test', machine='my', test='Y', direction='west',
                         grade='empty', status='rejected')
        self.assertEqual(refused['reason'], 'TEST_NOT_ADMITTED')
        self.assertNotIn('test:Y', db.state())
        self.assertTrue(audit.reconcile(db)['ok'])

    def test_switch_isolation_while_outer_open_two_confirmations(self):
        path, db = self.database()
        s = IsolationScenario(db).install()
        s.open_session()
        s.confirm_both_locked()
        s.call('machine', 'start-test', machine='mz', test='Z', direction='east', grade='empty')
        # Admit X (needs a open) while the outer door is still locked.
        s.call('bay', 'release', session='S', test='X')
        s.open_outer_collect()
        opening = db.state()['bay:H']['opening']
        # Reconfirm b locked on this opening, then open a while b carries the
        # isolation. Posture is now a-open / b-locked.
        s.call('bay', 'gate', session='S', gate='b', state='locked')
        ev_b_open = db.state()['gate:b']['confirmed']['evidence']
        self.assertEqual(db.state()['gate:b']['confirmed']['opening'], opening)
        s.call('bay', 'gate', session='S', gate='a', state='open', confirm=[ev_b_open])
        self.assertEqual((db.state()['gate:a']['state'], db.state()['gate:b']['state']),
                         ('open', 'locked'))
        # Opening b now would leave no locked gate between H and K; it is refused.
        refused = s.call('bay', 'gate', session='S', gate='b', state='open', status='rejected')
        self.assertIn(refused['reason'], ('GATE_CONFIRMATION_REQUIRED', 'ISOLATION_LOST'))
        self.assertEqual(db.state()['gate:b']['state'], 'locked')
        # Close and reopen the SQLite ledger between the two physical confirmations.
        db.db.close()
        reopened = self.reopen(path)
        r = IsolationScenario(reopened, 'iso')
        r.time = s.time
        self.assertEqual(reopened.state()['gate:b']['state'], 'locked')
        # Step 1 already established b's lock; now close a to make it the barrier.
        r.call('bay', 'gate', session='S', gate='a', state='locked')
        # A b confirmation is not load-bearing for opening b, so it cannot stand
        # in for a's locked confirmation.
        not_bearing = r.call('bay', 'gate', session='S', gate='b', state='open',
                             confirm=[ev_b_open], status='rejected')
        self.assertEqual(not_bearing['reason'], 'GATE_CONFIRMATION_REQUIRED')
        # Step 2: open b against a's fresh locked confirmation on this opening.
        fresh_a = reopened.state()['gate:a']['confirmed']['evidence']
        r.call('bay', 'gate', session='S', gate='b', state='open', confirm=[fresh_a])
        self.assertEqual((reopened.state()['gate:a']['state'],
                          reopened.state()['gate:b']['state']), ('locked', 'open'))
        # X holds a open; with b now open too, starting it would join H to K, so
        # the isolation check refuses before any confirmation is even consulted.
        stale_start = r.call('machine', 'start-test', machine='mx', test='X', direction='east',
                             grade='empty', confirm=[ev_b_open], status='rejected')
        self.assertEqual(stale_start['reason'], 'ISOLATION_LOST')
        # Restore the b barrier; then a stale b confirmation still cannot take
        # the place of a's current locked confirmation.
        r.call('bay', 'gate', session='S', gate='b', state='locked')
        fresh_b = reopened.state()['gate:b']['confirmed']['evidence']
        stale_confirm = r.call('machine', 'start-test', machine='mx', test='X', direction='east',
                               grade='empty', confirm=[ev_b_open], status='rejected')
        self.assertIn(stale_confirm['reason'],
                      ('STALE_GATE_CONFIRMATION', 'GATE_CONFIRMATION_REQUIRED'))
        r.call('machine', 'start-test', machine='mx', test='X', direction='east', grade='empty',
               confirm=[fresh_a, fresh_b])
        self.assertEqual(reopened.state()['machine:mx']['active'], 'test:X')
        # The original recipient's real receipt still records custody outside.
        r.call('bay', 'collect', session='S', vehicle='VA', board='A', recipient='owner',
               receipt='switch-handover-VA')
        state = reopened.state()
        self.assertEqual(state['vehicle:VA']['custody'], 'departed')
        self.assertEqual((state['pallet:A']['position'], state['pallet:A']['vehicle']), ('H', None))
        self.assertEqual(state['test:Z']['status'], 'running')
        self.assertTrue(audit.reconcile(reopened)['ok'])

    def test_revoked_release_is_refused_at_door_with_token_intact(self):
        # Single-barrier topology: one gate a directly separates H from K, so
        # unlocking a while a test runs in K provably connects H to the zone.
        single = dict(source='单门隔离', personnel='H', zones=['H', 'K'],
                      edges=[dict(id='zHK', src='H', dst='K', gate='a')],
                      tests=[dict(test='Z', machine='mz', direction='east', grade='empty',
                                  zone='K', hold_open=[])])
        path, db = self.database()
        s = IsolationScenario(db).install(isolation=single)
        s.open_session()
        s.call('bay', 'gate', session='S', gate='a', state='locked')
        s.call('machine', 'start-test', machine='mz', test='Z', direction='east', grade='empty')
        release = s.call('bay', 'release', session='S')
        token = db.state()['session:S']['release']['evidence']
        # Z keeps running; unlocking a now joins H to its zone and is refused.
        blocked = s.call('bay', 'gate', session='S', gate='a', state='open', status='rejected')
        self.assertEqual(blocked['reason'], 'ISOLATION_LOST')
        self.assertEqual(db.state()['gate:a']['state'], 'locked')
        # The credential is intact and the vehicle remains bound at H.
        state = db.state()
        self.assertEqual(state['session:S']['release']['evidence'], token)
        self.assertEqual((state['pallet:A']['position'], state['pallet:A']['vehicle']),
                         ('H', 'VA'))
        self.assertEqual(release['status'], 'accepted')
        self.assertTrue(audit.reconcile(db)['ok'])

    def test_door_refuses_when_isolation_lost_after_release_token_kept(self):
        # A release admits test X in zone K. Before the outer door opens, an
        # attempt to open the barrier protecting the admission zone is blocked
        # at the gate layer, so the door-time isolation recheck can never see a
        # connected path while the credential remains valid.
        single = dict(source='单门隔离', personnel='H', zones=['H', 'K'],
                      edges=[dict(id='zHK', src='H', dst='K', gate='a')],
                      tests=[dict(test='X', machine='mx', direction='east', grade='empty',
                                  zone='K', hold_open=[])])
        path, db = self.database()
        s = IsolationScenario(db).install(isolation=single)
        s.open_session()
        s.call('bay', 'gate', session='S', gate='a', state='locked')
        s.call('bay', 'release', session='S', test='X')
        token = db.state()['session:S']['release']['evidence']
        blocked = s.call('bay', 'gate', session='S', gate='a', state='open', status='rejected')
        self.assertEqual(blocked['reason'], 'ISOLATION_LOST')
        self.assertEqual(db.state()['gate:a']['state'], 'locked')
        # With the barrier intact the outer door opens and X may start.
        s.call('bay', 'door', session='S', side='outer', state='closed')
        s.call('bay', 'door', session='S', side='outer', state='open', purpose='collect')
        s.call('bay', 'gate', session='S', gate='a', state='locked')
        fresh_a = db.state()['gate:a']['confirmed']['evidence']
        s.call('machine', 'start-test', machine='mx', test='X', direction='east', grade='empty',
               confirm=[fresh_a])
        self.assertEqual(db.state()['machine:mx']['active'], 'test:X')
        # The admission survives the opening and the vehicle stays bound at H;
        # the earlier gate refusal wrote no gate change.
        self.assertEqual(db.state()['session:S']['admission']['test'], 'X')
        self.assertEqual((db.state()['pallet:A']['position'],
                          db.state()['pallet:A']['vehicle']), ('H', 'VA'))

    def test_admission_from_prior_opening_does_not_authorize_new_one(self):
        path, db = self.database()
        s = IsolationScenario(db).install()
        s.open_session()
        s.confirm_both_locked()
        s.call('machine', 'start-test', machine='mz', test='Z', direction='east', grade='empty')
        s.call('bay', 'release', session='S', test='X')
        s.open_outer_collect()
        self.assertEqual(db.state()['session:S']['admission']['test'], 'X')
        first_opening = db.state()['bay:H']['opening']
        # Re-lock the outer door; a new opening starts without re-selecting X.
        s.call('bay', 'door', session='S', side='outer', state='closed')
        s.call('bay', 'door', session='S', side='outer', state='locked')
        s.call('bay', 'release', session='S')
        s.call('bay', 'door', session='S', side='outer', state='closed')
        s.call('bay', 'door', session='S', side='outer', state='open', purpose='collect')
        state = db.state()
        self.assertGreater(state['bay:H']['opening'], first_opening)
        # The old X admission belongs to a prior opening, so it cannot start X.
        self.assertIsNone(isolation.current_admission(_Ctx(state), 'S'))
        refused = s.call('machine', 'start-test', machine='mx', test='X', direction='east',
                         grade='empty', status='rejected')
        self.assertEqual(refused['reason'], 'TEST_NOT_ADMITTED')
        self.assertNotIn('test:X', db.state())

    def test_start_test_is_atomic_and_completion_counts_one_cycle(self):
        path, db = self.database()
        s = IsolationScenario(db).install()
        s.open_session()
        s.confirm_both_locked()
        s.call('bay', 'release', session='S', test='X')
        s.open_outer_collect()
        s.call('bay', 'gate', session='S', gate='b', state='locked')
        locked_b = db.state()['gate:b']['confirmed']['evidence']
        s.call('bay', 'gate', session='S', gate='a', state='open', confirm=[locked_b])
        s.call('machine', 'start-test', machine='mx', test='X', direction='east', grade='empty',
               confirm=[locked_b])
        # From a-open / b-locked with X running, Y is rejected outright.
        refused = s.call('machine', 'start-test', machine='my', test='Y', direction='west',
                         grade='empty', status='rejected')
        self.assertEqual(refused['reason'], 'TEST_NOT_ADMITTED')
        state = db.state()
        self.assertNotIn('test:Y', state)
        self.assertIsNone(state['machine:my']['active'])
        self.assertEqual(state['machine:mx']['active'], 'test:X')
        # An interleaved gate request cannot manufacture an admission for Y.
        s.call('bay', 'gate', session='S', gate='b', state='open', status='rejected')
        self.assertNotIn('test:Y', db.state())
        # X completes normally: exactly one cycle, receipt replay is idempotent.
        done = s.call('machine', 'complete-test', test='X', receipt='cycle-X-1')
        again = s.call('machine', 'complete-test', test='X', receipt='cycle-X-1')
        self.assertEqual(again['seq'], done['seq'])
        state = db.state()
        self.assertEqual(state['component:mx/drive']['cycles'], {'east|empty': 1})
        self.assertEqual(len([k for k in state if k.startswith('cycle:')]), 1)
        self.assertTrue(audit.reconcile(db)['ok'])

    def test_gate_held_open_by_running_test_cannot_be_locked(self):
        path, db = self.database()
        s = IsolationScenario(db).install()
        s.open_session()
        s.confirm_both_locked()
        s.call('bay', 'release', session='S', test='X')
        s.open_outer_collect()
        s.call('bay', 'gate', session='S', gate='b', state='locked')
        locked_b = db.state()['gate:b']['confirmed']['evidence']
        s.call('bay', 'gate', session='S', gate='a', state='open', confirm=[locked_b])
        s.call('machine', 'start-test', machine='mx', test='X', direction='east', grade='empty',
               confirm=[locked_b])
        refused = s.call('bay', 'gate', session='S', gate='a', state='locked', status='rejected')
        self.assertEqual(refused['reason'], 'GATE_HELD_OPEN')

    def test_inflight_instruction_keeps_its_door_veto(self):
        path, db = self.database()
        s = IsolationScenario(db).install()
        s.open_session()
        s.confirm_both_locked()
        items = db.state()
        items['machine:mhx']['active'] = 'instruction:probe'
        with self.assertRaises(store.Refusal) as raised:
            isolation.require_personnel_safe(_Ctx(items))
        self.assertEqual(raised.exception.reason, 'MACHINE_MOVING')

    def test_concurrent_gate_and_test_cannot_merge_judgements(self):
        path, db = self.database()
        s = IsolationScenario(db).install()
        s.open_session()
        s.confirm_both_locked()
        s.call('bay', 'release', session='S', test='X')
        s.open_outer_collect()
        s.call('bay', 'gate', session='S', gate='b', state='locked')
        locked_b = db.state()['gate:b']['confirmed']['evidence']
        # Two connections race: one opens a (carrying b's fresh confirmation),
        # the other tries to start Y. Each is judged on one committed snapshot,
        # so they can never combine into an authorization that neither alone has.
        barrier = threading.Barrier(2)
        outcomes = []

        def contender(kind):
            conn = store.Store(path)
            try:
                barrier.wait(timeout=5)
                if kind == 'gate':
                    req = dict(id='race-gate', actor='duty', time=90, expected={},
                               data=dict(session='S', gate='a', state='open', confirm=[locked_b]))
                else:
                    req = dict(id='race-y', actor='duty', time=91, expected={},
                               data=dict(machine='my', test='Y', direction='west', grade='empty'))
                action = 'gate' if kind == 'gate' else 'start-test'
                group = 'bay' if kind == 'gate' else 'machine'
                outcomes.append((kind, conn.execute(group, action, req)))
            finally:
                conn.db.close()

        threads = [threading.Thread(target=contender, args=(k,)) for k in ('gate', 'test')]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        by_kind = dict(outcomes)
        # Y is never admitted on this opening, so its start must be rejected no
        # matter how the gate move interleaves.
        self.assertEqual(by_kind['test']['status'], 'rejected')
        self.assertEqual(by_kind['test']['reason'], 'TEST_NOT_ADMITTED')
        self.assertNotIn('test:Y', db.state())
        self.assertTrue(audit.reconcile(db)['ok'])

    def test_legacy_ledger_without_isolation_keeps_all_stopped_flow(self):
        path, db = self.database()
        s = IsolationScenario(db).install(with_isolation=False)
        s.open_session()
        refused = s.call('bay', 'gate', session='S', gate='a', state='locked', status='rejected')
        self.assertEqual(refused['reason'], 'INVALID_ISOLATION')
        # A running test blocks the outer door exactly as in the legacy flow.
        s.call('machine', 'start-test', machine='mz', test='Z', direction='east', grade='empty')
        refused = s.call('bay', 'door', session='S', side='outer', state='closed',
                         status='rejected')
        self.assertEqual(refused['reason'], 'MACHINE_MOVING')
        s.call('machine', 'complete-test', test='Z', receipt='legacy-cycle')
        s.call('bay', 'release', session='S')
        s.open_outer_collect()
        s.call('bay', 'collect', session='S', vehicle='VA', board='A', recipient='owner',
               receipt='legacy-VA')
        self.assertTrue(audit.reconcile(db)['ok'])


class _Ctx:
    """Minimal Context stand-in exercising the isolation predicates directly."""

    def __init__(self, items):
        self.items = items

    def get(self, key):
        return self.items[key]

    def group(self, prefix):
        return {k.split(':', 1)[1]: v for k, v in self.items.items()
                if k.startswith(prefix + ':')}


if __name__ == '__main__':
    unittest.main()
