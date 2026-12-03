"""Rebuild case inventory from committed inputs and check material and energy accounts."""
import json
from contextlib import closing
from fractions import Fraction

from . import lot
from .ledger import Context, connect, initialize, normalize, transaction
from .model import dump, quantity


def inventory(db, case):
    return {key: json.loads(body) for key, body in db.execute(
        'SELECT id,body FROM entities WHERE case_id=? ORDER BY id', (case,))}


def totals(items):
    water = salt = pressure = heat = evaporated = Fraction(0)
    for item in items.values():
        kind = item['kind']
        if kind == 'lot' and item['state'] in ('available', 'in_chamber', 'pending', 'reserved'):
            water += quantity(item['water'])
            salt += quantity(item['salt'])
            pressure += lot.energy(item)
        elif kind == 'crystal_tank':
            water += quantity(item['water'])
            salt += quantity(item['dissolved']) + quantity(item['solid'])
        elif kind == 'wet_salt':
            water += quantity(item['entrained_water'])
            salt += quantity(item['dry_crystal']) + quantity(item['entrained_salt'])
        elif kind == 'evaporation':
            water += quantity(item['water'])
            salt += quantity(item['salt'])
            evaporated += quantity(item['water'])
            heat += quantity(item['heat_kj'])
    return dict(water=water, salt=salt, pressure=pressure, heat_kj=heat, evaporated_water=evaporated)


def subtract(left, right):
    return {key: value-right[key] for key, value in left.items()}


CONTRIBUTIONS = ('external_water', 'external_salt', 'external_pressure', 'pump_energy',
                 'membrane_loss', 'exchanger_loss', 'transferred_energy', 'heat_kj', 'evaporated_water')


def accounted(flow):
    return dict(water=flow['external_water'], salt=flow['external_salt'],
                pressure=flow['external_pressure']+flow['pump_energy']-flow['membrane_loss']-flow['exchanger_loss'],
                heat_kj=flow['heat_kj'], evaporated_water=flow['evaporated_water'])


def audit(db, case):
    with transaction(db, immediate=False):
        actual = inventory(db, case)
        rows = db.execute('SELECT actual,body,receipt FROM facts WHERE case_id=? ORDER BY rowid', (case,)).fetchall()
    running = dict.fromkeys(CONTRIBUTIONS, Fraction(0))
    actions = []
    evidence_mismatches = []
    with closing(connect(':memory:')) as rebuilt:
        initialize(rebuilt)
        with transaction(rebuilt):
            rebuilt.execute('INSERT INTO cases VALUES (?)', (case,))
            before = totals({})
            for actual_id, body, receipt in rows:
                data = json.loads(body)
                fact = normalize(data['action'], dict(data, request='audit', expected={}))
                result = Context(rebuilt, fact, enforce_versions=False).apply(fact)
                rebuilt.execute('INSERT INTO facts VALUES (?,?,?,?)', (case, actual_id, body, receipt))
                after = totals(inventory(rebuilt, case))
                flow = {key: quantity(result.get(key, 0)) for key in CONTRIBUTIONS}
                delta = subtract(subtract(after, before), accounted(flow))
                for key, value in flow.items():
                    running[key] += value
                if dump(result) != dump(json.loads(receipt)['result']):
                    evidence_mismatches.append(actual_id)
                actions.append(dict(actual=actual_id, action=fact['action'], contributions=flow, difference=delta))
                before = after
            expected = inventory(rebuilt, case)
    differences = {key: {'expected': expected.get(key), 'stored': actual.get(key)}
                   for key in sorted(expected.keys() | actual.keys()) if expected.get(key) != actual.get(key)}
    totals_stored = totals(actual)
    difference = subtract(totals_stored, accounted(running))
    balanced = not (differences or evidence_mismatches or any(difference.values()) or
                    any(any(row['difference'].values()) for row in actions))
    return json.loads(dump(dict(code='ok' if balanced else 'audit_mismatch', case=case, balanced=balanced,
                                stored=totals_stored, expected=totals(expected), difference=difference,
                                contributions=running, actions=actions, entity_mismatches=differences,
                                evidence_mismatches=evidence_mismatches)))


def _references(value, entities):
    if isinstance(value, str) and value in entities:
        yield value
    elif isinstance(value, list):
        for entry in value:
            yield from _references(entry, entities)
    elif isinstance(value, dict):
        for entry in value.values():
            yield from _references(entry, entities)


def show(db, case, target):
    with transaction(db, immediate=False):
        entities = inventory(db, case)
        facts = {actual: {'fact': json.loads(body), 'receipt': json.loads(receipt)}
                 for actual, body, receipt in db.execute(
                     'SELECT actual,body,receipt FROM facts WHERE case_id=? ORDER BY rowid', (case,))}
        request = db.execute('SELECT receipt FROM requests WHERE case_id=? AND request=?', (case, target)).fetchone()
    if target not in entities and target not in facts:
        return {'code': 'ok', 'receipt': json.loads(request[0])} if request else {'code': 'entity_missing'}
    linked = {}
    pending = {target} if target in entities else set()
    selected = {target} if target in facts else set()
    if target in entities:
        selected.update(key for key, entry in facts.items()
                        if target in _references(entry['fact']['params'], entities))
    visited_facts = set()
    while pending or selected - visited_facts:
        while pending:
            key = pending.pop()
            item = entities[key]
            linked[key] = item
            selected.update(k for k in (item.get('origin'), item.get('last_action')) if k in facts)
            pending.update(set(_references(item, entities)) - linked.keys())
        for key in selected - visited_facts:
            row = facts[key]
            pending.update(set(_references(row['fact']['params'], entities)) - linked.keys())
            pending.update(set(_references(row['receipt']['result'], entities)) - linked.keys())
            visited_facts.add(key)
    return dict(code='ok', case=case, id=target, entity=entities.get(target), entities=linked,
                facts={key: row for key, row in facts.items() if key in selected})
