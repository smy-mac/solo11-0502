"""Offline acceptance cases for weighing batches, stop grade evidence and the
uncertainty-aware dispatch gate.  Every case runs against a temporary SQLite
ledger through the same command/result entry as the JSON CLI."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from carpark import __main__ as cli_main
from carpark import audit, fixtures
from carpark.store import Store, encode

LIMIT = [6000, 2600, 2600, 4200]
LOADED_GRADES = [dict(id='light', loaded=True, max_mass=2400),
                 dict(id='heavy', loaded=True, max_mass=2401)]
CONT_GRADES = [dict(id='empty', loaded=False, max_mass=1000),
               dict(id='loaded', loaded=True, max_mass=4200)]


def drill_graph(tu_mass=4200):
    nodes = {n: {'limit': LIMIT, 'level': 1 if n in ('T', 'U', 'Q') else 0,
                 'kind': 'carrier' if n in ('U', 'L') else 'bay' if n == 'H'
                 else 'buffer' if n == 'Q' else 'storage'} for n in 'TUQLH'}
    tu_limit = [6000, 2600, 2600, tu_mass]
    links = [('U', 'Q', 'M', 'east', LIMIT), ('Q', 'U', 'M', 'west', LIMIT),
             ('T', 'U', 'N', 'east', tu_limit), ('U', 'T', 'N', 'west', tu_limit),
             ('U', 'L', 'cont', 'down', LIMIT), ('L', 'U', 'cont', 'up', LIMIT),
             ('L', 'H', 'cont', 'east', LIMIT), ('H', 'L', 'cont', 'west', LIMIT)]
    edges = [dict(id=a + b, src=a, dst=b, machine=m, direction=d, limit=lim)
             for a, b, m, d, lim in links]
    return dict(nodes=nodes, edges=edges, recovery=[], source='演练拓扑')


def seed_scope_cycles(db, machine, counts):
    """Write historical per-scope cycle counts through command/fact tables so
    audit replay stays consistent (simulates old usage before the drill)."""
    cur = db.db
    seq = cur.execute('SELECT coalesce(max(seq),0)+1 FROM command').fetchone()[0]
    cur.execute('BEGIN IMMEDIATE')
    try:
        cur.execute('INSERT INTO command(seq,id,request,result) VALUES(?,?,?,?)',
                    (seq, f'seed-cycles-{machine}-{seq}', encode({'seed': counts}),
                     encode({'status': 'accepted', 'seed': True})))
        keys = [r[0] for r in cur.execute(
            "SELECT key FROM entity WHERE key LIKE ?", (f'component:{machine}/%',))]
        for key in keys:
            version, data_s = cur.execute(
                'SELECT version,data FROM entity WHERE key=?', (key,)).fetchone()
            data = json.loads(data_s)
            cycles = dict(data.get('cycles') or {})
            cycles.update(counts)
            data['cycles'] = cycles
            new_data = encode(data)
            cur.execute('UPDATE entity SET version=?,data=? WHERE key=?',
                        (version + 1, new_data, key))
            cur.execute('INSERT INTO fact(seq,key,version,data) VALUES(?,?,?,?)',
                        (seq, key, version + 1, new_data))
        cur.execute('COMMIT')
    except BaseException:
        cur.execute('ROLLBACK')
        raise
    return seq


class Drill:
    def __init__(self, db, prefix='drill'):
        self.db = db
        self.s = fixtures.Scenario(db, prefix)

    def build(self, tu_mass=4200, m_manual=False, m_components=None, n_weighing=True,
              seed_m=None, clear=True):
        s = self.s
        s.call('pallet', 'configure', **drill_graph(tu_mass))
        s.call('machine', 'register', machine='M', model='合成-M',
               components=m_components or {'drive': 60, 'brake': 60},
               directions=['east', 'west'], grades=LOADED_GRADES,
               weighing=True, manual_grade=m_manual)
        if seed_m:
            seed_scope_cycles(self.db, 'M', seed_m)
        if n_weighing:
            s.call('machine', 'register', machine='N', model='合成-N',
                   components={'drive': 60, 'brake': 60}, directions=['east', 'west'],
                   grades=LOADED_GRADES, weighing=True, manual_grade=False)
        else:
            s.call('machine', 'register', **fixtures.equipment('N'))
        s.call('machine', 'register', machine='cont', model='合成-cont',
               components={'drive': 60, 'brake': 60},
               directions=['east', 'west', 'up', 'down'], grades=CONT_GRADES)
        s.call('pallet', 'register', **fixtures.registration('A', 'T', 'VA'))
        s.call('pallet', 'register', **fixtures.registration('B', 'U', 'VB'))
        s.call('bay', 'open-session', session='S', kind='retrieve', vehicle='VA',
               board='A', requester='owner', attendant='duty')
        s.prepare()
        if clear:
            s.clear()
        return dict(session='S', kind='retrieve', vehicle='VA', target='H', config_version=1)

    def weigh_shared(self, batch='G'):
        return self.s.call('pallet', 'weigh', batch=batch,
                           items=[{'vehicle': 'VA', 'reading': 1800},
                                  {'vehicle': 'VB', 'reading': 1800}],
                           corrections=[-1, 1])

    def weigh_separate(self):
        self.s.call('pallet', 'weigh', batch='GA',
                    items=[{'vehicle': 'VA', 'reading': 1800}], corrections=[-1, 1])
        return self.s.call('pallet', 'weigh', batch='GB',
                           items=[{'vehicle': 'VB', 'reading': 1800}], corrections=[-1, 1])

    def reserve(self, route, plan='P'):
        result = self.s.call('pallet', 'reserve', plan=plan, **route)
        self.plan = result['data']
        return self.plan

    def evidence(self, observation, board, batch, segment, machine='M', grade='heavy',
                 direction='east', generation=1, components=None, source='stop-auto',
                 status='accepted', plan='P', **extra):
        return self.s.call('pallet', 'grade-evidence', observation=observation,
                           machine=machine, board=board, batch=batch, plan=plan,
                           segment=segment, direction=direction, grade=grade,
                           generation=generation,
                           components=components or {'drive': 1, 'brake': 1},
                           source=source, status=status, **extra)

    def arrive_record(self, record, receipt=None, **overrides):
        return self.s.arrive(record, receipt=receipt or ('arrival:' + record['instruction']),
                            **overrides)


class WeighingDrillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'ledger.sqlite'
        self.db = Store(self.path)
        self.addCleanup(self.db.db.close)
        self.db.init()

    def reopen(self):
        self.db.db.close()
        db2 = Store(self.path)
        self.addCleanup(db2.db.close)
        return db2

    def state(self, db=None):
        return (db or self.db).state()

    def assert_reconciled(self, db=None):
        self.assertTrue(audit.reconcile(db or self.db)['ok'])

    def test_shared_batch_b_evidence_unblocks_a_after_reopen(self):
        d = Drill(self.db, 'shared')
        route = d.build()
        d.weigh_shared()
        plan = d.reserve(route)
        self.assertEqual([(x['board'], x['dst'], x['machine']) for x in plan['steps']],
                         [('B', 'Q', 'M'), ('A', 'U', 'N'), ('A', 'L', 'cont'), ('A', 'H', 'cont')])
        gate1 = plan['gates'][0]
        self.assertEqual(gate1['state'], 'uncertain')
        self.assertEqual(gate1['candidates'], [2399, 2401])
        self.assertEqual(gate1['auto_grades'], ['heavy', 'light'])
        self.assertFalse(gate1['decision']['can_issue_now'])
        self.assertEqual(gate1['decision']['default'], 'await-evidence')
        self.assertEqual(gate1['needed_observation']['fields']['board'], 'B')
        # No stop observation yet: B's issue is refused and B stays at U.
        rejected = d.s.call('pallet', 'issue', plan='P', revision=1, segment=1,
                            status='rejected')
        self.assertEqual(rejected['reason'], 'GRADE_UNCERTAIN')
        self.assertEqual(rejected['detail']['batch'], 'G')
        self.assertEqual(rejected['detail']['needed']['fields']['machine'], 'M')
        self.assertEqual(self.state()['pallet:B']['position'], 'U')
        self.assertIsNone(self.state()['plan:P']['active'])
        # Register the independent heavy stop-grade observation.
        ev = d.evidence('GE-B-HEAVY', 'B', 'G', 1, grade='heavy')
        self.assertEqual(ev['data']['corrections_after'], [1])
        self.assertEqual(self.state()['batch:G']['corrections'], [1])
        # Evidence alone is not clearance, issue or arrival: board stays put.
        self.assertEqual(self.state()['pallet:B']['position'], 'U')
        self.assertIsNone(self.state()['plan:P']['active'])
        self.assertNotIn('instruction:GE-B-HEAVY', self.state())
        # B issues on the resolved heavy grade and arrives at Q.
        b_record = d.s.issue(1)
        self.assertEqual(b_record['grade'], 'heavy')
        self.assertEqual(b_record['grade_source'], 'auto')
        self.assertEqual(b_record['weight_candidates'], [2401])
        arrival = d.arrive_record(b_record)
        self.assertEqual(arrival['status'], 'accepted')
        self.assertEqual(arrival['data']['position'], 'Q')
        self.assertEqual(self.state()['pallet:B']['position'], 'Q')
        self.assertEqual(self.db.db.execute(
            "SELECT pallet FROM occupancy WHERE node='node:Q'").fetchone()[0], 'pallet:B')
        self.assertEqual(self.state()['component:M/drive']['cycles'], {'east|heavy': 1})
        self.assertEqual(self.state()['component:M/brake']['cycles'], {'east|heavy': 1})
        # Re-sending the same arrival receipt returns the original verdict and
        # never counts a second heavy cycle; Q occupancy is unchanged.
        replay = d.arrive_record(b_record)
        self.assertEqual(replay['seq'], arrival['seq'])
        self.assertEqual(self.state()['component:M/drive']['cycles'], {'east|heavy': 1})
        self.assertEqual(self.db.db.execute(
            "SELECT count(*) FROM occupancy WHERE node='node:Q'").fetchone()[0], 1)
        self.assert_reconciled()
        # Close the books and reopen the SQLite ledger, then issue A's segment.
        db2 = self.reopen()
        issue_a = fixtures.command(db2, 'pallet', 'issue', 'shared-A-issue', 100,
                                   plan='P', revision=1, segment=2)
        self.assertEqual(issue_a['status'], 'accepted', issue_a)
        self.assertEqual(issue_a['data']['grade'], 'heavy')
        self.assertEqual(issue_a['data']['grade_source'], 'auto')
        self.assertEqual(issue_a['data']['weight_batch'], 'G')
        self.assertEqual(db2.state()['batch:G']['corrections'], [1])
        a_arrival = fixtures.command(db2, 'pallet', 'arrive', 'shared-A-arrive', 101,
                                     **fixtures.arrival(issue_a['data'], 'arrival:shared-A-issue'))
        self.assertEqual(a_arrival['status'], 'accepted', a_arrival)
        self.assertEqual(db2.state()['pallet:A']['position'], 'U')
        self.assertEqual(db2.state()['component:N/drive']['cycles'], {'east|heavy': 1})
        self.assertEqual(db2.state()['component:N/brake']['cycles'], {'east|heavy': 1})
        self.assertTrue(audit.reconcile(db2)['ok'])

    def test_separate_batches_keep_a_blocked_until_its_own_evidence(self):
        d = Drill(self.db, 'separate')
        route = d.build()
        d.weigh_separate()
        plan = d.reserve(route)
        readiness = d.s.call('pallet', 'readiness', plan='P')['data']
        seg1 = readiness['segments'][0]['gate']
        self.assertEqual(seg1['batch'], 'GB')
        self.assertEqual(seg1['decision']['default'], 'await-evidence')
        d.s.call('pallet', 'issue', plan='P', revision=1, segment=1, status='rejected')
        d.evidence('GE-B', 'B', 'GB', 1, grade='heavy')
        b_record = d.s.issue(1)
        self.assertEqual(b_record['grade'], 'heavy')
        d.arrive_record(b_record)
        self.assertEqual(self.state()['pallet:B']['position'], 'Q')
        # A's own batch is untouched: both corrections remain possible and N
        # has no manual grade assignment, so the old reservation cannot issue A.
        self.assertEqual(self.state()['batch:GA']['corrections'], [-1, 1])
        self.assertEqual(self.state()['batch:GB']['corrections'], [1])
        blocked = d.s.call('pallet', 'issue', plan='P', revision=1, segment=2,
                           status='rejected')
        self.assertEqual(blocked['reason'], 'GRADE_UNCERTAIN')
        self.assertEqual(blocked['detail']['batch'], 'GA')
        self.assertEqual(blocked['detail']['needed']['fields']['board'], 'A')
        self.assertEqual(blocked['detail']['needed']['fields']['machine'], 'N')
        self.assertEqual(blocked['detail']['needed']['fields']['segment'], 2)
        self.assertEqual(self.state()['pallet:A']['position'], 'T')
        self.assertIsNone(self.state()['plan:P']['active'])
        self.assertEqual(self.state()['component:N/drive']['cycles'], {})
        # A's own heavy stop observation converges GA and unblocks N's heavy.
        d.evidence('GE-A-HEAVY', 'A', 'GA', 2, machine='N', grade='heavy')
        self.assertEqual(self.state()['batch:GA']['corrections'], [1])
        a_record = d.s.issue(2, revision=1)
        self.assertEqual(a_record['grade'], 'heavy')
        self.assertEqual(a_record['grade_source'], 'auto')
        d.arrive_record(a_record)
        self.assertEqual(self.state()['pallet:A']['position'], 'U')
        self.assertEqual(self.state()['component:N/drive']['cycles'], {'east|heavy': 1})
        self.assert_reconciled()

    def test_edge_limit_2400_blocks_a_even_with_qualified_heavy_grade(self):
        d = Drill(self.db, 'edge2400')
        route = d.build(tu_mass=2400)
        d.weigh_shared()
        plan = d.reserve(route)
        # Reservation survives and keeps every route resource locked.
        self.assertEqual({k for k in self.state() if k.startswith('lock:')},
                         {'lock:node:T', 'lock:node:U', 'lock:node:Q', 'lock:node:L',
                          'lock:node:H', 'lock:machine:M', 'lock:machine:N',
                          'lock:machine:cont', 'lock:pallet:A', 'lock:pallet:B',
                          'lock:bay:H', 'lock:vehicle:VA', 'lock:vehicle:VB'})
        d.s.call('pallet', 'issue', plan='P', revision=1, segment=1, status='rejected')
        d.evidence('GE-B', 'B', 'G', 1, grade='heavy')
        b_record = d.s.issue(1)
        d.arrive_record(b_record)
        # Shared batch now forces A to 2401; the TU edge limit is 2400.
        readiness = d.s.call('pallet', 'readiness', plan='P')['data']
        gate_a = readiness['segments'][1]['gate']
        self.assertEqual(gate_a['candidates'], [2401])
        self.assertEqual(gate_a['problems'][0]['reason'], 'EDGE_LIMIT')
        blocked = d.s.call('pallet', 'issue', plan='P', revision=1, segment=2,
                           status='rejected')
        self.assertEqual(blocked['reason'], 'EDGE_LIMIT')
        self.assertEqual(blocked['detail'][0]['resource'], 'edge:TU')
        self.assertEqual(blocked['detail'][0]['limit'], 2400)
        self.assertEqual(blocked['detail'][0]['mass'], 2401)
        self.assertEqual(self.state()['pallet:A']['position'], 'T')
        self.assertEqual(self.state()['component:N/drive']['cycles'], {})
        self.assert_reconciled()

    def test_manual_m_default_cover_heavy_then_heavy_work_order_due(self):
        d = Drill(self.db, 'decision-heavy')
        route = d.build(m_manual=True, m_components={'drive': 3, 'brake': 3},
                        n_weighing=False, seed_m={'east|light': 1, 'east|heavy': 2})
        d.weigh_shared()
        plan = d.reserve(route)
        decision = plan['gates'][0]['decision']
        self.assertEqual(decision['default'], 'cover-all-candidates')
        self.assertTrue(decision['can_issue_now'])
        self.assertEqual(decision['default_grade'], 'heavy')
        self.assertTrue(plan['gates'][0]['manual_allowed'])
        # The public readiness projection says it can issue now on the cover
        # grade and still names the light observation alternative.
        readiness = d.s.call('pallet', 'readiness', plan='P')['data']
        gate = readiness['segments'][0]['gate']
        self.assertEqual(gate['default_grade'], 'heavy')
        self.assertEqual(gate['decision']['alternatives'][0]['path'], 'wait-stop-evidence')
        # Default issue (no explicit grade) safely covers both possibilities.
        record = d.s.issue(1)
        self.assertEqual(record['grade'], 'heavy')
        self.assertEqual(record['grade_source'], 'covering')
        self.assertEqual(record['weight_candidates'], [2399, 2401])
        d.arrive_record(record)
        self.assertEqual(self.state()['pallet:B']['position'], 'Q')
        self.assertEqual(self.state()['component:M/drive']['cycles'],
                         {'east|light': 1, 'east|heavy': 3})
        # Heavy scope reached its threshold: the heavy limit work order is accepted,
        # and the batch still has both correction candidates.
        wo = d.s.call('machine', 'work-order', order='WO-HEAVY', machine='M',
                      direction='east', grade='heavy')
        self.assertEqual(wo['status'], 'accepted')
        self.assertEqual(self.state()['order:WO-HEAVY']['scope'], 'east|heavy')
        self.assertEqual(self.state()['batch:G']['corrections'], [-1, 1])
        self.assert_reconciled()

    def test_manual_m_light_observation_converges_and_heavy_order_rejected(self):
        d = Drill(self.db, 'decision-light')
        route = d.build(m_manual=True, m_components={'drive': 3, 'brake': 3},
                        n_weighing=False, seed_m={'east|light': 1, 'east|heavy': 2})
        d.weigh_shared()
        d.reserve(route)
        # The real stop observation is the light grade (B actually 2399).
        ev = d.evidence('GE-LIGHT', 'B', 'G', 1, grade='light')
        self.assertEqual(ev['data']['corrections_after'], [-1])
        self.assertTrue(ev['data']['converged'])
        record = d.s.issue(1)
        self.assertEqual(record['grade'], 'light')
        self.assertEqual(record['grade_source'], 'auto')
        d.arrive_record(record)
        self.assertEqual(self.state()['pallet:B']['position'], 'Q')
        self.assertEqual(self.state()['component:M/drive']['cycles'],
                         {'east|light': 2, 'east|heavy': 2})
        wo = d.s.call('machine', 'work-order', order='WO-HEAVY-LATE', machine='M',
                      direction='east', grade='heavy', status='rejected')
        self.assertEqual(wo['reason'], 'WORK_ORDER_NOT_DUE')
        self.assertEqual(self.state()['batch:G']['corrections'], [-1])
        self.assertNotIn('order:WO-HEAVY-LATE', self.state())
        self.assert_reconciled()

    def test_explicit_manual_grade_must_cover_all_candidates(self):
        d = Drill(self.db, 'explicit-manual')
        route = d.build(m_manual=True, m_components={'drive': 3, 'brake': 3},
                        n_weighing=False, seed_m={'east|light': 1, 'east|heavy': 2})
        d.weigh_shared()
        d.reserve(route)
        # Light cannot cover the 2401 possibility: explicit choice refused.
        bad = d.s.call('pallet', 'issue', plan='P', revision=1, segment=1, grade='light',
                       status='rejected')
        self.assertEqual(bad['reason'], 'GRADE_NOT_COVERING')
        self.assertEqual(bad['detail']['required_mass'], 2401)
        self.assertEqual(self.state()['pallet:B']['position'], 'U')
        self.assertIsNone(self.state()['plan:P']['active'])
        # Explicit heavy is a manual selection, recorded as such without
        # treating it as a weight observation.
        record = d.s.call('pallet', 'issue', plan='P', revision=1, segment=1,
                           grade='heavy')['data']
        self.assertEqual(record['grade'], 'heavy')
        self.assertEqual(record['grade_source'], 'manual')
        d.arrive_record(record)
        wo = d.s.call('machine', 'work-order', order='WO-EXPLICIT', machine='M',
                      direction='east', grade='heavy')
        self.assertEqual(wo['status'], 'accepted')
        self.assertEqual(self.state()['batch:G']['corrections'], [-1, 1])
        self.assert_reconciled()

    def test_conflicting_supplementary_evidence_is_rolled_back(self):
        d = Drill(self.db, 'conflict')
        route = d.build()
        d.weigh_shared()
        d.reserve(route)
        d.evidence('GE-HEAVY', 'B', 'G', 1, grade='heavy')
        self.assertEqual(self.state()['batch:G']['corrections'], [1])
        clash = d.evidence('GE-LIGHT-CONFLICT', 'B', 'G', 1, grade='light',
                           source='other-grader', status='rejected')
        self.assertEqual(clash['reason'], 'EVIDENCE_INCOMPATIBLE')
        self.assertEqual(clash['detail']['surviving_corrections'], [])
        state = self.state()
        self.assertEqual(state['batch:G']['corrections'], [1])
        self.assertIn('grade-evidence:GE-HEAVY', state)
        self.assertNotIn('grade-evidence:GE-LIGHT-CONFLICT', state)
        # Prior evidence and the later confirmed arrival remain valid.
        record = d.s.issue(1)
        d.arrive_record(record)
        self.assertEqual(self.state()['pallet:B']['position'], 'Q')
        self.assertEqual(self.state()['component:M/drive']['cycles'], {'east|heavy': 1})
        self.assert_reconciled()

    def test_evidence_binding_and_feature_gate(self):
        d = Drill(self.db, 'binding')
        route = d.build()
        d.weigh_shared()
        d.reserve(route)
        # Stale machine generation is not adoptable.
        stale = d.evidence('GE-STALE', 'B', 'G', 1, grade='heavy', generation=9,
                           status='rejected')
        self.assertEqual(stale['reason'], 'STALE_GENERATION')
        self.assertNotIn('grade-evidence:GE-STALE', self.state())
        # Wrong pending segment / board binding.
        wrong_segment = d.evidence('GE-SEG', 'B', 'G', 2, grade='heavy', status='rejected')
        self.assertEqual(wrong_segment['reason'], 'EVIDENCE_BINDING')
        # Batch must contain the board's currently bound vehicle.  Register a
        # separate vehicle for the decoy batch (a vehicle belongs to one slip).
        d.s.call('pallet', 'register', source='训练', revision=1,
                 vehicle={'id': 'VX', 'size': fixtures.CAR})
        d.s.call('pallet', 'weigh', batch='GX',
                 items=[{'vehicle': 'VX', 'reading': 1800}], corrections=[0])
        wrong_batch = d.evidence('GE-BATCH', 'B', 'GX', 1, grade='heavy', status='rejected')
        self.assertEqual(wrong_batch['reason'], 'EVIDENCE_BINDING')
        # The machine-group alias is wired to the same acceptance logic, and a
        # machine without the feature rejects evidence.
        d.s.call('machine', 'register', machine='X', model='X', components={'drive': 10},
                 directions=['east'], grades=LOADED_GRADES)
        disabled = d.s.call('machine', 'grade-evidence', observation='GE-X', machine='X',
                            board='B', batch='G', plan='P', segment=1, direction='east',
                            grade='heavy', generation=1, components={'drive': 1},
                            source='x', status='rejected')
        self.assertEqual(disabled['reason'], 'WEIGHING_DISABLED')
        # Evidence cannot substitute for clearance: with the bay left cleared
        # already in this helper, prove issue still requires its own gates via
        # the normal rejected-without-evidence path (already covered) and that
        # registering evidence creates no instruction.
        d.evidence('GE-OK', 'B', 'G', 1, grade='heavy')
        self.assertIsNone(self.state()['plan:P']['active'])
        self.assert_reconciled()

    def test_old_unweighed_vehicle_on_enabled_machine_uses_registered_rule(self):
        d = Drill(self.db, 'oldcar')
        route = d.build()
        # No weigh slip at all: the registered fixed mass 2400 selects light
        # under the original rule and the old flow proceeds unchanged.
        plan = d.reserve(route)
        self.assertEqual(plan['gates'][0]['state'], 'fixed')
        self.assertEqual(plan['gates'][0]['default_grade'], 'light')
        record = d.s.issue(1)
        self.assertEqual(record['grade'], 'light')
        self.assertEqual(record['grade_source'], 'registered')
        d.arrive_record(record)
        self.assertEqual(self.state()['component:M/drive']['cycles'], {'east|light': 1})
        self.assert_reconciled()

    def test_evidence_cannot_replace_clearance_issue_or_arrival(self):
        d = Drill(self.db, 'no-clear')
        route = d.build(clear=False)  # outer door left open after prepare
        d.weigh_shared()
        d.reserve(route)
        d.evidence('GE-B', 'B', 'G', 1, grade='heavy')
        # Evidence converged the batch, but no exit/witness clearance exists:
        # issue is still refused on the bay gate before the grade gate.
        rejected = d.s.call('pallet', 'issue', plan='P', revision=1, segment=1,
                           status='rejected')
        self.assertEqual(rejected['reason'], 'CLEARANCE_REQUIRED')
        self.assertEqual(self.state()['pallet:B']['position'], 'U')
        self.assertIsNone(self.state()['plan:P']['active'])
        self.assert_reconciled()

    def test_json_command_entry_full_drill(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / 'cli.sqlite'
        req_dir = Path(tmp.name) / 'req'
        req_dir.mkdir()
        counter = {'n': 0}

        def cli(group, action, payload, expect_exit=0, actor='duty'):
            counter['n'] += 1
            rid = f'cli-{counter["n"]:03d}'
            envelope = {'id': rid, 'actor': actor, 'time': counter['n'],
                        'expected': {}, 'data': payload}
            req_file = req_dir / f'{rid}.json'
            req_file.write_text(json.dumps(envelope, ensure_ascii=False), encoding='utf-8')
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main.main(['--db', str(db_path), group, action, str(req_file)])
            self.assertEqual(code, expect_exit, buf.getvalue())
            return json.loads(buf.getvalue())

        # init is a top-level group without a request file.
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli_main.main(['--db', str(db_path), 'init']), 0)
        self.assertTrue(json.loads(buf.getvalue())['status'] == 'accepted')
        cli('pallet', 'configure', drill_graph())
        cli('machine', 'register', dict(machine='M', model='M',
                                        components={'drive': 60, 'brake': 60},
                                        directions=['east', 'west'], grades=LOADED_GRADES,
                                        weighing=True, manual_grade=False))
        cli('machine', 'register', dict(machine='N', model='N',
                                        components={'drive': 60, 'brake': 60},
                                        directions=['east', 'west'], grades=LOADED_GRADES,
                                        weighing=True, manual_grade=False))
        cli('machine', 'register', dict(machine='cont', model='cont',
                                       components={'drive': 60, 'brake': 60},
                                       directions=['east', 'west', 'up', 'down'],
                                       grades=CONT_GRADES))
        cli('pallet', 'register', fixtures.registration('A', 'T', 'VA'))
        cli('pallet', 'register', fixtures.registration('B', 'U', 'VB'))
        cli('bay', 'open-session', dict(session='S', kind='retrieve', vehicle='VA',
                                        board='A', requester='owner', attendant='duty'))
        cli('bay', 'door', dict(session='S', side='outer', state='closed'))
        cli('bay', 'door', dict(session='S', side='outer', state='open', purpose='prepare'))
        cli('bay', 'exit', dict(session='S', opening=1), actor='porter')
        # witness needs the exit evidence id from the ledger.
        db = Store(db_path)
        exit_id = db.state()['session:S']['exit']['evidence']
        db.db.close()
        cli('bay', 'witness', dict(session='S', opening=1, exit_id=exit_id), actor='observer')
        cli('bay', 'door', dict(session='S', side='outer', state='closed'))
        cli('bay', 'door', dict(session='S', side='outer', state='locked'))
        cli('pallet', 'weigh', dict(batch='G',
                                    items=[{'vehicle': 'VA', 'reading': 1800},
                                           {'vehicle': 'VB', 'reading': 1800}],
                                    corrections=[-1, 1]))
        reserve = cli('pallet', 'reserve', dict(plan='P', kind='retrieve', vehicle='VA',
                                                target='H', session='S', config_version=1))
        self.assertEqual(reserve['data']['gates'][0]['state'], 'uncertain')
        refused = cli('pallet', 'issue', dict(plan='P', revision=1, segment=1), expect_exit=2)
        self.assertEqual(refused['reason'], 'GRADE_UNCERTAIN')
        cli('pallet', 'grade-evidence', dict(
            observation='CLI-GE', machine='M', board='B', batch='G', plan='P', segment=1,
            direction='east', grade='heavy', generation=1,
            components={'drive': 1, 'brake': 1}, source='stop-auto'))
        issued = cli('pallet', 'issue', dict(plan='P', revision=1, segment=1))
        self.assertEqual(issued['data']['grade'], 'heavy')
        arrival_data = fixtures.arrival(issued['data'], 'cli-arrival-B')
        arrived = cli('pallet', 'arrive', arrival_data)
        self.assertEqual(arrived['data']['position'], 'Q')
        # Show through the same JSON entry exposes the converged batch.
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli_main.main(['--db', str(db_path), 'pallet', 'show']), 0)
        shown = json.loads(buf.getvalue())
        self.assertEqual(shown['entities']['batch:G']['corrections'], [1])
        self.assertTrue(audit.reconcile(Store(db_path))['ok'])


if __name__ == '__main__':
    unittest.main()
