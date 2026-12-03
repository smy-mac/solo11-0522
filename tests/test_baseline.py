import json
import io

import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from desalt import crystal, exchanger, membrane
from desalt.__main__ import main
from desalt.audit import audit, inventory, show
from desalt.demo import FIXTURES, names, run_case
from desalt.ledger import connect, execute, initialize


ROOT = Path(__file__).resolve().parents[1]


def step(db, row, case):
    return execute(db, row['action'], dict(row['input'], case=case))


def request(action, actual, params, *, time=0, sequence=1, expected=None, key=None):
    return dict(case='case', request=key or actual, actual=actual, action=action, params=params,
                time=time, sequence=sequence, expected=expected or {})


class Baseline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for module in (membrane, exchanger, crystal):
            print(module.__file__, flush=True)
            if not Path(module.__file__).resolve().is_relative_to(ROOT):
                raise AssertionError(module.__file__)

    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory(prefix='desalt-test-'))
        self.path = Path(tmp)/'case.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)

    def fixture(self, case):
        return json.loads((FIXTURES/(case+'.json')).read_text(encoding='utf-8'))

    def submit(self, action, actual, params, **kwargs):
        return execute(self.db, action, request(action, actual, params, **kwargs))

    def opening(self, name='feed', water=20, salt=0, pressure=0, sequence=1):
        self.assertEqual(self.submit('lot.open', name+'-initial',
                                     dict(target=name, water=water, salt=salt, pressure=pressure),
                                     sequence=sequence)[0], 0)

    def test_all_fixtures_and_reopened_replays(self):
        self.assertEqual(len(names()), 9)
        for name in names():
            with self.subTest(case=name):
                original = run_case(self.db, name)
                with closing(connect(self.path)) as reopened:
                    self.assertEqual(run_case(reopened, name), original)
                self.assertTrue(original['audit']['balanced'])

    def test_exchanger_before_second_fill_and_after_reverse(self):
        case = 'membrane-to-recovery'
        rows = self.fixture(case)
        for row in rows[:10]:
            step(self.db, row, case)
        stored = inventory(self.db, case)
        self.assertEqual(stored['A']['state'], 'full')
        self.assertEqual(stored['high']['state'], 'in_chamber')
        self.assertEqual(stored['short']['state'], 'available')
        self.assertEqual(audit(self.db, case)['contributions']['transferred_energy'], '0/1')
        final = run_case(self.db, case)['audit']
        self.assertEqual(final['contributions']['transferred_energy'], '16000/1')
        self.assertEqual(final['contributions']['pump_energy'], '0/1')
        stored = inventory(self.db, case)
        self.assertEqual((stored['A']['side'], stored['B']['side'], stored['A']['round']), ('low', 'high', 2))
        self.assertEqual(stored['spent']['state'], 'available')
        self.assertEqual(len([item for item in stored.values() if item['kind'] == 'recovery']), 1)

    def test_carryover_mass_and_lineage(self):
        case = 'carryover-to-flux'
        run_case(self.db, case)
        data = show(self.db, case, 'p')
        self.assertTrue({'high', 'low', 'boosted', 'rule'} <= data['entities'].keys())
        self.assertIn('flux', data['facts'])
        report = audit(self.db, case)
        self.assertEqual(report['stored']['water'], '56/1')
        self.assertEqual(report['stored']['salt'], '4/1')
        self.assertEqual(report['contributions']['transferred_energy'], '16000/1')

    def test_sqlite_admission_abort_and_lost_receipt_then_harvest_abort(self):
        case = 'brine-to-wet-salt'
        rows = self.fixture(case)
        for row in rows[:11]:
            step(self.db, row, case)
        before = inventory(self.db, case)
        self.db.execute('''CREATE TRIGGER interrupt_admission BEFORE UPDATE ON entities
            WHEN OLD.id='tank' AND json_extract((SELECT body FROM entities
                WHERE case_id=OLD.case_id AND id='spent'),'$.state')='consumed'
            BEGIN SELECT RAISE(ABORT,'interrupted after source was debited'); END''')
        self.assertEqual(step(self.db, rows[11], case), (3, {'code': 'storage_failure'}))
        self.db.close()
        with closing(connect(self.path)) as reopened:
            self.assertEqual(inventory(reopened, case), before)
            self.assertEqual(show(reopened, case, 'r12')['code'], 'entity_missing')
            reopened.execute('DROP TRIGGER interrupt_admission')
            self.assertEqual(step(reopened, rows[11], case)[0], 0)
        with closing(connect(self.path)) as reopened:
            alias = dict(rows[11]['input'], request='after-disconnect', case=case, expected={'spent': 999})
            status, receipt = execute(reopened, 'crystal.admit', alias)
            self.assertEqual(status, 0)
            self.assertEqual(receipt['request'], 'r12')
            self.assertEqual(inventory(reopened, case)['tank']['version'], 2)
            for row in rows[12:15]:
                step(reopened, row, case)
            before_harvest = inventory(reopened, case)
            self.assertEqual(tuple(before_harvest['tank'][k] for k in ('water','dissolved','solid')),
                             ('80/1','24/1','3/1'))
            reopened.execute('''CREATE TRIGGER interrupt_harvest BEFORE INSERT ON entities
                WHEN NEW.kind='wet_salt' BEGIN SELECT RAISE(ABORT,'product insert interrupted'); END''')
            self.assertEqual(step(reopened, rows[15], case)[0], 3)
            self.assertEqual(inventory(reopened, case), before_harvest)
            reopened.execute('DROP TRIGGER interrupt_harvest')
        with closing(connect(self.path)) as reopened:
            final = run_case(reopened, case)
            self.assertEqual(final['audit']['stored']['heat_kj'], '23000/1')
            self.assertEqual(final['audit']['stored']['evaporated_water'], '10/1')

    def test_independent_connections_compete(self):
        self.opening()
        barrier = Barrier(2)

        def compete(index):
            with closing(connect(self.path)) as db:
                barrier.wait(timeout=5)
                return execute(db, 'exchanger.pump', request(
                    'exchanger.pump', f'pump-{index}', dict(source='feed',target=f'out-{index}',boost=10),
                    sequence=2+index, expected={'feed':1}))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(compete, range(2)))
        self.assertEqual(sorted(result[0] for result in results), [0, 2])
        loser = next(result[1] for result in results if result[0] == 2)
        self.assertIn(loser['code'], ('watermark_conflict', 'version_conflict'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM facts').fetchone()[0], 2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM requests').fetchone()[0], 3)
        report = audit(self.db, 'case')
        self.assertTrue(report['balanced'])
        self.assertEqual(report['contributions']['pump_energy'], '20000/1')

    def test_normalized_identity_version_and_watermark(self):
        self.opening()
        params = dict(source='feed',target='raised',boost='2.50')
        status, original = self.submit('exchanger.pump','move',params,sequence=2,expected={'feed':1})
        self.assertEqual(status, 0)
        params['boost'] = '5/2'
        self.assertEqual(self.submit('exchanger.pump','move',params,sequence=2,expected={'feed':1}), (0, original))
        self.assertEqual(self.submit('exchanger.pump','move',params,sequence=2,key='new',expected={'feed':0}), (0, original))
        self.assertEqual(self.submit('exchanger.pump','move',params,sequence=3)[1]['code'], 'request_conflict')
        self.assertEqual(self.submit('exchanger.pump','move',params,sequence=3,key='changed')[1]['code'], 'actual_conflict')
        self.assertEqual(self.submit('exchanger.pump','stale',params,sequence=3,expected={'feed':1})[1]['code'], 'version_conflict')
        self.assertEqual(self.submit('exchanger.pump','late',params,sequence=2)[1]['code'], 'watermark_conflict')

    def test_plan_leaves_inventory_and_time_intact(self):
        self.opening()
        result = self.submit('plan','intention',dict(plan_id='plan', intended_action='membrane.run',
                            source='feed', target='later', start=100, end=110, rule='not-published'), time=500)
        self.assertEqual(result[0], 0)
        self.assertEqual(inventory(self.db,'case')['feed']['version'], 1)
        self.assertEqual(self.submit('lot.split','split',dict(source='feed',taken='part',remainder='rest',amount=5),
                                     sequence=2,expected={'feed':1})[0], 0)
        self.assertTrue(audit(self.db,'case')['balanced'])

    def test_exactness_validation_and_tampered_balance(self):
        for bad in (True, 0.1, '1/0', '1e-2', 'NaN'):
            with self.subTest(bad=bad):
                self.assertEqual(self.submit('lot.open','bad',dict(target='bad', water=bad,salt=0,pressure=0)),
                                 (2, {'code':'invalid_quantity'}))
        huge = 10**100+1
        self.opening(water=f'{huge}/3', pressure='2/7')
        self.assertEqual(inventory(self.db,'case')['feed']['water'], f'{huge}/3')
        self.assertTrue(audit(self.db,'case')['balanced'])
        self.db.execute("UPDATE entities SET body=json_set(body,'$.water','1/3') WHERE id='feed'")
        report = audit(self.db, 'case')
        self.assertFalse(report['balanced'])
        self.assertEqual(report['difference']['water'], f'-{10**100}/3')
        self.assertIn('feed', report['entity_mismatches'])

    def test_interval_availability_rule_overlap_and_temporal_interlock(self):
        self.opening('feed',20,pressure=8)
        self.assertEqual(self.submit('membrane.configure','config',dict(train='train',rule='rule',start=0,end=50,
                                                                      area=1,drop=0), sequence=2)[0],0)
        status, reply = self.submit('membrane.configure','overlap',dict(train='train',rule='bad',start=10,end=20,
                                                                       area=1,drop=0),sequence=3)
        self.assertEqual((status,reply['code']),(2,'rule_overlap'))
        self.assertEqual(self.submit('exchanger.pump','boost',dict(source='feed',target='boosted',boost=1),
                                     time=2,expected={'feed':1})[0],0)
        params = dict(train='train',source='boosted',permeate='p',brine='b',start=1,permeate_pressure=0,request_water=1)
        self.assertEqual(self.submit('membrane.run','run',params,time=5,expected={'boosted':1})[1]['code'],
                         'lot_not_available_at_start')
        params['start']=2
        self.assertEqual(self.submit('membrane.run','run',params,time=5,key='corrected',expected={'boosted':1})[0],0)
        params.update(source='b',permeate='p2',brine='b2',start=4)
        self.assertEqual(self.submit('membrane.run','overlap-run',params,time=6,expected={'b':1})[1]['code'],'run_overlap')
        params['start']=5
        self.assertEqual(self.submit('membrane.run','next',params,time=6,expected={'b':1})[0],0)

    def test_cli_exercises_local_input(self):
        def cli(*args):
            output = io.StringIO()
            with redirect_stdout(output):
                status = main(list(map(str, args)))
            return status, json.loads(output.getvalue())

        self.assertEqual(cli('--db', self.path, 'init')[0], 0)
        path = self.path.with_suffix('.json')
        path.write_text(json.dumps(request('lot.open', 'open',
                        dict(target='feed', water=2, salt='1/3', pressure=3))), encoding='utf-8')
        status, receipt = cli('lot', 'open', '--input', path, '--db', self.path)
        self.assertEqual(status, 0)
        self.assertEqual(receipt['entities']['feed']['salt'], '1/3')
        _, query = cli('show', '--case', 'case', '--id', 'feed', '--db', self.path)
        self.assertEqual(query['entity']['origin'], 'open')
        _, report = cli('audit', '--case', 'case', '--db', self.path)
        self.assertTrue(report['balanced'])
