"""Run the shipped offline cases through the transactional production entry point."""
import json
from pathlib import Path

from .audit import audit
from .ledger import execute


FIXTURES = Path(__file__).resolve().parent.parent / 'fixtures'


def names():
    return sorted(path.stem for path in FIXTURES.glob('*.json'))


def subset(actual, expected, path='receipt'):
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            raise AssertionError(f'{path}: {actual!r}')
        for key, value in expected.items():
            subset(actual.get(key), value, f'{path}.{key}')
    elif actual != expected:
        raise AssertionError(f'{path}: {actual!r} != {expected!r}')


def run_case(db, name):
    rows = json.loads((FIXTURES / (name+'.json')).read_text(encoding='utf-8'))
    receipts = []
    for row in rows:
        payload = dict(row['input'], case=name)
        status, receipt = execute(db, row['action'], payload)
        if status == 3:
            raise OSError('storage_failure')
        subset(receipt, row['assert'], payload['request'])
        receipts.append(receipt)
    report = audit(db, name)
    subset(report, {'balanced': True}, name)
    return dict(case=name, receipts=receipts, audit=report)
