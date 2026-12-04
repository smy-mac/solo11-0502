import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from carpark import audit, fixtures, store
from carpark.__main__ import main

LIMIT = fixtures.LIMIT


def graph(carrier=False):
    """八节点训练图：A 的取车路线 T→J→U→L→H，B 占 U 只去 Q，空板 C 占 L 可去 V 或 W。"""
    nodes = {n: {'limit': LIMIT, 'level': 1 if n in ('T', 'U', 'Q') else 0,
                 'kind': 'bay' if n == 'H' else 'carrier' if n in ('V', 'W')
                 else 'buffer' if n == 'Q' else 'storage'}
             for n in 'TJULHQVW'}
    nodes['V']['machine'] = 'N'
    nodes['W']['machine'] = 'R'
    links = [('TJ', 'T', 'J', 'M', 'east'), ('JU', 'J', 'U', 'M', 'east'),
             ('UQ', 'U', 'Q', 'P', 'east'), ('UL', 'U', 'L', 'lift', 'down'),
             ('LH', 'L', 'H', 'G', 'east'), ('LV', 'L', 'V', 'N', 'east'),
             ('LW', 'L', 'W', 'R', 'east')]
    edges = [dict(id=i, src=a, dst=b, machine=m, direction=d, limit=LIMIT) for i, a, b, m, d in links]
    if carrier:
        edges[0]['carrier'] = 'U'
    recovery = [dict(id='TJ-safe', original='TJ', src='inside:TJ', dst='J',
                     machine='M', direction='east', limit=LIMIT)]
    return dict(nodes=nodes, edges=edges, recovery=recovery, source='并行训练拓扑')


def equipment(name, threshold=60):
    return dict(machine=name, model='合成-' + name,
                components={'drive': threshold, 'brake': threshold},
                directions=['down'] if name == 'lift' else ['east'],
                grades=[dict(id='empty', loaded=False, max_mass=1000),
                        dict(id='loaded', loaded=True, max_mass=4200)])


def segment(steps, board, dst):
    return next(n for n, s in enumerate(steps, 1) if s['board'] == board and s['dst'] == dst)


def start(s, carrier=False):
    s.call('pallet', 'configure', **graph(carrier))
    for name in ('M', 'P', 'lift', 'G', 'R'):
        s.call('machine', 'register', **equipment(name))
    # N 的空载档只剩一次循环，R 有余量
    s.call('machine', 'register', **equipment('N', 1))
    s.call('pallet', 'register', **fixtures.registration('A', 'T', 'VA'))
    s.call('pallet', 'register', **fixtures.registration('B', 'U'))
    s.call('pallet', 'register', **fixtures.registration('C', 'L'))
    s.call('bay', 'open-session', session='S', kind='retrieve', vehicle='VA', board='A',
           requester='owner', attendant='duty')
    return dict(session='S', kind='retrieve', vehicle='VA', target='H', config_version=1)


def prepared(s, carrier=False):
    route = start(s, carrier)
    s.prepare()
    s.clear()
    plan = s.call('pallet', 'reserve', plan='P', parallel=True, **route)['data']
    return plan['steps']


def run_segment(s, steps, board, dst, revision=1):
    record = s.call('pallet', 'issue', plan='P', revision=revision,
                    segment=segment(steps, board, dst))['data']
    s.arrive(record)
    return record


def handover(s):
    s.door('inner', 'closed')
    s.door('inner', 'locked')
    s.call('bay', 'release', session='S')
    s.door('outer', 'closed')
    s.door('outer', 'open', 'collect')
    s.call('bay', 'collect', session='S', vehicle='VA', board='A', recipient='owner',
           receipt='pickup-VA')


class ParallelDispatch(unittest.TestCase):
    def database(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'ledger.sqlite'
        db = store.Store(path)
        self.addCleanup(db.db.close)
        db.init()
        return path, db

    def test_parallel_dispatch_out_of_order_arrival(self):
        path, db = self.database()
        s = fixtures.Scenario(db, 'par')
        steps = prepared(s)
        self.assertEqual([(x['board'], x['dst']) for x in steps],
                         [('A', 'J'), ('B', 'Q'), ('A', 'U'), ('C', 'V'), ('A', 'L'), ('A', 'H')])
        # 签发时已选定 C→V 并据此保留 N：承诺是可查询的事实
        lock = db.state()['lock:machine:N']
        self.assertEqual(lock['plan'], 'P')
        self.assertEqual(lock['evidence'], 'par-' + str(lock['time']))
        self.assertNotIn('lock:machine:R', db.state())
        seg_a1, seg_b = segment(steps, 'A', 'J'), segment(steps, 'B', 'Q')
        # 同一轮清场内先发 A 的 T→J，再发 B 的 U→Q，中间不等实到
        first = s.call('pallet', 'issue', plan='P', revision=1, segment=seg_a1)['data']
        second = s.call('pallet', 'issue', plan='P', revision=1, segment=seg_b)['data']
        # 两块板都在途：各自的指令、占用保护和最后可信位置都能分清
        view = audit.show(db, 'pallet')['entities']
        self.assertEqual(view['plan:P']['active'], [first['instruction'], second['instruction']])
        self.assertEqual(view['plan:P']['done'], [])
        self.assertEqual(view['instruction:' + first['instruction']]['step']['machine'], 'M')
        self.assertEqual(view['instruction:' + second['instruction']]['step']['machine'], 'P')
        self.assertEqual(view['pallet:A']['unknown'],
                         {'instruction': first['instruction'], 'coverage': ['J', 'T'], 'last_trusted': 'T'})
        self.assertEqual(view['pallet:B']['unknown']['coverage'], ['Q', 'U'])
        self.assertEqual(view['pallet:B']['unknown']['last_trusted'], 'U')
        # U 已查不到稳定占位，但 B 未到 Q 前仍不能当作空位
        self.assertIsNone(view['pallet:B']['position'])
        probe = s.call('pallet', 'register', status='rejected', **fixtures.registration('X', 'U'))
        self.assertEqual(probe['reason'], 'POSITION_BLOCKED')
        # 后发的 B 先报到 Q：只给 P 计一次，M 仍在运行
        arrival_b = s.arrive(second)
        self.assertEqual(db.state()['component:P/drive']['cycles'], {'east|empty': 1})
        self.assertEqual(db.state()['component:M/drive']['cycles'], {})
        self.assertEqual(db.state()['machine:M']['active'], 'instruction:' + first['instruction'])
        plan = db.state()['plan:P']
        self.assertEqual((plan['done'], plan['active'], plan['cursor']), ([seg_b], [first['instruction']], 1))
        # 关账重开
        db.db.close()
        db = store.Store(path)
        self.addCleanup(db.db.close)
        s.store = db
        self.assertEqual(db.state()['pallet:B']['position'], 'Q')
        # 重送 B 的同一物理回执：返回原裁定，不再计次
        resent = s.call('pallet', 'arrive', **fixtures.arrival(second, 'arrival:' + second['instruction']))
        self.assertEqual(resent['seq'], arrival_b['seq'])
        self.assertEqual(db.state()['component:P/drive']['cycles'], {'east|empty': 1})
        # 用 B 的指令身份报 A 到 J：拒绝，不改变任何实位
        forged = fixtures.arrival(second, 'forged-j') | {'board': 'A', 'src': 'T', 'dst': 'J'}
        s.call('pallet', 'arrive', status='rejected', **forged)
        self.assertIsNone(db.state()['pallet:A']['position'])
        self.assertEqual(db.state()['pallet:B']['position'], 'Q')
        # B 已到 Q、A 仍在 T→J 途中：N 已承诺给本单，检修试车被拒绝
        trial = s.call('machine', 'start-test', machine='N', test='TN', direction='east',
                       grade='empty', status='rejected')
        self.assertEqual(trial['reason'], 'RESOURCE_COMMITTED')
        # A 的正确回执随后仍能入账
        s.arrive(first)
        self.assertEqual(db.state()['pallet:A']['position'], 'J')
        self.assertEqual(db.state()['component:M/drive']['cycles'], {'east|loaded': 1})
        # 此时才具备 A 发往 U 的起点和目的位条件
        run_segment(s, steps, 'A', 'U')
        # C 尚未移出 L 时，不能继续发往 L
        blocked = s.call('pallet', 'issue', plan='P', revision=1,
                         segment=segment(steps, 'A', 'L'), status='rejected')
        self.assertEqual(blocked['reason'], 'POSITION_BLOCKED')
        # N 的最后一次循环留给 C，C 实占 V
        run_segment(s, steps, 'C', 'V')
        self.assertEqual(db.state()['component:N/drive']['cycles'], {'east|empty': 1})
        self.assertEqual(db.state()['pallet:C']['position'], 'V')
        run_segment(s, steps, 'A', 'L')
        # 原流程开内门、确认 A 到 H、实交给领取人
        s.door('inner', 'closed')
        s.door('inner', 'open')
        run_segment(s, steps, 'A', 'H')
        self.assertEqual(db.state()['plan:P']['status'], 'completed')
        handover(s)
        state = audit.show(db)['entities']
        self.assertEqual(state['vehicle:VA']['position'], 'outside')
        self.assertEqual((state['pallet:A']['position'], state['pallet:A']['vehicle']), ('H', None))
        self.assertEqual(state['pallet:B']['position'], 'Q')
        self.assertEqual(state['pallet:C']['position'], 'V')
        self.assertFalse(any(k.startswith('lock:') for k in state))
        self.assertTrue(audit.reconcile(db)['ok'])

    def test_parallel_carrier_waits_for_actual_arrival(self):
        _, db = self.database()
        s = fixtures.Scenario(db, 'car')
        steps = prepared(s, carrier=True)
        # 对照图：T→J 必经载台 U。先发 B，即使 M 空闲也必须拒发 A
        move_b = s.call('pallet', 'issue', plan='P', revision=1,
                        segment=segment(steps, 'B', 'Q'))['data']
        self.assertIsNone(db.state()['machine:M']['active'])
        refused = s.call('pallet', 'issue', plan='P', revision=1,
                         segment=segment(steps, 'A', 'J'), status='rejected')
        self.assertEqual(refused['reason'], 'POSITION_BLOCKED')
        # B 实到 Q 后才能使用该载台
        s.arrive(move_b)
        first = s.call('pallet', 'issue', plan='P', revision=1,
                       segment=segment(steps, 'A', 'J'))['data']
        s.arrive(first)
        for board, dst in (('A', 'U'), ('C', 'V'), ('A', 'L')):
            run_segment(s, steps, board, dst)
        s.door('inner', 'closed')
        s.door('inner', 'open')
        run_segment(s, steps, 'A', 'H')
        handover(s)
        self.assertEqual(audit.show(db)['entities']['pallet:C']['position'], 'V')
        self.assertTrue(audit.reconcile(db)['ok'])

    def test_parallel_fault_seals_only_its_instruction(self):
        _, db = self.database()
        s = fixtures.Scenario(db, 'flt')
        steps = prepared(s)
        first = s.call('pallet', 'issue', plan='P', revision=1,
                       segment=segment(steps, 'A', 'J'))['data']
        second = s.call('pallet', 'issue', plan='P', revision=1,
                        segment=segment(steps, 'B', 'Q'))['data']
        # 两条首段均已发出时报告 M 当前作业故障
        s.call('machine', 'fault', machine='M', fault='F', direction='east', grade='loaded',
               generation=first['generation'], components=first['components'], description='并行训练停机')
        state = db.state()
        # M 的旧指令封存，A 仍保有 T、J 的未知覆盖和故障处理所需的保护
        self.assertEqual(state['instruction:' + first['instruction']]['status'], 'sealed')
        self.assertEqual(state['pallet:A']['unknown']['coverage'], ['J', 'T'])
        self.assertEqual(state['pallet:A']['unknown']['last_trusted'], 'T')
        self.assertEqual(state['plan:P']['status'], 'frozen')
        self.assertEqual(state['lock:machine:M']['plan'], 'P')
        self.assertEqual(state['lock:node:J']['plan'], 'P')
        # B 的真实回执仍把它记到 Q 并结清 P 的这一次动作
        s.arrive(second)
        self.assertEqual(db.state()['pallet:B']['position'], 'Q')
        self.assertEqual(db.state()['component:P/drive']['cycles'], {'east|empty': 1})
        self.assertEqual(db.state()['plan:P']['done'], [segment(steps, 'B', 'Q')])
        # 封存指令原本的到 J 回执：拒绝，且不撤销 B 的落位或释放 A 的保护
        late = s.call('pallet', 'arrive', status='rejected', **fixtures.arrival(first, 'late-j'))
        self.assertEqual(late['reason'], 'INSTRUCTION_NOT_OPEN')
        state = db.state()
        self.assertEqual(state['pallet:B']['position'], 'Q')
        self.assertIsNone(state['pallet:A']['position'])
        self.assertEqual(state['pallet:A']['unknown']['coverage'], ['J', 'T'])
        self.assertEqual(state['lock:machine:M']['plan'], 'P')
        # 现有故障定位与受控恢复入口仍对 A 开放
        s.call('machine', 'work-order', order='W', machine='M', direction='east',
               grade='loaded', fault='F')
        s.call('machine', 'repair', order='W', component='drive', replacement=True, report='并行训练维修')
        for index, source in enumerate(('display', 'survey')):
            s.call('machine', 'locate', actor='spotter%d' % index, fault='F',
                   instruction=first['instruction'], round=2, candidate='inside:TJ', source=source)
        loc = db.state()['fault:F']['location_version']
        s.call('machine', 'trial', actor='tester', order='W', trial='TR', direction='east',
               grade='loaded', passed=True, method='bench', report='并行台架')
        s.call('machine', 'reinstate', order='W', trial='TR')
        recovery = s.call('pallet', 'recover', fault='F', edge='TJ-safe', location_version=loc)['data']
        s.arrive(recovery)
        state = db.state()
        self.assertEqual(state['pallet:A']['position'], 'J')
        self.assertEqual(state['fault:F']['status'], 'closed')
        self.assertEqual(state['plan:P']['status'], 'frozen')
        # 恢复从账上已成立的实位继续：B 保持在 Q，不被送回 U 重做
        new_steps = s.call('pallet', 'resume', plan='P', revision=1)['data']['steps']
        self.assertTrue(all(x['board'] != 'B' for x in new_steps))
        self.assertEqual(db.state()['pallet:B']['position'], 'Q')
        for board, dst in (('A', 'U'), ('C', 'V'), ('A', 'L')):
            run_segment(s, new_steps, board, dst, revision=2)
        s.door('inner', 'closed')
        s.door('inner', 'open')
        run_segment(s, new_steps, 'A', 'H', revision=2)
        handover(s)
        state = audit.show(db)['entities']
        self.assertEqual(state['vehicle:VA']['position'], 'outside')
        self.assertEqual(state['pallet:B']['position'], 'Q')
        self.assertEqual(state['pallet:C']['position'], 'V')
        self.assertTrue(audit.reconcile(db)['ok'])

    def test_parallel_cancel_keeps_only_inflight_protection(self):
        _, db = self.database()
        s = fixtures.Scenario(db, 'can')
        steps = prepared(s)
        first = s.call('pallet', 'issue', plan='P', revision=1,
                       segment=segment(steps, 'A', 'J'))['data']
        s.call('pallet', 'cancel', plan='P')
        state = db.state()
        self.assertEqual(state['plan:P']['status'], 'cancelled')
        self.assertEqual(state['lock:machine:M']['plan'], 'P')
        self.assertNotIn('lock:machine:N', state)
        s.arrive(first)
        state = db.state()
        self.assertEqual(state['pallet:A']['position'], 'J')
        self.assertFalse(any(k.startswith('lock:') for k in state))
        self.assertTrue(audit.reconcile(db)['ok'])

    def test_legacy_plan_without_parallel_flag_follows_serial_flow(self):
        _, db = self.database()
        s = fixtures.Scenario(db, 'leg')
        route = start(s)
        s.prepare()
        s.clear()
        plan = s.call('pallet', 'reserve', plan='P', **route)['data']
        # 模拟并行发令引入之前写下的旧账：计划实体没有 parallel 键
        db.db.execute("UPDATE entity SET data=json_remove(data,'$.parallel') WHERE key='plan:P'")
        db.db.commit()
        steps = plan['steps']
        first = s.call('pallet', 'issue', plan='P', revision=1, segment=1)['data']
        # 旧流程：游标未走完时下一段发不出去
        waiting = s.call('pallet', 'issue', plan='P', revision=1, segment=2, status='rejected')
        self.assertEqual(waiting['reason'], 'PLAN_NOT_READY')
        s.arrive(first)
        second = s.call('pallet', 'issue', plan='P', revision=1, segment=2)['data']
        s.arrive(second)
        self.assertEqual(db.state()['pallet:A']['position'], 'J')
        self.assertEqual(db.state()['pallet:B']['position'], 'Q')

    def test_cli_parallel_reserve_issue_and_arrive(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'cli.sqlite'
        db = store.Store(path)
        db.init()
        s = fixtures.Scenario(db, 'cli')
        route = start(s)
        s.prepare()
        s.clear()
        db.db.close()
        clock = [s.time]

        def cli(group, action, **data):
            clock[0] += 1
            request = Path(directory.name) / ('req-%d.json' % clock[0])
            request.write_text(json.dumps(
                dict(id='cli-%d' % clock[0], actor='operator', time=clock[0], expected={}, data=data),
                ensure_ascii=False), encoding='utf-8')
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(['--db', str(path), group, action, str(request)])
            return code, json.loads(out.getvalue())

        code, plan = cli('pallet', 'reserve', plan='P', parallel=True, **route)
        self.assertEqual((code, plan['status'], plan['data']['active']), (0, 'accepted', []))
        steps = plan['data']['steps']
        code, first = cli('pallet', 'issue', plan='P', revision=1, segment=segment(steps, 'A', 'J'))
        self.assertEqual((code, first['status']), (0, 'accepted'))
        code, second = cli('pallet', 'issue', plan='P', revision=1, segment=segment(steps, 'B', 'Q'))
        self.assertEqual((code, second['status']), (0, 'accepted'))
        code, arrival_b = cli('pallet', 'arrive', **fixtures.arrival(second['data'], 'arrival:cli-b'))
        self.assertEqual((code, arrival_b['status']), (0, 'accepted'))
        code, arrival_a = cli('pallet', 'arrive', **fixtures.arrival(first['data'], 'arrival:cli-a'))
        self.assertEqual((code, arrival_a['status']), (0, 'accepted'))
        check = store.Store(path)
        self.addCleanup(check.db.close)
        state = check.state()
        self.assertEqual(state['pallet:B']['position'], 'Q')
        self.assertEqual(state['pallet:A']['position'], 'J')
        self.assertEqual(state['plan:P']['done'],
                         sorted([segment(steps, 'A', 'J'), segment(steps, 'B', 'Q')]))
        self.assertTrue(audit.reconcile(check)['ok'])


if __name__ == '__main__':
    unittest.main()
