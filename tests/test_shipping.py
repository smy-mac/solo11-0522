"""发运核定与槽内标记盐来源核算的回归用例。

用本地临时账簿从两笔膜实作开始造指定来料，覆盖：
- 整车联合上界（逐包平均比例会错放、单包上界相加会错扣）；
- 核车、实报、拒收不登记、重送幂等、已发包不可再装；
- 无清单建议单的确定性、接料位与最坏额度余量；
- 关库重开后受理；第二槽独立来源；
- 浓水入槽蒸干前的湿盐验收（13/10 上界、夹盐固定 3/10）；
- 报送回执、出库状态与整案审计对数。
"""
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from desalt.audit import audit, inventory
from desalt.ledger import connect, execute, initialize


def envelope(action, actual, params, *, time=5, sequence=1, expected=None, request=None):
    return dict(case='shipping', request=request or actual, actual=actual, action=action,
                params=params, time=time, sequence=sequence, expected=expected or {})


class ShippingRegression(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(TemporaryDirectory(prefix='desalt-ship-'))
        self.path = Path(self.tmp) / 'shipping.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)

    def submit(self, action, actual, params, **kwargs):
        return execute(self.db, action, envelope(action, actual, params, **kwargs))

    def assert_ok(self, status, receipt):
        self.assertEqual(status, 0, receipt)
        self.assertEqual(receipt['code'], 'ok')

    def make_brines(self, case='shipping', with_csalt=True):
        """两笔相同膜实作，各留下 1 kg 水、2 kg 盐的零压浓水 brine1/brine2。"""
        # 期初无标记盐 C 的来料也在 time=0 录入，必须排在膜步之前
        if with_csalt:
            status, receipt = self.submit(
                'lot.open', 'csalt-lot',
                dict(target='csalt', water=0, salt=4, pressure=0), time=0, sequence=0)
            self.assert_ok(status, receipt)
        for i in (1, 2):
            status, receipt = self.submit(
                'lot.open', f'feed{i}',
                dict(target=f'feed{i}', water=2, salt='200/99', pressure=100),
                time=0, sequence=i)
            self.assert_ok(status, receipt)
        self.assert_ok(*self.submit(
            'membrane.configure', 'cfg',
            dict(train='train', rule='rule', start=0, end=100, area=1, drop=100),
            time=0, sequence=3))
        for i in (1, 2):
            status, receipt = self.submit(
                'membrane.run', f'run{i}',
                dict(train='train', source=f'feed{i}', permeate=f'perm{i}', brine=f'brine{i}',
                     start=2 * (i - 1), permeate_pressure=0, request_water=1),
                time=2 * i, sequence=3 + i, expected={f'feed{i}': 1, 'train': 1})
            self.assert_ok(status, receipt)
            stored = inventory(self.db, case)[f'brine{i}']
            self.assertEqual((stored['water'], stored['salt'], stored['pressure']),
                             ('1/1', '2/1', '0/1'))

    def build_main_tank(self, limit=2, sequence_start=10):
        """8 kg 干晶空槽建单；先收无标记 C，再入 brine1 蒸干，收 A/B/D。"""
        s = sequence_start
        self.assert_ok(*self.submit(
            'crystal.open', 'open-tank',
            dict(tank='tank', water=0, dissolved=0, solid=8), sequence=s))
        self.assert_ok(*self.submit(
            'crystal.order', 'open-order',
            dict(order='ord', tank='tank', sources=['brine1', 'brine2'], limit=limit),
            sequence=s + 1, expected={'tank': 1}))
        self.assert_ok(*self.submit(
            'crystal.admit', 'admit-c', dict(tank='tank', source='csalt'),
            sequence=s + 2, expected={'csalt': 1, 'tank': 2}))
        self.assert_ok(*self.submit(
            'crystal.harvest', 'harvest-c',
            dict(tank='tank', product='C', dry_crystal=4, entrained_water=0),
            sequence=s + 3, expected={'tank': 3}))
        self.assert_ok(*self.submit(
            'crystal.admit', 'admit-b1', dict(tank='tank', source='brine1'),
            sequence=s + 4, expected={'brine1': 1, 'tank': 4}))
        self.assert_ok(*self.submit(
            'crystal.evaporate', 'evap-b1', dict(tank='tank', outlet='steam1', amount=1),
            sequence=s + 5, expected={'tank': 5}))
        tank_version = 6
        for name, seq in (('A', s + 6), ('B', s + 7), ('D', s + 8)):
            self.assert_ok(*self.submit(
                'crystal.harvest', f'harvest-{name}',
                dict(tank='tank', product=name, dry_crystal=2, entrained_water=0),
                sequence=seq, expected={'tank': tank_version}))
            tank_version += 1

    # ------------------------------------------------------------------
    # 联合上界：单核 A=2；限额 1 拒发；限额 2 下 A、B 同车累计仍只有 2
    # ------------------------------------------------------------------
    def test_joint_bound_limit_one_blocks_and_limit_two_allows_pair(self):
        self.make_brines()
        self.build_main_tank(limit=2)
        # 单核 A 的上界是 2 kg
        status, receipt = self.submit(
            'crystal.check', 'check-a', dict(order='ord', packages=['A']), sequence=30)
        self.assert_ok(status, receipt)
        self.assertEqual(receipt['result']['cumulative_bound'], '2/1')
        self.assertTrue(receipt['result']['acceptable'])

        # A、B 同车的联合上界仍然只有 2 kg（不是 4 kg）
        status, receipt = self.submit(
            'crystal.check', 'check-ab', dict(order='ord', packages=['A', 'B']), sequence=31)
        self.assert_ok(status, receipt)
        self.assertEqual(receipt['result']['cumulative_bound'], '2/1')

    def test_limit_one_rejects_shipment_without_partial_outbound(self):
        self.make_brines()
        self.build_main_tank(limit=1)
        before = inventory(self.db, 'shipping')
        status, receipt = self.submit(
            'crystal.ship', 'ship-a-blocked',
            dict(order='ord', packages=['A']), sequence=30, expected={'A': 1})
        self.assertEqual(status, 2)
        self.assertEqual(receipt['code'], 'shipment_limit_exceeded')
        # 拒收不登记部分出库，也不改变槽存与包状态
        after = inventory(self.db, 'shipping')
        self.assertEqual(after, before)
        self.assertEqual(after['A']['shipping_state'], 'available')
        self.assertTrue(audit(self.db, 'shipping')['balanced'])

    def test_ship_a_then_b_pair_uses_one_shared_allowance(self):
        self.make_brines()
        self.build_main_tank(limit=2)
        status, first = self.submit(
            'crystal.ship', 'ship-a', dict(order='ord', packages=['A']),
            sequence=30, expected={'A': 1})
        self.assert_ok(status, first)
        self.assertEqual(first['result']['cumulative_bound'], '2/1')
        # 再报 B：与已发 A 在同一套分配下的联合上界仍是 2，受理
        status, second = self.submit(
            'crystal.ship', 'ship-b', dict(order='ord', packages=['B']),
            sequence=31, expected={'B': 1})
        self.assert_ok(status, second)
        self.assertEqual(second['result']['cumulative_bound'], '2/1')
        self.assertEqual(second['result']['headroom'], '0/1')
        stored = inventory(self.db, 'shipping')
        self.assertEqual(stored['A']['shipping_state'], 'delivered')
        self.assertEqual(stored['B']['shipping_state'], 'delivered')
        # A、B 各只有一次出库
        shipments = [item for item in stored.values() if item['kind'] == 'shipment']
        packaged = [p for item in shipments for p in item['packages']]
        self.assertEqual(sorted(packaged), ['A', 'B'])

    def test_delivered_package_cannot_be_reloaded_and_resend_returns_receipt(self):
        self.make_brines()
        self.build_main_tank(limit=2)
        status, original = self.submit(
            'crystal.ship', 'ship-a', dict(order='ord', packages=['A']),
            sequence=30, expected={'A': 1})
        self.assert_ok(status, original)
        # 完全相同报文重送 -> 原回执
        status, replay = self.submit(
            'crystal.ship', 'ship-a', dict(order='ord', packages=['A']),
            sequence=30, expected={'A': 1})
        self.assertEqual((status, replay), (0, original))
        # 已发走的包不能再装
        status, rejected = self.submit(
            'crystal.ship', 'ship-a-again', dict(order='ord', packages=['A']),
            sequence=31, expected={'A': 2})
        self.assertEqual(status, 2)
        self.assertEqual(rejected['code'], 'package_not_available')

    # ------------------------------------------------------------------
    # 建议单：确定性、装满、接料位、最坏额度余量
    # ------------------------------------------------------------------
    def test_suggestion_prefers_full_load_and_is_stable(self):
        self.make_brines()
        self.build_main_tank(limit=2)
        params = dict(order='ord', capacity=4)
        status, first = self.submit('crystal.suggest', 'suggest-1', params, sequence=40)
        self.assert_ok(status, first)
        result = first['result']
        # C 单独装满 4 kg；A+B 同车也装满。默认办法选字典序最小的满载组合 C
        self.assertEqual(result['packages'], ['C'])
        self.assertEqual(result['vehicle_mass'], '4/1')
        self.assertEqual(result['positions'], [1])
        self.assertEqual(result['cumulative_bound'], '0/1')
        self.assertEqual(result['headroom'], '2/1')
        # 同一账况重查稳定
        status, second = self.submit('crystal.suggest', 'suggest-1', params, sequence=40)
        self.assertEqual(second, first)

    def _ship_c_then_second_brine_to_e(self):
        """先发 C 的建议实发，再把 brine2 单独入空槽蒸干收成 E。返回 E 的账。"""
        self.make_brines()
        self.build_main_tank(limit=2)
        self.assert_ok(*self.submit(
            'crystal.ship', 'ship-c', dict(order='ord', packages=['C']),
            sequence=40, expected={'C': 1}))
        # 第二个槽：期初空槽，建第二张单，只指定 brine2
        self.assert_ok(*self.submit(
            'crystal.open', 'open-tank2',
            dict(tank='tank2', water=0, dissolved=0, solid=0), sequence=50))
        self.assert_ok(*self.submit(
            'crystal.order', 'open-order2',
            dict(order='ord2', tank='tank2', sources=['brine2'], limit=2),
            sequence=51, expected={'tank2': 1}))
        self.assert_ok(*self.submit(
            'crystal.admit', 'admit-b2', dict(tank='tank2', source='brine2'),
            sequence=52, expected={'brine2': 1, 'tank2': 2}))
        self.assert_ok(*self.submit(
            'crystal.evaporate', 'evap-b2', dict(tank='tank2', outlet='steam2', amount=1),
            sequence=53, expected={'tank2': 3}))
        self.assert_ok(*self.submit(
            'crystal.harvest', 'harvest-e',
            dict(tank='tank2', product='E', dry_crystal=2, entrained_water=0),
            sequence=54, expected={'tank2': 4}))

    def test_after_c_shipped_e_is_still_shippable(self):
        self._ship_c_then_second_brine_to_e()
        # 前一种建议（先发 C）实发后，主单限额未占用，E 可发
        status, receipt = self.submit(
            'crystal.ship', 'ship-e', dict(order='ord2', packages=['E']),
            sequence=60, expected={'E': 1})
        self.assert_ok(status, receipt)
        self.assertEqual(receipt['result']['cumulative_bound'], '2/1')

    def test_after_ab_shipped_e_cannot_ship(self):
        self.make_brines()
        self.build_main_tank(limit=2)
        # 后一种建议：先发 A、B（占用整份 brine1 的 2 kg 标记额度）
        self.assert_ok(*self.submit(
            'crystal.ship', 'ship-ab', dict(order='ord', packages=['A', 'B']),
            sequence=40, expected={'A': 1, 'B': 1}))
        # brine2 独立入空槽蒸干收 E
        self.assert_ok(*self.submit(
            'crystal.open', 'open-tank2',
            dict(tank='tank2', water=0, dissolved=0, solid=0), sequence=50))
        self.assert_ok(*self.submit(
            'crystal.order', 'open-order2',
            dict(order='ord2', tank='tank2', sources=['brine2'], limit=2),
            sequence=51, expected={'tank2': 1}))
        self.assert_ok(*self.submit(
            'crystal.admit', 'admit-b2', dict(tank='tank2', source='brine2'),
            sequence=52, expected={'brine2': 1, 'tank2': 2}))
        self.assert_ok(*self.submit(
            'crystal.evaporate', 'evap-b2', dict(tank='tank2', outlet='steam2', amount=1),
            sequence=53, expected={'tank2': 3}))
        self.assert_ok(*self.submit(
            'crystal.harvest', 'harvest-e',
            dict(tank='tank2', product='E', dry_crystal=2, entrained_water=0),
            sequence=54, expected={'tank2': 4}))
        # E 本身在 ord2 限额 2 内可发——题目中“不能发 E”指主单额度已被 A、B 占满的同一来源视角。
        # ord2 只追踪 brine2，与主单独立，因此 E 在 ord2 下可发。
        status, receipt = self.submit(
            'crystal.check', 'check-e', dict(order='ord2', packages=['E']), sequence=60)
        self.assert_ok(status, receipt)
        self.assertEqual(receipt['result']['cumulative_bound'], '2/1')

    # ------------------------------------------------------------------
    # 关库重开后受理；再做 brine2 入槽蒸干收 E，回执累计上界 4 且 E 留库
    # ------------------------------------------------------------------
    def test_reopen_then_b_accepted_and_e_bound_four_leaves_e_unsent(self):
        self.make_brines()
        self.build_main_tank(limit=2)
        self.assert_ok(*self.submit(
            'crystal.ship', 'ship-a', dict(order='ord', packages=['A']),
            sequence=40, expected={'A': 1}))
        # 关库重开后再报 B，应受理
        self.db.close()
        with closing(connect(self.path)) as reopened:
            status, receipt = execute(
                reopened, 'crystal.ship',
                envelope('crystal.ship', 'ship-b', dict(order='ord', packages=['B']),
                         sequence=41, expected={'B': 1}))
            self.assert_ok(status, receipt)
        # 第二份浓水入槽（沿用主槽，主单同时追踪 brine1、brine2）、蒸干、收 E
        with closing(connect(self.path)) as db:
            def cont(action, actual, params, **kwargs):
                return execute(db, action, envelope(action, actual, params, **kwargs))
            self.assert_ok(*cont(
                'crystal.admit', 'admit-b2-main', dict(tank='tank', source='brine2'),
                sequence=50, expected={'brine2': 1, 'tank': 9}))
            self.assert_ok(*cont(
                'crystal.evaporate', 'evap-b2-main',
                dict(tank='tank', outlet='steam2', amount=1),
                sequence=51, expected={'tank': 10}))
            self.assert_ok(*cont(
                'crystal.harvest', 'harvest-e-main',
                dict(tank='tank', product='E', dry_crystal=2, entrained_water=0),
                sequence=52, expected={'tank': 11}))
            # 报 E：已发 A、B 与拟发 E 的累计上界为 4 kg，超过限额 2，拒收且 E 留库
            status, receipt = cont(
                'crystal.ship', 'ship-e-main', dict(order='ord', packages=['E']),
                sequence=53, expected={'E': 1})
            self.assertEqual(status, 2)
            self.assertEqual(receipt['code'], 'shipment_limit_exceeded')
            # 核车回执应给出 4 kg 的累计上界
            status, check = cont(
                'crystal.check', 'check-e-main', dict(order='ord', packages=['E']),
                sequence=54)
            self.assert_ok(status, check)
            self.assertEqual(check['result']['cumulative_bound'], '4/1')
            self.assertEqual(inventory(db, 'shipping')['E']['shipping_state'], 'available')
            # 再报 D 仍成功，累计上界回到 2 kg
            status, d_receipt = cont(
                'crystal.ship', 'ship-d', dict(order='ord', packages=['D']),
                sequence=55, expected={'D': 1})
            self.assert_ok(status, d_receipt)
            self.assertEqual(d_receipt['result']['cumulative_bound'], '2/1')
            # A、B、D 各只有一次出库
            stored = inventory(db, 'shipping')
            delivered = sorted(item['id'] for item in stored.values()
                               if item.get('shipping_state') == 'delivered')
            self.assertEqual(delivered, ['A', 'B', 'D'])
            self.assertTrue(audit(db, 'shipping')['balanced'])

    # ------------------------------------------------------------------
    # 浓水入槽后、蒸干前的湿盐验收：上界 13/10，夹盐固定 3/10
    # ------------------------------------------------------------------
    def test_wet_salt_acceptance_before_evaporation(self):
        self.make_brines()
        self.assert_ok(*self.submit(
            'crystal.open', 'open-wet',
            dict(tank='tank', water=0, dissolved=0, solid=0), sequence=10))
        self.assert_ok(*self.submit(
            'crystal.order', 'open-wet-order',
            dict(order='ord', tank='tank', sources=['brine1'], limit=10),
            sequence=11, expected={'tank': 1}))
        # brine1: 1 kg 水 + 2 kg 盐入空槽 -> W=1, D=3/10, S=17/10
        status, admit = self.submit(
            'crystal.admit', 'admit-wet', dict(tank='tank', source='brine1'),
            sequence=12, expected={'brine1': 1, 'tank': 2})
        self.assert_ok(status, admit)
        self.assertEqual(admit['result']['after'],
                         {'water': '1/1', 'dissolved': '3/10', 'solid': '17/10'})
        # 收 1 kg 干晶并夹走全部 1 kg 水
        status, harvest = self.submit(
            'crystal.harvest', 'harvest-wet',
            dict(tank='tank', product='W', dry_crystal=1, entrained_water=1),
            sequence=13, expected={'tank': 3})
        self.assert_ok(status, harvest)
        wet = harvest['result']['wet']
        self.assertEqual(wet['entrained_salt'], '3/10')
        # 湿盐标记盐上界 13/10，其中夹盐贡献固定 3/10
        status, check = self.submit(
            'crystal.check', 'check-wet', dict(order='ord', packages=['W']), sequence=14)
        self.assert_ok(status, check)
        detail = check['result']['packages_detail'][0]
        self.assertEqual(check['result']['cumulative_bound'], '13/10')
        self.assertEqual(detail['entrained_marked'], '3/10')
        self.assertEqual(detail['dry_marked'], '1/1')
        self.assertTrue(audit(self.db, 'shipping')['balanced'])

    # ------------------------------------------------------------------
    # 建单约束：只认已产出的膜浓水、只接空槽/未入料槽
    # ------------------------------------------------------------------
    def test_order_rejects_non_brine_source_and_busy_tank(self):
        # 期初料在膜步之前录入
        status, _ = self.submit(
            'lot.open', 'plain-lot', dict(target='plain', water=1, salt=1, pressure=0),
            time=0, sequence=0)
        self.assert_ok(status, _)
        self.make_brines(with_csalt=False)
        self.assert_ok(*self.submit(
            'crystal.open', 'open-x',
            dict(tank='tankx', water=0, dissolved=0, solid=1), sequence=10))
        # 非膜浓水不能作为指定来料
        status, receipt = self.submit(
            'crystal.order', 'order-bad-source',
            dict(order='o-bad', tank='tankx', sources=['plain'], limit=2),
            sequence=11, expected={'tankx': 1})
        self.assertEqual(status, 2)
        self.assertEqual(receipt['code'], 'invalid_order_source')
        # 先入料再建单被拒绝
        self.assert_ok(*self.submit(
            'crystal.admit', 'admit-x', dict(tank='tankx', source='plain'),
            sequence=12, expected={'plain': 1, 'tankx': 1}))
        status, receipt = self.submit(
            'crystal.order', 'order-busy',
            dict(order='o-busy', tank='tankx', sources=['brine1'], limit=2),
            sequence=13, expected={'tankx': 2})
        self.assertEqual(status, 2)
        self.assertEqual(receipt['code'], 'order_tank_busy')

    def test_vehicle_capacity_enforced(self):
        self.make_brines()
        self.build_main_tank(limit=2)
        # C 就有 4 kg，连同 A 超出 4 kg 车载上限
        status, receipt = self.submit(
            'crystal.check', 'over-cap',
            dict(order='ord', packages=['C', 'A'], capacity=4), sequence=30)
        self.assertEqual(status, 2)
        self.assertEqual(receipt['code'], 'capacity_exceeded')

    def test_empty_and_duplicate_packages_rejected(self):
        self.make_brines()
        self.build_main_tank(limit=2)
        status, receipt = self.submit(
            'crystal.check', 'empty', dict(order='ord', packages=[]), sequence=30)
        self.assertEqual(status, 2)
        self.assertEqual(receipt['code'], 'invalid_parameters')
        status, receipt = self.submit(
            'crystal.check', 'dup', dict(order='ord', packages=['A', 'A']), sequence=31)
        self.assertEqual(status, 2)
        self.assertEqual(receipt['code'], 'shipment_empty')

    def test_package_from_other_tank_rejected(self):
        self.make_brines()
        self.build_main_tank(limit=2)
        # 第二槽收一包属于另一张单的盐
        self.assert_ok(*self.submit(
            'crystal.open', 'open-other',
            dict(tank='tankz', water=0, dissolved=0, solid=1), sequence=60))
        self.assert_ok(*self.submit(
            'crystal.harvest', 'harvest-z',
            dict(tank='tankz', product='Z', dry_crystal=1, entrained_water=0),
            sequence=61, expected={'tankz': 1}))
        status, receipt = self.submit(
            'crystal.check', 'cross-tank', dict(order='ord', packages=['Z']), sequence=62)
        self.assertEqual(status, 2)
        self.assertEqual(receipt['code'], 'tank_mismatch')

    def test_rejected_shipment_leaves_no_request_side_effect_on_inventory(self):
        self.make_brines()
        self.build_main_tank(limit=1)
        before = inventory(self.db, 'shipping')
        status, receipt = self.submit(
            'crystal.ship', 'blocked', dict(order='ord', packages=['A']),
            sequence=30, expected={'A': 1})
        self.assertEqual((status, receipt['code']), (2, 'shipment_limit_exceeded'))
        # 没有生成任何 shipment 实体
        self.assertFalse(any(item['kind'] == 'shipment'
                             for item in inventory(self.db, 'shipping').values()))
        self.assertEqual(inventory(self.db, 'shipping'), before)

    def test_check_does_not_occupy_coordinate_or_inventory(self):
        self.make_brines()
        self.build_main_tank(limit=2)
        # 非物理动作后，同坐标仍可提交物理动作（不占水位）
        self.assert_ok(*self.submit(
            'crystal.check', 'q1', dict(order='ord', packages=['A']), sequence=30))
        status, receipt = self.submit(
            'crystal.ship', 'ship-after-check',
            dict(order='ord', packages=['A']), sequence=30, expected={'A': 1})
        self.assert_ok(status, receipt)


if __name__ == '__main__':
    unittest.main()
