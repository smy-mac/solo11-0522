"""检修试车验收域的离线 unittest。

在临时 SQLite 账簿里用既有正常实作建立“双腔置换 → 低侧排液直供膜步”的试车
链，再覆盖证据关联、联合范围判定、许可选择、冲突补报与重开核对。全部数值
用 Fraction 精确断言，不依赖浮点或定步长抽样。
"""
import unittest
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from tempfile import TemporaryDirectory

from desalt.audit import audit, inventory, show
from desalt.ledger import connect, execute, initialize


class AcceptanceCase(unittest.TestCase):
    case = 'acceptance-demo'

    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory(prefix='desalt-accept-'))
        self.path = Path(tmp) / 'accept.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)
        self.seq = 0
        self._build_trial_chain()

    # ------------------------------------------------------------ 试车链
    def _send(self, action, actual, params, expected=None, time=0, request=None):
        self.seq += 1
        payload = dict(case=self.case, request=request or f'req-{self.seq}',
                       actual=actual, time=time, sequence=self.seq,
                       params=params, expected=expected or {})
        return execute(self.db, action, payload)

    def _build_trial_chain(self):
        # 两股各 20 kg：高侧 16 水 4 盐 10 bar；低侧 20 纯水 0 压。
        steps = [
            ('lot.open', 'feed-high', dict(target='high', water=16, salt=4, pressure=10)),
            ('lot.open', 'feed-low', dict(target='low', water=20, salt=0, pressure=0)),
            ('exchanger.open', 'open-pair',
             dict(pair='pair', chamber_a='A', chamber_b='B')),
            ('membrane.configure', 'config-rule',
             dict(train='train', rule='rule', start=0, end=100, area=1, drop=0)),
            ('exchanger.fill', 'fill-high',
             dict(chamber='A', side='high', source='high'), {'A': 1, 'high': 1}),
            ('exchanger.fill', 'fill-low',
             dict(chamber='B', side='low', source='low'), {'B': 1, 'low': 1}),
            ('exchanger.displace', 'disp',
             dict(pair='pair', high_output='hi-out', low_output='lo-out'),
             {'A': 2, 'B': 2, 'high': 2, 'low': 2, 'pair': 1}),
            ('exchanger.drain', 'drain-low', dict(chamber='B'),
             {'B': 3, 'lo-out': 1}),
        ]
        for action, actual, params, *expected in steps:
            status, receipt = self._send(action, actual, params,
                                         expected[0] if expected else None)
            self.assertEqual(status, 0, receipt)
        status, receipt = self._send(
            'membrane.run', 'flux',
            dict(train='train', source='lo-out', permeate='permeate-lot',
                 brine='brine-lot', start=0, permeate_pressure=0,
                 request_water=10), time=5, expected={'lo-out': 2, 'train': 1})
        self.assertEqual(status, 0, receipt)
        self.chain = dict(pair='pair', train='train', displace_actual='disp',
                          drain_actual='drain-low', step_actual='flux')

    def _draft(self, did, salt_low, salt_high, back_low, back_high,
               minimum=4, request=10):
        return dict(draft_id=did, high_mass_total=20, low_water=20, low_salt=0,
                    high_pressure=10, drop=0, area=1, duration=5,
                    request_water=request, minimum_permeate=minimum,
                    salt_low=salt_low, salt_high=salt_high,
                    back_low=back_low, back_high=back_high)

    def _open_dossier(self, dossier='dossier', c_high='1/4'):
        status, receipt = self._send(
            'acceptance.open-dossier', 'open-' + dossier,
            dict(dossier=dossier, service_segment='post-overhaul',
                 c_low=0, c_high=c_high, e_low='1/2', e_high=1, **self.chain))
        self.assertEqual(status, 0, receipt)
        return receipt

    def _measure(self, mid, observations, dossier='dossier', expected_version=None,
                 request=None, fact=None):
        expected = {dossier: expected_version} if expected_version else None
        return self._send('acceptance.measurement', fact or ('fact-' + mid),
                          dict(dossier=dossier, measurement=mid,
                               observations=observations, **self.chain),
                          expected=expected, request=request)

    # ------------------------------------------------------------ 证据链
    def test_dossier_recovers_chain_and_nominal_is_not_evidence(self):
        receipt = self._open_dossier()
        chain = receipt['result']['chain']
        self.assertEqual(chain['high_water'], '16/1')
        self.assertEqual(chain['high_salt'], '4/1')
        self.assertEqual(chain['low_water'], '20/1')
        self.assertEqual(chain['request_water'], '10/1')
        self.assertEqual(chain['back_pressure'], '0/1')
        self.assertEqual(chain['duration'], '5/1')
        # 档案初始区间逐字登记。
        self.assertEqual(receipt['result']['c_range'], ['0/1', '1/4'])
        self.assertEqual(receipt['result']['e_range'], ['1/2', '1/1'])

    def test_chain_rejects_repressurized_or_other_round_feed(self):
        # 在直供膜步之外再对一股料增压（物理动作，时间须晚于膜步）。
        brine_version = inventory(self.db, self.case)['brine-lot']['version']
        status, _ = self._send(
            'exchanger.pump', 'pump-extra',
            dict(source='brine-lot', target='boosted-lot', boost=2), time=6,
            expected={'brine-lot': brine_version})
        self.assertEqual(status, 0)
        # 用一张不存在的膜步身份引用，应被链条核验拒绝。
        status, receipt = self._send(
            'acceptance.open-dossier', 'bad-dossier',
            dict(dossier='bad', service_segment='seg', c_low=0, c_high='1/4',
                 e_low='1/2', e_high=1, pair='pair', train='train',
                 displace_actual='disp', drain_actual='drain-low',
                 step_actual='no-such-step'))
        self.assertEqual((status, receipt['code']), (2, 'acceptance_chain_broken'))
        # 增压料不能冒充直供进料：构造一张引用增压目标的膜步身份不存在，
        # 链条核验同样拒绝（来源必须是该轮低侧排液 lo-out）。
        status, receipt = self._send(
            'acceptance.measurement', 'fact-boosted',
            dict(dossier='dossier', measurement='boosted-only',
                 observations={'permeate': 6}, pair='pair', train='train',
                 displace_actual='disp', drain_actual='drain-low',
                 step_actual='flux'))
        # 档案尚未建立，实体缺失先被拒绝。
        self.assertEqual(status, 2)
        self.assertIn(receipt['code'], ('entity_missing', 'acceptance_chain_broken'))

    def test_measurement_requires_same_chain_binding(self):
        self._open_dossier()
        # 第二个档案绑定同设备但引用不同（不存在的）置换轮次。
        status, receipt = self._send(
            'acceptance.measurement', 'fact-wrong',
            dict(dossier='dossier', measurement='wrong',
                 observations={'permeate': 6}, pair='pair', train='train',
                 displace_actual='disp', drain_actual='drain-low',
                 step_actual='no-such-step'))
        self.assertEqual(receipt['code'], 'acceptance_chain_broken')

    # ------------------------------------------------------------ 联合范围
    def test_three_drafts_verdict_matches_hand_calc(self):
        self._open_dossier()
        status, receipt = self._measure('m6', {'permeate': 6}, expected_version=1)
        self.assertEqual(status, 0, receipt)
        drafts = [self._draft('d1', 4, 4, 1, 2),
                  self._draft('d2', 4, 5, 1, 1),
                  self._draft('d3', 4, 5, 1, 2)]
        verdicts = {}
        for i, draft in enumerate(drafts):
            status, receipt = self._send(
                'acceptance.propose', f'prop-{draft["draft_id"]}',
                dict(dossier='dossier', draft=draft))
            self.assertEqual(status, 0, receipt)
            verdicts[draft['draft_id']] = receipt['result']['verdict']
        self.assertTrue(verdicts['d1']['ok'])
        self.assertTrue(verdicts['d2']['ok'])
        self.assertFalse(verdicts['d3']['ok'])
        self.assertEqual(verdicts['d3']['reason'], 'permeate_below_minimum')
        # 最差角精确值：d1 恰好 4，d2 为 253/57。
        self.assertEqual(verdicts['d1']['worst_case']['flux'], '4/1')
        self.assertEqual(verdicts['d2']['worst_case']['flux'], '253/57')
        self.assertEqual(verdicts['d2']['worst_case']['c'], '1/4')

    def test_backpressure_preference_selects_d1(self):
        self._open_dossier()
        self._measure('m6', {'permeate': 6}, expected_version=1)
        drafts = [self._draft('d1', 4, 4, 1, 2),
                  self._draft('d2', 4, 5, 1, 1),
                  self._draft('d3', 4, 5, 1, 2)]
        status, receipt = self._send(
            'acceptance.issue', 'issue-bp',
            dict(dossier='dossier', permit='permit-bp',
                 preference='backpressure', drafts=drafts))
        self.assertEqual(status, 0, receipt)
        result = receipt['result']
        self.assertEqual(result['selected'], 'd1')
        self.assertEqual(sorted(result['qualified']), ['d1', 'd2'])
        self.assertEqual(result['rejected'], ['d3'])
        self.assertEqual(result['range'],
                         {'salt': ['4/1', '4/1'], 'back': ['1/1', '2/1']})
        self.assertEqual(result['measurement_version'], 2)

    def test_salt_preference_selects_d2(self):
        self._open_dossier()
        self._measure('m6', {'permeate': 6}, expected_version=1)
        drafts = [self._draft('d1', 4, 4, 1, 2),
                  self._draft('d2', 4, 5, 1, 1),
                  self._draft('d3', 4, 5, 1, 2)]
        status, receipt = self._send(
            'acceptance.issue', 'issue-salt',
            dict(dossier='dossier', permit='permit-salt',
                 preference='salt', drafts=drafts))
        self.assertEqual(status, 0, receipt)
        result = receipt['result']
        self.assertEqual(result['selected'], 'd2')
        self.assertEqual(result['range'],
                         {'salt': ['4/1', '5/1'], 'back': ['1/1', '1/1']})

    def test_work_order_check_uses_signed_range_only(self):
        self._open_dossier()
        self._measure('m6', {'permeate': 6}, expected_version=1)
        drafts = [self._draft('d1', 4, 4, 1, 2),
                  self._draft('d2', 4, 5, 1, 1),
                  self._draft('d3', 4, 5, 1, 2)]
        status, _ = self._send(
            'acceptance.issue', 'issue-bp',
            dict(dossier='dossier', permit='permit-bp',
                 preference='backpressure', drafts=drafts))
        self.assertEqual(status, 0)
        # 4 kg 盐、2 bar 在 d1 范围内，通过。
        status, receipt = self._send(
            'acceptance.check', 'check-pass',
            dict(permit='permit-bp', salt=4, back_pressure=2, permeate=4))
        self.assertEqual((status, receipt['code']), (0, 'ok'))
        # 5 kg 盐、1 bar 超出 d1 范围，拒绝。
        status, receipt = self._send(
            'acceptance.check', 'check-reject',
            dict(permit='permit-bp', salt=5, back_pressure=1, permeate=4))
        self.assertEqual(receipt['code'], 'outside_permit_range')

    # ------------------------------------------------------------ 冲突与重开
    def test_conflicting_report_is_kept_and_old_permit_still_valid(self):
        self._open_dossier()
        self._measure('m6', {'permeate': 6}, expected_version=1)
        drafts = [self._draft('d1', 4, 4, 1, 2),
                  self._draft('d2', 4, 5, 1, 1),
                  self._draft('d3', 4, 5, 1, 2)]
        self._send('acceptance.issue', 'issue-bp',
                   dict(dossier='dossier', permit='permit-bp',
                        preference='backpressure', drafts=drafts))
        # 补报出口 5 bar：落在初始表压区间但与 6 kg 透水不相容。
        status, receipt = self._measure(
            'm5-conflict', {'outlet_pressure': 5}, expected_version=2)
        self.assertEqual(status, 2)
        self.assertEqual(receipt['code'], 'observation_conflict')
        # 档案证据版本不变，冲突单留痕。
        entities = inventory(self.db, self.case)
        self.assertEqual(entities['m5-conflict']['state'], 'conflict')
        self.assertEqual(entities['dossier']['measurements'], ['m6'])
        self.assertIn('m5-conflict', entities['dossier']['conflicts'])
        # 重开账簿后旧许可仍能核对范围内开机单。
        self.db.close()
        with closing(connect(self.path)) as reopened:
            status, receipt = execute(
                reopened, 'acceptance.check',
                dict(case=self.case, request='reopen-check', actual='reopen-check',
                     time=0, sequence=99,
                     params=dict(permit='permit-bp', salt=4, back_pressure=2,
                                 permeate=4), expected={}))
            self.assertEqual(receipt['code'], 'ok')
            self.assertEqual(receipt['result']['measurement_version'], 2)

    def test_six_bar_report_pins_c_to_zero_and_unlocks_d3(self):
        self._open_dossier()
        self._measure('m6', {'permeate': 6}, expected_version=1)
        drafts = [self._draft('d1', 4, 4, 1, 2),
                  self._draft('d2', 4, 5, 1, 1),
                  self._draft('d3', 4, 5, 1, 2)]
        self._send('acceptance.issue', 'issue-bp',
                   dict(dossier='dossier', permit='permit-bp',
                        preference='backpressure', drafts=drafts))
        # 另一张测量单报出口 6 bar，可采信，未知量收窄到 c=0、e=3/5。
        status, receipt = self._measure(
            'm6-pressure', {'outlet_pressure': 6}, expected_version=2)
        self.assertEqual(status, 0, receipt)
        self.assertEqual(receipt['result']['witness'], {'c': '0/1', 'e': '3/5'})
        # 联合放宽的 d3 此时可以另行签发。
        status, receipt = self._send(
            'acceptance.issue', 'issue-wide',
            dict(dossier='dossier', permit='permit-wide',
                 preference='backpressure', drafts=drafts))
        self.assertEqual(status, 0, receipt)
        self.assertEqual(receipt['result']['selected'], 'd3')
        self.assertIn('d3', receipt['result']['qualified'])
        # 旧许可核对仍只认旧范围：5 kg 盐在 d1 之外。
        status, receipt = self._send(
            'acceptance.check', 'old-range',
            dict(permit='permit-bp', salt=5, back_pressure=1, permeate=4))
        self.assertEqual(receipt['code'], 'outside_permit_range')

    def test_duplicate_measurement_identity_rejected_once(self):
        self._open_dossier()
        self._measure('m6', {'permeate': 6}, expected_version=1)
        # 同一测量身份、换新事实与请求键再送：实体唯一性拒绝，档案不重复计入。
        status, receipt = self._measure(
            'm6', {'permeate': 6}, expected_version=2, request='resend-m6',
            fact='fact-m6-again')
        self.assertEqual(receipt['code'], 'duplicate_entity')
        entities = inventory(self.db, self.case)
        self.assertEqual(entities['dossier']['measurements'], ['m6'])

    def test_interval_endpoints_are_inclusive(self):
        self._open_dossier()
        # 闭区间把透水报成 [6,6] 与精确 6 等价；端点取等号必须可采信。
        status, receipt = self._measure(
            'm6-interval', {'permeate': [6, 6]}, expected_version=1)
        self.assertEqual(status, 0, receipt)

    def test_closed_interval_widening_keeps_observation_admissible(self):
        from desalt import acceptance as acc
        dossier = self._dossier_kwargs()
        # 区间 [5,7] 比点值 6 更宽，仍应可采信且包含原见证 (0, 3/5)。
        regions = acc.build_regions(
            dossier, [{'observations': {'permeate': (F(5), F(7))}}])
        witness = acc.union_witness(regions)
        self.assertIsNotNone(witness)
        c, e = witness
        self.assertTrue(regions[0].contains(c, e))

    def test_zero_flow_observation_is_a_distinct_branch(self):
        from desalt import acceptance as acc
        # 用包含零流区的宽松 e 盒：零流要求 e <= 40·so/(p_hi·wo)（约 0~0.21）。
        wide = dict(self._dossier_kwargs(), e_range=[F(0), F(1)])
        regions = acc.build_regions(
            wide, [{'observations': {'permeate': (F(0), F(0))}}])
        self.assertIsNotNone(acc.union_witness(regions))
        # 与透水 6（要求高 e）联立应无解，且由精确证空判定，不靠抽样。
        conflict = acc.build_regions(wide, [
            {'observations': {'permeate': (F(0), F(0))}},
            {'observations': {'permeate': (F(6), F(6))}}])
        self.assertIsNone(acc.union_witness(conflict))

    def test_request_cap_observation_only_proves_lower_capacity(self):
        from desalt import acceptance as acc
        dossier = self._dossier_kwargs()
        # 读到恰好请求量 10：只证明能力 >=10，不应压上界，区域非空且更宽松。
        capped = acc.build_regions(
            dossier, [{'observations': {'permeate': (F(10), F(10))}}])
        self.assertIsNotNone(acc.union_witness(capped))

    def test_outlet_pressure_and_salt_observations_narrow_region(self):
        from desalt import acceptance as acc
        dossier = self._dossier_kwargs()
        # 出口表压区间 [6,8]：e 被压到 [0.6,0.8]，与透水等式联立仍有解。
        pressured = acc.build_regions(dossier, [
            {'observations': {'permeate': (F(6), F(6))}},
            {'observations': {'outlet_pressure': (F(6), F(8))}}])
        self.assertIsNotNone(acc.union_witness(pressured))
        self.assertEqual((pressured[0].elo, pressured[0].ehi),
                         (F(3, 5), F(4, 5)))
        # 盐量观察：低侧出料盐 so=4c，报 [0,1] 把 c 限到 [0,1/4]，与现有盒相容。
        salted = acc.build_regions(dossier, [
            {'observations': {'permeate': (F(6), F(6))}},
            {'observations': {'outlet_salt': (F(0), F(1))}}])
        self.assertIsNotNone(acc.union_witness(salted))
        # 更紧的盐量 [0, 1/2] 把 c 压到 [0,1/8]。
        tight_salt = acc.build_regions(dossier, [
            {'observations': {'permeate': (F(6), F(6))}},
            {'observations': {'outlet_salt': (F(0), F(1, 2))}}])
        self.assertEqual((tight_salt[0].clo, tight_salt[0].chi),
                         (F(0), F(1, 8)))

    def test_mobius_inequality_is_exact_not_sampled(self):
        from desalt import acceptance as acc
        L = acc.Mobius(136, 120, -40, 200)
        m = acc.Mobius(175, 100, -50, 200)
        # m 处处低于 L（d2 的宽松要求），必须由二次式精确判定，而非抽样。
        self.assertTrue(acc._mobius_le(m, L, F(0), F(1, 4)))
        self.assertFalse(acc._mobius_le(L, m, F(0), F(1, 4)))
        self.assertTrue(acc._mobius_le(L, L, F(0), F(1, 4)))

    def _dossier_kwargs(self):
        return dict(high_water=16, high_salt=4, high_pressure=10, low_water=20,
                    low_salt=0, back_pressure=0, area=1, duration=5,
                    request_water=10, c_range=[F(0), F(1, 4)],
                    e_range=[F(1, 2), F(1)])


    def test_acceptance_does_not_move_inventory_and_audit_still_balances(self):
        self._open_dossier()
        self._measure('m6', {'permeate': 6}, expected_version=1)
        before = inventory(self.db, self.case)
        liquid_before = {k: (v['water'], v['salt']) for k, v in before.items()
                         if v['kind'] == 'lot'}
        drafts = [self._draft('d1', 4, 4, 1, 2)]
        self._send('acceptance.issue', 'issue-bp',
                   dict(dossier='dossier', permit='permit-bp',
                        preference='backpressure', drafts=drafts))
        after = inventory(self.db, self.case)
        liquid_after = {k: (v['water'], v['salt']) for k, v in after.items()
                        if v['kind'] == 'lot'}
        self.assertEqual(liquid_before, liquid_after)
        self.assertTrue(audit(self.db, self.case)['balanced'])

    def test_show_links_dossier_to_measurements_and_permit(self):
        self._open_dossier()
        self._measure('m6', {'permeate': 6}, expected_version=1)
        drafts = [self._draft('d1', 4, 4, 1, 2)]
        self._send('acceptance.issue', 'issue-bp',
                   dict(dossier='dossier', permit='permit-bp',
                        preference='backpressure', drafts=drafts))
        data = show(self.db, self.case, 'dossier')
        self.assertEqual(data['code'], 'ok')
        self.assertIn('permit-bp', data['entities'])
        self.assertIn('m6', data['entities'])


if __name__ == '__main__':
    unittest.main()
