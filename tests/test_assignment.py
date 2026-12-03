import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from desalt.audit import audit, inventory, show
from desalt.ledger import connect, execute, initialize


CASE = 'shift'


def request(action, actual, params, *, time=0, sequence=1, expected=None, key=None):
    return dict(case=CASE, request=key or actual, actual=actual, action=action, params=params,
                time=time, sequence=sequence, expected=expected or {})


def item(pair, train, minimum, *, start=10, end=11, request_water=20):
    return dict(pair=pair, train=train, start=start, end=end, permeate_pressure=0,
                request_water=request_water, minimum_water=minimum)


class Assignment(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory(prefix='desalt-assign-'))
        self.path = Path(tmp)/'case.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)

    def submit(self, action, actual, params, **kwargs):
        return execute(self.db, action, request(action, actual, params, **kwargs))

    def versions(self, *ids):
        held = inventory(self.db, CASE)
        return {i: held[i]['version'] for i in ids}

    def stock(self, lots=(('H1', 20, 0, 15), ('H2', 16, 4, 20), ('L1', 20, 0, 0), ('L2', 16, 4, 0)),
              pairs=(('pair-a', 'ca-a', 'cb-a'), ('pair-b', 'ca-b', 'cb-b')),
              trains=('train-a', 'train-b')):
        sequence = 0
        for name, water, salt, pressure in lots:
            sequence += 1
            status, receipt = self.submit('lot.open', f'open-{name}',
                                          dict(target=name, water=water, salt=salt,
                                               pressure=pressure), sequence=sequence)
            self.assertEqual(status, 0, receipt)
        for pair, chamber_a, chamber_b in pairs:
            sequence += 1
            status, receipt = self.submit('exchanger.open', f'open-{pair}',
                                          dict(pair=pair, chamber_a=chamber_a,
                                               chamber_b=chamber_b), sequence=sequence)
            self.assertEqual(status, 0, receipt)
        for train in trains:
            sequence += 1
            status, receipt = self.submit('membrane.configure', f'config-{train}',
                                          dict(train=train, rule=f'rule-{train}', start=0,
                                               end=100, area=5, drop=0), sequence=sequence)
            self.assertEqual(status, 0, receipt)

    def sign(self, ticket, high, low, items, *, time=1, key=None):
        held = inventory(self.db, CASE)
        chambers = [c for entry in items for c in held[entry['pair']]['chambers']]
        expected = {i: held[i]['version'] for i in list(high) + list(low) + chambers}
        payload = request('exchanger.assign', ticket,
                          dict(ticket=ticket, high=high, low=low, items=items),
                          time=time, expected=expected, key=key)
        status, receipt = execute(self.db, 'exchanger.assign', payload)
        return status, receipt, payload

    def fill(self, chamber, side, source, *, time, sequence=1):
        status, receipt = self.submit('exchanger.fill', f'fill-{chamber}-{source}',
                                      dict(chamber=chamber, side=side, source=source),
                                      time=time, sequence=sequence,
                                      expected=self.versions(chamber, source))
        self.assertEqual(status, 0, receipt)
        return receipt

    def test_sign_execute_and_release(self):
        self.stock(lots=(('H1', 20, 0, 15), ('H2', 16, 4, 20), ('L1', 20, 0, 0), ('L2', 16, 4, 0),
                         ('L3', 16, 4, 0), ('H3', 20, 0, 15), ('H4', 20, 0, 15), ('L5', 20, 0, 0)),
                   pairs=(('pair-a', 'ca-a', 'cb-a'), ('pair-b', 'ca-b', 'cb-b'),
                          ('pair-c', 'ca-c', 'cb-c')))
        items = [item('pair-a', 'train-a', 2), item('pair-b', 'train-b', 6)]
        status, receipt, payload = self.sign('ticket-1', ['H1', 'H2'], ['L1', 'L2'], items)
        self.assertEqual(status, 0, receipt)
        first, second = receipt['result']['items']
        self.assertEqual((first['high'], first['low'], first['expected_water'], first['margin']),
                         ('H2', 'L2', '6/1', '4/1'))
        self.assertEqual((second['high'], second['low'], second['expected_water'], second['margin']),
                         ('H1', 'L1', '12/1', '6/1'))
        self.assertEqual(receipt['entities']['ticket-1']['kind'], 'assignment')
        held = inventory(self.db, CASE)
        for name in ('H1', 'H2', 'L1', 'L2'):
            self.assertEqual(held[name]['state'], 'reserved')
        self.assertEqual(held['L2']['reservation'],
                         {'assignment': 'ticket-1', 'chamber': 'cb-a', 'side': 'low', 'round': 1})
        self.assertEqual(held['ca-a']['reservation'],
                         {'assignment': 'ticket-1', 'source': 'H2', 'round': 1})
        self.db.close()
        self.db = self.enterContext(closing(connect(self.path)))
        # 按签单实际装完 A 的高侧。
        self.fill('ca-a', 'high', 'H2', time=2)
        # 原泵入口领取 A 还未入腔的低侧料，拒绝。
        status, reply = self.submit('exchanger.pump', 'pump-l2',
                                    dict(source='L2', target='junk', boost=1), time=3)
        self.assertEqual((status, reply['code']), (2, 'lot_unavailable'))
        # 给该腔装一份组分相同但未指定的料，拒绝。
        status, reply = self.submit('exchanger.fill', 'fill-wrong-lot',
                                    dict(chamber='cb-a', side='low', source='L3'), time=4)
        self.assertEqual((status, reply['code']), (2, 'assignment_mismatch'))
        # 归到 cb-a 本轮低侧的料也不允许装进 cb-b。
        status, reply = self.submit('exchanger.fill', 'fill-wrong-chamber',
                                    dict(chamber='cb-b', side='low', source='L2'),
                                    time=4, sequence=2)
        self.assertEqual((status, reply['code']), (2, 'assignment_mismatch'))
        # 已入腔的高侧料和仍为这张单保留的低侧料都查得到。
        self.assertEqual(show(self.db, CASE, 'H2')['entity']['state'], 'in_chamber')
        kept = show(self.db, CASE, 'L2')['entity']
        self.assertEqual(kept['state'], 'reserved')
        self.assertEqual(kept['reservation']['chamber'], 'cb-a')
        # 按单装齐，经原有置换、排液和膜入口办完两列。
        self.fill('cb-a', 'low', 'L2', time=5)
        self.fill('ca-b', 'high', 'H1', time=6)
        self.fill('cb-b', 'low', 'L1', time=7)
        for pair, high_output, low_output, time in (('pair-a', 'ha-out', 'la-out', 8),
                                                    ('pair-b', 'hb-out', 'lb-out', 9)):
            held = inventory(self.db, CASE)
            chambers = held[pair]['chambers']
            loads = [held[c]['load'] for c in chambers]
            status, reply = self.submit('exchanger.displace', f'displace-{pair}',
                                        dict(pair=pair, high_output=high_output,
                                             low_output=low_output), time=time,
                                        expected=self.versions(pair, *chambers, *loads))
            self.assertEqual(status, 0, reply)
        for chamber, sequence in (('ca-a', 1), ('cb-a', 2), ('ca-b', 3), ('cb-b', 4)):
            pending = inventory(self.db, CASE)[chamber]['pending']
            status, reply = self.submit('exchanger.drain', f'drain-{chamber}',
                                        dict(chamber=chamber), time=10, sequence=sequence,
                                        expected=self.versions(chamber, pending))
            self.assertEqual(status, 0, reply)
        status, run_a = self.submit('membrane.run', 'run-a',
                                    dict(train='train-a', source='la-out', permeate='p-a',
                                         brine='b-a', start=10, permeate_pressure=0,
                                         request_water=20), time=11,
                                    expected=self.versions('la-out', 'train-a'))
        self.assertEqual(status, 0, run_a)
        status, run_b = self.submit('membrane.run', 'run-b',
                                    dict(train='train-b', source='lb-out', permeate='p-b',
                                         brine='b-b', start=10, permeate_pressure=0,
                                         request_water=20), time=11, sequence=2,
                                    expected=self.versions('lb-out', 'train-b'))
        self.assertEqual(status, 0, run_b)
        # 实际透水量与签单一致。
        self.assertEqual((run_a['result']['water'], run_b['result']['water']),
                         (first['expected_water'], second['expected_water']))
        # 后续轮次照常装料（换向后 cb-a 为高侧、ca-a 为低侧）。
        status, reply = self.submit('exchanger.depressurize', 'depress-a', dict(pair='pair-a'),
                                    time=12, expected=self.versions('ca-a', 'cb-a'))
        self.assertEqual(status, 0, reply)
        status, reply = self.submit('exchanger.reverse', 'reverse-a', dict(pair='pair-a'),
                                    time=12, sequence=2,
                                    expected=self.versions('pair-a', 'ca-a', 'cb-a'))
        self.assertEqual((status, reply['result']['round']), (0, 2))
        self.fill('cb-a', 'high', 'H3', time=13)
        self.fill('ca-a', 'low', 'L3', time=13, sequence=2)
        # 未纳入签单的双腔照常装料。
        self.fill('ca-c', 'high', 'H4', time=14)
        self.fill('cb-c', 'low', 'L5', time=14, sequence=2)
        # 重送旧签单返回原回执，不重新占料。
        self.assertEqual(execute(self.db, 'exchanger.assign', payload), (0, receipt))
        alias = dict(payload, request='ticket-1-retry')
        self.assertEqual(execute(self.db, 'exchanger.assign', alias), (0, receipt))
        held = inventory(self.db, CASE)
        self.assertEqual(held['H2']['state'], 'consumed')
        self.assertEqual(held['ticket-1']['items'], receipt['result']['items'])
        report = audit(self.db, CASE)
        self.assertTrue(report['balanced'])
        signed = next(a for a in report['actions'] if a['action'] == 'exchanger.assign')
        self.assertTrue(all(v == '0/1' for v in signed['contributions'].values()))
        self.assertEqual(report['contributions']['transferred_energy'], '56000/1')

    def test_joint_assignment_meets_higher_minimum(self):
        # B 下限 10 kg：逐列贪心交不了这张单，联合配法仍能交齐。
        self.stock()
        items = [item('pair-a', 'train-a', 2), item('pair-b', 'train-b', 10)]
        status, receipt, _ = self.sign('ticket-1', ['H1', 'H2'], ['L1', 'L2'], items)
        self.assertEqual(status, 0, receipt)
        first, second = receipt['result']['items']
        self.assertEqual((first['high'], first['low'], first['expected_water'], first['margin']),
                         ('H2', 'L2', '6/1', '4/1'))
        self.assertEqual((second['high'], second['low'], second['expected_water'], second['margin']),
                         ('H1', 'L1', '12/1', '2/1'))
        self.assertTrue(audit(self.db, CASE)['balanced'])

    def test_infeasible_leaves_stock_usable(self):
        # B 下限 16 kg：即使最高压的 H2 配无盐的 L1 也只透 7944/499 kg，无解。
        self.stock()
        items = [item('pair-a', 'train-a', 2), item('pair-b', 'train-b', 16)]
        status, reply, _ = self.sign('ticket-1', ['H1', 'H2'], ['L1', 'L2'], items)
        self.assertEqual((status, reply['code']), (2, 'no_feasible_assignment'))
        held = inventory(self.db, CASE)
        for name in ('H1', 'H2', 'L1', 'L2'):
            self.assertEqual(held[name]['state'], 'available')
        for chamber in ('ca-a', 'cb-a', 'ca-b', 'cb-b'):
            self.assertIsNone(held[chamber]['reservation'])
        self.assertNotIn('ticket-1', held)
        # 任何来料和腔位仍可按原流程使用。
        self.fill('ca-a', 'high', 'H1', time=2)
        status, receipt = self.submit('exchanger.pump', 'pump-l1',
                                      dict(source='L1', target='boosted', boost=1),
                                      time=3, expected=self.versions('L1'))
        self.assertEqual(status, 0, receipt)
        self.assertTrue(audit(self.db, CASE)['balanced'])

    def test_single_demand_extremes(self):
        self.stock()
        # 单独为一列找产水最多的配法会拿走 H2 和 L1。
        status, first, _ = self.sign('ticket-1', ['H1', 'H2'], ['L1', 'L2'],
                                     [item('pair-a', 'train-a', 1)])
        self.assertEqual(status, 0, first)
        only = first['result']['items'][0]
        self.assertEqual((only['high'], only['low'], only['expected_water']),
                         ('H2', 'L1', '7944/499'))
        # 剩下的 H1 与 L2 只能透 852/401 kg。
        status, second, _ = self.sign('ticket-2', ['H1'], ['L2'],
                                      [item('pair-b', 'train-b', 1)], time=2)
        self.assertEqual(status, 0, second)
        only = second['result']['items'][0]
        self.assertEqual((only['high'], only['low'], only['expected_water']),
                         ('H1', 'L2', '852/401'))
        self.assertTrue(audit(self.db, CASE)['balanced'])

    def test_equivalent_assignments_are_stable(self):
        self.stock(lots=(('H1a', 20, 0, 15), ('H1b', 20, 0, 15),
                         ('L1a', 20, 0, 0), ('L1b', 20, 0, 0)))
        items = [item('pair-a', 'train-a', 1), item('pair-b', 'train-b', 1)]
        # 可用料乱序给出，等价配法仍按料号字典序稳定选择。
        status, receipt, payload = self.sign('ticket-1', ['H1b', 'H1a'], ['L1b', 'L1a'], items)
        self.assertEqual(status, 0, receipt)
        first, second = receipt['result']['items']
        self.assertEqual((first['high'], first['low']), ('H1a', 'L1a'))
        self.assertEqual((second['high'], second['low']), ('H1b', 'L1b'))
        self.assertEqual(execute(self.db, 'exchanger.assign', payload), (0, receipt))
        self.assertTrue(audit(self.db, CASE)['balanced'])

    def test_rule_window_and_timing_checks(self):
        self.stock()
        # 规则未覆盖全段。
        status, reply, _ = self.sign('ticket-1', ['H1', 'H2'], ['L1', 'L2'],
                                     [item('pair-a', 'train-a', 2, end=101)])
        self.assertEqual((status, reply['code']), (2, 'rule_unavailable_for_interval'))
        # 已入账的膜实作占窗。
        status, reply = self.submit('membrane.run', 'early-run',
                                    dict(train='train-a', source='H1', permeate='p-x',
                                         brine='b-x', start=10, permeate_pressure=0,
                                         request_water=1), time=11,
                                    expected=self.versions('H1', 'train-a'))
        self.assertEqual(status, 0, reply)
        status, reply, _ = self.sign('ticket-2', ['H2'], ['L1'],
                                     [item('pair-a', 'train-a', 1)], time=12)
        self.assertEqual((status, reply['code']), (2, 'run_overlap'))
        # 装料已赶不上预定开膜。
        status, reply, _ = self.sign('ticket-3', ['H2'], ['L1'],
                                     [item('pair-a', 'train-a', 1, start=12, end=13)], time=13)
        self.assertEqual((status, reply['code']), (2, 'invalid_assignment'))
        self.assertTrue(audit(self.db, CASE)['balanced'])

    def test_competing_tickets(self):
        self.stock(pairs=(('pair-a', 'ca-a', 'cb-a'), ('pair-b', 'ca-b', 'cb-b'),
                          ('pair-c', 'ca-c', 'cb-c'), ('pair-d', 'ca-d', 'cb-d')))
        items = [item('pair-a', 'train-a', 2), item('pair-b', 'train-b', 6)]
        status, receipt, _ = self.sign('ticket-1', ['H1', 'H2'], ['L1', 'L2'], items)
        self.assertEqual(status, 0, receipt)
        # 两笔争同一份料的签发不能都成功。
        rivals = [item('pair-c', 'train-a', 1, start=12, end=13),
                  item('pair-d', 'train-b', 1, start=12, end=13)]
        status, reply, _ = self.sign('ticket-2', ['H1', 'H2'], ['L1', 'L2'], rivals, time=2)
        self.assertEqual((status, reply['code']), (2, 'lot_unavailable'))
        held = inventory(self.db, CASE)
        self.assertEqual(held['H1']['reservation']['assignment'], 'ticket-1')
        self.assertIsNone(held['ca-c']['reservation'])
        self.assertNotIn('ticket-2', held)
        self.assertTrue(audit(self.db, CASE)['balanced'])


if __name__ == '__main__':
    unittest.main()
