"""Request normalization, transactional entry point, and persisted entities."""
import json
import sqlite3
from contextlib import contextmanager

from . import crystal, exchanger, lot, membrane
from .model import Rejected, dump, identity, natural, quantity, require


def plan(ctx, plan_id, intended_action, source, target, start, end, rule):
    require(start < end and intended_action in ACTIONS and intended_action != 'plan', 'invalid_plan')
    return ctx.create(plan_id, 'plan', intended_action=intended_action, source=source,
                      target=target, start=start, end=end, rule=rule)


# Field names have a fixed type so identifier strings are never read as numbers.
ACTIONS = {
    'plan': (plan, 'plan_id intended_action source target @start @end rule'),
    'lot.open': (lot.opening, 'target #water #salt #pressure'),
    'lot.split': (lot.split, 'source taken remainder #amount'),
    'membrane.configure': (membrane.configure, 'train rule @start @end #area #drop'),
    'membrane.run': (membrane.run, 'train source permeate brine @start #permeate_pressure #request_water'),
    'exchanger.open': (exchanger.open_pair, 'pair chamber_a chamber_b'),
    'exchanger.pump': (exchanger.pump, 'source target #boost'),
    'exchanger.fill': (exchanger.fill, 'chamber side source'),
    'exchanger.displace': (exchanger.displace, 'pair high_output low_output'),
    'exchanger.drain': (exchanger.drain, 'chamber'),
    'exchanger.depressurize': (exchanger.depressurize, 'pair'),
    'exchanger.reverse': (exchanger.reverse, 'pair'),
    'crystal.open': (crystal.open_tank, 'tank #water #dissolved #solid'),
    'crystal.admit': (crystal.admit, 'tank source'),
    'crystal.add-water': (crystal.add_water, 'tank source'),
    'crystal.evaporate': (crystal.evaporate, 'tank outlet #amount'),
    'crystal.harvest': (crystal.harvest, 'tank product #dry_crystal #entrained_water'),
    'crystal.order': (crystal.open_order, 'order tank *sources #limit'),
    'crystal.check': (crystal.check, 'order *packages ?capacity'),
    'crystal.ship': (crystal.ship, 'order *packages ?capacity'),
    'crystal.suggest': (crystal.suggest, 'order #capacity'),
}

NON_PHYSICAL = frozenset(('plan', 'crystal.check', 'crystal.suggest'))


def _cast_field(spec, raw):
    prefix, name = spec[0], spec.lstrip('#@*?')
    if prefix == '*':
        require(isinstance(raw, list) and raw and all(
            isinstance(item, str) and bool(item.strip()) for item in raw), 'invalid_parameters')
        return [identity(item) for item in raw]
    if prefix == '?':
        return None if raw is None else quantity(raw)
    return {'#': quantity, '@': natural}.get(prefix, identity)(raw)


def normalize(action, payload):
    mandatory = {'case', 'request', 'actual', 'time', 'sequence', 'params', 'expected'}
    optional = {'action', 'work_order', 'rejection'}
    require(isinstance(payload, dict) and mandatory <= payload.keys() <= mandatory | optional,
            'invalid_envelope')
    require(action in ACTIONS and payload.get('action', action) == action, 'invalid_action')
    specs = ACTIONS[action][1].split()
    fields = {spec.lstrip('#@*?'): spec for spec in specs}
    optional_fields = {spec.lstrip('#@*?') for spec in specs if spec[0] in '*?'}
    raw_params = payload['params']
    require(isinstance(raw_params, dict)
            and set(raw_params.keys()) <= fields.keys()
            and fields.keys() - optional_fields <= raw_params.keys(), 'invalid_parameters')
    expected = payload['expected']
    require(isinstance(expected, dict), 'invalid_expected_versions')
    result = {k: identity(payload[k]) for k in ('case', 'request', 'actual', 'work_order', 'rejection')
              if k in payload}
    result.update(action=action, time=natural(payload['time']), sequence=natural(payload['sequence']),
                  params={name: _cast_field(fields[name], raw_params[name])
                          if name in raw_params else None
                          for name in fields},
                  expected={identity(k): natural(v) for k, v in expected.items()})
    return result


SCHEMA = (
    'CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY CHECK(version=1))',
    'CREATE TABLE IF NOT EXISTS cases (id TEXT PRIMARY KEY)',
    '''CREATE TABLE IF NOT EXISTS facts (
        case_id TEXT REFERENCES cases(id), actual TEXT, body TEXT NOT NULL, receipt TEXT NOT NULL,
        PRIMARY KEY(case_id, actual))''',
    '''CREATE TABLE IF NOT EXISTS coordinates (
        case_id TEXT, second TEXT, sequence TEXT, actual TEXT NOT NULL,
        PRIMARY KEY(case_id, second, sequence),
        FOREIGN KEY(case_id, actual) REFERENCES facts(case_id, actual))''',
    '''CREATE TABLE IF NOT EXISTS requests (
        case_id TEXT REFERENCES cases(id), request TEXT, body TEXT NOT NULL, receipt TEXT NOT NULL,
        actual TEXT, PRIMARY KEY(case_id, request),
        FOREIGN KEY(case_id, actual) REFERENCES facts(case_id, actual))''',
    '''CREATE TABLE IF NOT EXISTS entities (
        case_id TEXT, id TEXT, kind TEXT NOT NULL, origin TEXT NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(case_id, id), FOREIGN KEY(case_id, origin) REFERENCES facts(case_id, actual)
        DEFERRABLE INITIALLY DEFERRED)''',
    'CREATE INDEX IF NOT EXISTS entities_kind ON entities(case_id, kind)',
)


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    db.execute('PRAGMA foreign_keys = ON')
    return db


@contextmanager
def transaction(db, immediate=True):
    db.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def initialize(db):
    with transaction(db):
        for sql in SCHEMA:
            db.execute(sql)
        db.execute('INSERT OR IGNORE INTO schema_version VALUES (1)')
    return {'code': 'ok', 'schema_version': 1}


class Context:
    def __init__(self, db, fact, enforce_versions=True):
        self.db = db
        self.case = fact['case']
        self.actual = fact['actual']
        self.coordinate = (fact['time'], fact['sequence'])
        self.expected = fact['expected']
        self.enforce_versions = enforce_versions
        self.seen = {}
        self.changed = {}

    def find(self, target):
        row = self.db.execute('SELECT body FROM entities WHERE case_id=? AND id=?',
                              (self.case, target)).fetchone()
        if row:
            entity = json.loads(row[0])
            self.seen.setdefault(target, entity['version'])
            return entity

    def get(self, target, kind):
        entity = self.find(target)
        require(entity is not None, 'entity_missing')
        require(entity['kind'] == kind, 'entity_kind')
        return entity

    def list(self, kind):
        return [json.loads(row[0]) for row in self.db.execute(
            'SELECT body FROM entities WHERE case_id=? AND kind=? ORDER BY id', (self.case, kind))]

    def create(self, target, kind, /, **fields):
        require(self.find(target) is None, 'duplicate_entity')
        entity = dict(**fields, id=target, kind=kind, version=1, origin=self.actual,
                      created_at=self.coordinate, last_action=self.actual)
        if kind == 'lot':
            entity['available_at'] = self.coordinate if entity['state'] == 'available' else None
        self.db.execute('INSERT INTO entities VALUES (?,?,?,?,?)',
                        (self.case, target, kind, self.actual, dump(entity)))
        self.changed[target] = entity
        return entity

    def create_record(self, name, kind, **fields):
        return self.create('@' + name + '/' + self.actual, kind, **fields)

    def update(self, entity, **changes):
        target = entity['id']
        if self.enforce_versions:
            require(target in self.expected, 'expected_version_required')
            require(self.expected[target] == entity['version'], 'version_conflict')
        updated = dict(entity, **changes, version=entity['version']+1, last_action=self.actual)
        self.db.execute('UPDATE entities SET body=? WHERE case_id=? AND id=?',
                        (dump(updated), self.case, target))
        self.changed[target] = updated
        return updated

    def apply(self, fact):
        for target, expected in self.expected.items():
            entity = self.find(target)
            require((entity['version'] if entity else 0) == expected, 'version_conflict')
        return ACTIONS[fact['action']][0](self, **fact['params'])


def _reply(code, fact, **fields):
    body = dict(code=code, **{k: fact[k] for k in ('case', 'request', 'actual', 'action')}, **fields)
    if 'work_order' in fact:
        body['work_order'] = fact['work_order']
    return body


def _store_request(db, fact, serialized, receipt, actual=None):
    db.execute('INSERT INTO requests VALUES (?,?,?,?,?)',
               (fact['case'], fact['request'], serialized, dump(receipt), actual))
    return json.loads(dump(receipt))


def _submit(db, fact):
    case, request, actual = (fact[k] for k in ('case', 'request', 'actual'))
    serialized = dump(fact)
    semantic = dump({k: v for k, v in fact.items() if k not in ('request', 'expected')})
    db.execute('INSERT OR IGNORE INTO cases VALUES (?)', (case,))
    prior = db.execute('SELECT body, receipt FROM requests WHERE case_id=? AND request=?',
                       (case, request)).fetchone()
    if prior:
        return json.loads(prior[1]) if prior[0] == serialized else _reply('request_conflict', fact)
    committed = db.execute('SELECT body, receipt FROM facts WHERE case_id=? AND actual=?',
                           (case, actual)).fetchone()
    if committed:
        if committed[0] == semantic:
            return _store_request(db, fact, serialized, json.loads(committed[1]), actual)
        return _store_request(db, fact, serialized, _reply('actual_conflict', fact))

    ctx = Context(db, fact)
    db.execute('SAVEPOINT business')
    try:
        physical = fact['action'] not in NON_PHYSICAL
        if physical:
            mark = db.execute('SELECT second, sequence FROM coordinates WHERE case_id=? ORDER BY rowid DESC LIMIT 1',
                              (case,)).fetchone()
            require(mark is None or tuple(map(int, mark)) < ctx.coordinate, 'watermark_conflict')
        if 'rejection' in fact:
            prior = db.execute('SELECT receipt FROM requests WHERE case_id=? AND request=?',
                               (case, fact['rejection'])).fetchone()
            require(prior is not None, 'invalid_rejection_reference')
            rejected = json.loads(prior[0])
            require('work_order' in fact and rejected['code'] not in ('ok', 'zero_flow')
                    and rejected.get('work_order') == fact['work_order'], 'invalid_rejection_reference')
        result = ctx.apply(fact)
    except Rejected as exc:
        db.execute('ROLLBACK TO business')
        db.execute('RELEASE business')
        return _store_request(db, fact, serialized, _reply(str(exc), fact, seen_versions=ctx.seen))
    db.execute('RELEASE business')
    code = 'zero_flow' if fact['action'] == 'membrane.run' and not result['water'] else 'ok'
    receipt = _reply(code, fact, result=result, entities=ctx.changed, seen_versions=ctx.seen)
    db.execute('INSERT INTO facts VALUES (?,?,?,?)', (case, actual, semantic, dump(receipt)))
    if physical:
        db.execute('INSERT INTO coordinates VALUES (?,?,?,?)',
                   (case, str(ctx.coordinate[0]), str(ctx.coordinate[1]), actual))
    return _store_request(db, fact, serialized, receipt, actual)


def execute(db, action, payload):
    try:
        fact = normalize(action, payload)
        with transaction(db):
            receipt = _submit(db, fact)
        return (0 if receipt['code'] in ('ok', 'zero_flow') else 2), receipt
    except Rejected as exc:
        return 2, {'code': str(exc)}
    except sqlite3.Error:
        return 3, {'code': 'storage_failure'}
