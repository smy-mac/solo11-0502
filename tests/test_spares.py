import tempfile
import threading
import unittest
from pathlib import Path

from carpark import audit, fixtures, store

LIMIT = [6000, 2600, 2600, 4200]


def drill_graph():
    nodes = {key: {'limit': LIMIT, 'level': 0, 'kind': kind}
             for key, kind in (('H', 'bay'), ('X', 'storage'), ('Y', 'storage'))}
    edges = [dict(id='HX', src='H', dst='X', machine='slideM', direction='west', limit=LIMIT),
             dict(id='XH', src='X', dst='H', machine='slideM', direction='east', limit=LIMIT),
             dict(id='HY', src='H', dst='Y', machine='slideN', direction='west', limit=LIMIT),
             dict(id='YH', src='Y', dst='H', machine='slideN', direction='east', limit=LIMIT)]
    return dict(nodes=nodes, edges=edges, recovery=[], source='周转件演练拓扑')


def equipment(name, rotating):
    return dict(machine=name, model='合成-' + name, components={'drive': 60, 'brake': 60},
                directions=['east', 'west'], rotating=rotating,
                grades=[dict(id='empty', loaded=False, max_mass=1000),
                        dict(id='loaded', loaded=True, max_mass=4200)])


def spare(serial, component='brake', direction='east', grade='loaded', threshold=2, cycles=0):
    return dict(spare=serial, component=component, direction=direction, grade=grade,
                threshold=threshold, cycles=cycles, source='检修档-' + serial)


class RotatingSpares(unittest.TestCase):
    def database(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'ledger.sqlite'
        db = store.Store(path)
        self.addCleanup(db.db.close)
        db.init()
        return path, db

    def bootstrap(self, s, machine, serial, order):
        s.call('machine', 'work-order', order=order, machine=machine, direction='east', grade='loaded')
        s.call('machine', 'spare-claim', order=order, spare=serial)
        s.call('machine', 'spare-install', order=order, component='brake', report='初装' + serial)
        s.call('machine', 'trial', actor='tester', order=order, trial=order + '-T', direction='east',
               grade='loaded', passed=True, method='isolated', report='独立装配试验')
        s.call('machine', 'reinstate', order=order, trial=order + '-T')

    def door(self, s, ss, side, state, purpose=None):
        return s.call('bay', 'door', session=ss, side=side, state=state, purpose=purpose)

    def clear(self, s, ss):
        opening = s.store.state()['bay:H']['opening']
        event = s.call('bay', 'exit', actor='porter', session=ss, opening=opening)
        s.call('bay', 'witness', actor='observer', session=ss, opening=opening,
               exit_id=event['data']['exit']['evidence'])
        self.door(s, ss, 'outer', 'closed')
        self.door(s, ss, 'outer', 'locked')

    def open_retrieve(self, s, ss, plan, vehicle, board):
        s.call('bay', 'open-session', session=ss, kind='retrieve', vehicle=vehicle, board=board,
               requester='owner', attendant='duty')
        self.door(s, ss, 'outer', 'closed')
        self.door(s, ss, 'outer', 'open', 'prepare')
        s.call('pallet', 'reserve', plan=plan, kind='retrieve', vehicle=vehicle, target='H',
               session=ss, config_version=1)
        self.clear(s, ss)

    def collect_and_close(self, s, ss, vehicle, board, receipt):
        self.door(s, ss, 'inner', 'closed')
        self.door(s, ss, 'inner', 'locked')
        s.call('bay', 'release', session=ss)
        self.door(s, ss, 'outer', 'closed')
        self.door(s, ss, 'outer', 'open', 'collect')
        s.call('bay', 'collect', session=ss, vehicle=vehicle, board=board, recipient='owner', receipt=receipt)
        self.door(s, ss, 'outer', 'closed')
        self.door(s, ss, 'outer', 'locked')
        s.call('bay', 'close-session', session=ss)

    def test_cycles_follow_the_physical_spare(self):
        path, db = self.database()
        s = fixtures.Scenario(db, 'drill')
        s.call('pallet', 'configure', **drill_graph())
        for name in ('slideM', 'slideN'):
            s.call('machine', 'register', **equipment(name, ['brake']))
        s.call('machine', 'spare-register', **spare('R', threshold=2))
        s.call('machine', 'spare-register', **spare('Q', threshold=5))
        self.bootstrap(s, 'slideM', 'R', 'WM1')
        self.bootstrap(s, 'slideN', 'Q', 'WN1')
        s.call('pallet', 'register', **fixtures.registration('A', 'X', 'VA'))
        # 装有 R 的 slideM 通过正常发令和实到完成一次带载动作
        self.open_retrieve(s, 'S1', 'P1', 'VA', 'A')
        self.door(s, 'S1', 'inner', 'closed')
        self.door(s, 'S1', 'inner', 'open')
        rec_m = s.call('pallet', 'issue', plan='P1', revision=1, segment=1)['data']
        arrived_m = s.call('pallet', 'arrive', **fixtures.arrival(rec_m, 'arrival:' + rec_m['instruction']))
        self.assertEqual(db.state()['spare:R']['cycles'], {'east|loaded': 1})
        self.collect_and_close(s, 'S1', 'VA', 'A', 'pickup-VA')
        # slideN 上一只组件 Q 的用量：把 VB 经 H 存到 Y
        s.call('pallet', 'register', source='合成车板', revision=1, vehicle={'id': 'VB', 'size': fixtures.CAR})
        s.call('bay', 'open-session', session='S2', kind='store', vehicle='VB', board='A',
               requester='owner', attendant='duty')
        self.door(s, 'S2', 'outer', 'closed')
        self.door(s, 'S2', 'outer', 'open')
        state = db.state()
        s.call('pallet', 'load', session='S2', vehicle='VB', board='A', receipt='load-VB',
               expected={'vehicle:VB': state['vehicle:VB']['version'],
                         'pallet:A': state['pallet:A']['version']})
        self.clear(s, 'S2')
        s.call('pallet', 'reserve', plan='P2', kind='store', vehicle='VB', target='Y',
               session='S2', config_version=1)
        self.door(s, 'S2', 'inner', 'closed')
        self.door(s, 'S2', 'inner', 'open')
        rec2 = s.call('pallet', 'issue', plan='P2', revision=1, segment=1)['data']
        s.call('pallet', 'arrive', **fixtures.arrival(rec2, 'arrival:' + rec2['instruction']))
        self.door(s, 'S2', 'inner', 'closed')
        self.door(s, 'S2', 'inner', 'locked')
        s.call('bay', 'close-session', session='S2')
        self.assertEqual(db.state()['spare:Q']['cycles'], {'west|loaded': 1})
        # 换件前 N 已有的未发搬运计划
        self.open_retrieve(s, 'S3', 'P3', 'VB', 'A')
        # 停稳后拆出 Q 与 R
        s.call('machine', 'spare-remove', machine='slideN', component='brake', report='拆出Q')
        s.call('machine', 'spare-remove', machine='slideM', component='brake', report='拆出R')
        self.assertEqual(db.state()['spare:R']['status'], 'stock')
        # 安装位空缺：机构不能发运动指令
        result = s.call('machine', 'start-test', machine='slideM', test='V', direction='east',
                        grade='empty', status='rejected')
        self.assertEqual(result['reason'], 'COMPONENT_VACANT')
        # 原换件入口不能绕开序列号登记
        s.call('machine', 'work-order', order='WB', machine='slideM', direction='east', grade='loaded')
        result = s.call('machine', 'repair', order='WB', component='brake', replacement=True,
                        report='绕开登记', status='rejected')
        self.assertEqual(result['reason'], 'SERIAL_REQUIRED')
        s.call('machine', 'cancel-order', order='WB')
        # 旧计划不得凭原修订继续发令
        result = s.call('pallet', 'issue', plan='P3', revision=1, segment=1, status='rejected')
        self.assertEqual((result['reason'], result['detail']), ('PLAN_NOT_READY', 'REPAIR_REVISION'))
        # 具名工单领装 R 到 slideN；签领前可查剩余带载次数
        s.call('machine', 'work-order', order='WN2', machine='slideN', direction='east', grade='loaded')
        r = db.state()['spare:R']
        self.assertEqual(r['threshold'] - r['cycles'].get('east|loaded', 0), 1)
        s.call('machine', 'spare-claim', order='WN2', spare='R')
        s.call('machine', 'spare-install', order='WN2', component='brake', report='R转装slideN')
        r = db.state()['spare:R']
        self.assertEqual((r['status'], r['machine'], r['cycles']), ('installed', 'slideN', {'east|loaded': 1}))
        self.assertEqual(db.state()['spare:Q']['cycles'], {'west|loaded': 1})
        # 关账重开
        db.db.close()
        db = store.Store(path)
        self.addCleanup(db.db.close)
        s.store = db
        # 只有以本次装配为依据的独立匹配试验可以复役
        s.call('machine', 'trial', order='WN2', trial='WN2-self', direction='east', grade='loaded',
               passed=True, method='isolated', report='自验', status='rejected')
        s.call('machine', 'trial', actor='tester', order='WN2', trial='WN2-west', direction='west',
               grade='loaded', passed=True, method='isolated', report='方向不符')
        result = s.call('machine', 'reinstate', order='WN2', trial='WN2-west', status='rejected')
        self.assertEqual(result['reason'], 'TRIAL_SCOPE')
        s.call('machine', 'trial', actor='tester', order='WN2', trial='WN2-T', direction='east',
               grade='loaded', passed=True, method='isolated', report='独立匹配试验')
        s.call('machine', 'reinstate', order='WN2', trial='WN2-T')
        # 调度员从当前实位重签计划并完成同档搬运
        new = s.call('pallet', 'resume', plan='P3', revision=1)['data']
        self.assertEqual(new['revision'], 2)
        self.door(s, 'S3', 'inner', 'closed')
        self.door(s, 'S3', 'inner', 'open')
        rec3 = s.call('pallet', 'issue', plan='P3', revision=2, segment=1)['data']
        s.call('pallet', 'arrive', **fixtures.arrival(rec3, 'arrival:' + rec3['instruction']))
        r = db.state()['spare:R']
        self.assertEqual(r['cycles'], {'east|loaded': 2})
        self.assertEqual(db.state()['pallet:A']['position'], 'H')
        self.assertEqual([u['receipt'] for u in r['usage']],
                         ['arrival:' + rec_m['instruction'], 'arrival:' + rec3['instruction']])
        # 重送 slideM 已结的实到回执：返回原裁定，不扣 R 余额，不改实位
        again = fixtures.command(db, 'pallet', 'arrive', 'drill-resend', s.time + 1, 'receiver', {},
                                 **fixtures.arrival(rec_m, 'arrival:' + rec_m['instruction']))
        s.time += 1
        self.assertEqual(again, arrived_m)
        self.assertEqual(db.state()['spare:R']['cycles'], {'east|loaded': 2})
        self.assertEqual(db.state()['pallet:A']['position'], 'H')
        self.collect_and_close(s, 'S3', 'VB', 'A', 'pickup-VB')
        # R 用尽后拆回库房也不能作同档有余量备件
        s.call('machine', 'spare-remove', machine='slideN', component='brake', report='拆出用尽R')
        s.call('machine', 'work-order', order='WN3', machine='slideN', direction='east', grade='loaded')
        result = s.call('machine', 'spare-claim', order='WN3', spare='R', status='rejected')
        self.assertEqual(result['reason'], 'SPARE_NO_MARGIN')
        s.call('machine', 'spare-claim', order='WN3', spare='Q')
        s.call('machine', 'spare-release', order='WN3')
        s.call('machine', 'cancel-order', order='WN3')
        # 交班公开查询：R 的安装去向、逐回执计次、旧计划失效原因
        show = audit.show(db, 'machine')['entities']
        r = show['spare:R']
        self.assertEqual((r['status'], r['machine']), ('stock', None))
        self.assertEqual([h['machine'] for h in r['history'] if h['kind'] == 'installed'],
                         ['slideM', 'slideN'])
        self.assertEqual([u['machine'] for u in r['usage']], ['slideM', 'slideN'])
        plans = audit.show(db, 'pallet')['entities']
        self.assertEqual(plans['plan:P3']['status'], 'completed')
        history = audit.history(db)
        self.assertTrue(any(c['result'].get('reason') == 'PLAN_NOT_READY' and
                            c['result'].get('detail') == 'REPAIR_REVISION'
                            for c in history['commands']))
        self.assertTrue(audit.reconcile(db)['ok'])

    def test_sealed_spare_commitments(self):
        _, db = self.database()
        s = fixtures.Scenario(db, 'pool')
        s.call('machine', 'register', **equipment('slideA', ['brake', 'drive']))
        s.call('machine', 'register', **equipment('slideB', ['brake']))
        s.call('machine', 'spare-register', **spare('R', threshold=5))
        s.call('machine', 'spare-register', **spare('S', component='drive', threshold=5))
        s.call('machine', 'work-order', order='WM', machine='slideA', direction='east', grade='loaded')
        s.call('machine', 'work-order', order='WN', machine='slideB', direction='east', grade='loaded')
        # N 只能用 R：S 的安装位在 slideB 上未启用周转件
        result = s.call('machine', 'spare-claim', order='WN', spare='S', status='rejected')
        self.assertEqual(result['reason'], 'SPARE_INCOMPATIBLE')
        # 库房给 M 拣出 R 并封签，N 必须等
        s.call('machine', 'spare-claim', order='WM', spare='R')
        result = s.call('machine', 'spare-claim', order='WN', spare='R', status='rejected')
        self.assertEqual(result['reason'], 'SPARE_UNAVAILABLE')
        result = s.call('machine', 'spare-claim', order='WM', spare='S', status='rejected')
        self.assertEqual(result['reason'], 'ORDER_HAS_SPARE')
        # 公开查询分清：WM 已领定 R，WN 尚未定件而库房有货
        show = audit.show(db, 'machine')['entities']
        self.assertEqual(show['order:WM']['spare'], 'R')
        self.assertIsNone(show['order:WN']['spare'])
        self.assertEqual(show['spare:R']['status'], 'sealed')
        self.assertEqual(show['spare:S']['status'], 'stock')
        # M 释放 R 后 N 才能领
        s.call('machine', 'spare-release', order='WM')
        s.call('machine', 'spare-claim', order='WN', spare='R')
        # M 改领 S；撤单释放尚未装入的 S
        s.call('machine', 'spare-claim', order='WM', spare='S')
        s.call('machine', 'cancel-order', order='WM')
        self.assertEqual(db.state()['spare:S']['status'], 'stock')
        self.assertEqual(db.state()['order:WM']['status'], 'cancelled')
        # N 装机后撤单与释放都不能动已装入的 R
        s.call('machine', 'spare-install', order='WN', component='brake', report='装机R')
        result = s.call('machine', 'cancel-order', order='WN', status='rejected')
        self.assertEqual(result['reason'], 'ORDER_NOT_CANCELLABLE')
        result = s.call('machine', 'spare-release', order='WN', status='rejected')
        self.assertEqual(result['reason'], 'SPARE_NOT_SEALED')
        self.assertEqual(db.state()['spare:R']['status'], 'installed')
        self.assertEqual(db.state()['component:slideB/brake']['installed'], 'R')
        self.assertTrue(audit.reconcile(db)['ok'])

    def test_competing_claims_single_spare(self):
        path, db = self.database()
        s = fixtures.Scenario(db, 'race')
        s.call('machine', 'register', **equipment('slideA', ['brake']))
        s.call('machine', 'register', **equipment('slideB', ['brake']))
        s.call('machine', 'spare-register', **spare('T1', threshold=5))
        s.call('machine', 'work-order', order='WO1', machine='slideA', direction='east', grade='loaded')
        s.call('machine', 'work-order', order='WO2', machine='slideB', direction='east', grade='loaded')
        gate = threading.Barrier(2)
        results = []

        def contender(order):
            conn = store.Store(path)
            try:
                gate.wait(timeout=5)
                results.append(fixtures.command(conn, 'machine', 'spare-claim', 'claim-' + order,
                                                s.time + 1, 'storekeeper', {}, order=order, spare='T1'))
            finally:
                conn.db.close()

        workers = [threading.Thread(target=contender, args=(o,)) for o in ('WO1', 'WO2')]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(5)
        # 唯一适配件只能成就一份可执行的承诺
        self.assertEqual(sorted(r['status'] for r in results), ['accepted', 'rejected'])
        loser = next(r for r in results if r['status'] == 'rejected')
        self.assertEqual(loser['reason'], 'SPARE_UNAVAILABLE')
        show = audit.show(db, 'machine')['entities']
        sealed = [k for k, v in show.items() if k.startswith('order:') and v['spare'] == 'T1']
        self.assertEqual(len(sealed), 1)
        self.assertEqual(show['spare:T1']['status'], 'sealed')
        self.assertTrue(audit.reconcile(db)['ok'])
