from fractions import Fraction
from itertools import permutations

from . import lot, membrane
from .model import quantity, require


def pump(ctx, source, target, boost):
    feed = lot.usable(ctx, source)
    require(boost > 0, 'invalid_boost')
    water, salt, pressure = lot.composition(feed).values()
    lot.consume(ctx, feed, target)
    discharge = lot.liquid(water, salt, pressure + boost)
    lot.create(ctx, target, discharge, [source])
    pumped = dict(source=source, target=target, boost=boost, input_energy=lot.energy(feed),
                  output_energy=lot.energy(discharge), pump_energy=lot.mass(feed)*boost*100)
    ctx.create_record('pump', 'pump', **pumped)
    return pumped


def open_pair(ctx, pair, chamber_a, chamber_b):
    ctx.create(pair, 'exchanger_pair', chambers=[chamber_a, chamber_b], round=1)
    for chamber, side in ((chamber_a, 'high'), (chamber_b, 'low')):
        ctx.create(chamber, 'chamber', pair=pair, side=side, round=1, state='empty',
                   load=None, pending=None, fill_receipt=None, capacity=20, reservation=None)
    return dict(pair=pair, chambers=[chamber_a, chamber_b])


def fill(ctx, chamber, side, source):
    cell = ctx.get(chamber, 'chamber')
    require(cell['side'] == side, 'wrong_side')
    require(cell['state'] == 'empty', 'chamber_not_empty')
    feed = ctx.get(source, 'lot')
    held = feed.get('reservation')
    if feed['state'] == 'reserved':
        # 签单归到某轮某侧的料只允许在那个位置装入。
        require(held is not None and held['chamber'] == chamber and held['side'] == side
                and held['round'] == cell['round'], 'assignment_mismatch')
    else:
        require(feed['state'] == 'available', 'lot_unavailable')
    booked = cell.get('reservation')
    require(booked is None or booked['source'] == source, 'assignment_mismatch')
    require(lot.mass(feed) == cell['capacity'], 'fill_mass')
    pressure = lot.composition(feed)['pressure']
    require(pressure > 0 if side == 'high' else pressure == 0, 'fill_pressure')
    lot.consume(ctx, feed, chamber, 'in_chamber', **({'reservation': None} if held else {}))
    ctx.update(cell, state='full', load=source, fill_receipt=ctx.actual, reservation=None)
    return dict(chamber=chamber, source=source, round=cell['round'], side=side)


def chambers(ctx, pair):
    assembly = ctx.get(pair, 'exchanger_pair')
    return assembly, [ctx.get(c, 'chamber') for c in assembly['chambers']]


def mixture(own, other, pressure):
    return lot.liquid((99*own['water']+other['water'])/100,
                      (99*own['salt']+other['salt'])/100, pressure)


def displace(ctx, pair, high_output, low_output):
    assembly, cells = chambers(ctx, pair)
    require(all(c['state'] == 'full' and c['round'] == assembly['round'] for c in cells),
            'both_chambers_must_be_full')
    high, low = sorted(cells, key=lambda cell: cell['side'])
    hi, lo = [ctx.get(c['load'], 'lot') for c in (high, low)]
    hi_liq, lo_liq = lot.composition(hi), lot.composition(lo)
    parents = [hi['id'], lo['id']]
    output = {}
    for cell, own, other, target, pressure in (
        (high, hi_liq, lo_liq, high_output, 0),
        (low, lo_liq, hi_liq, low_output, hi_liq['pressure'] * Fraction(4, 5)),
    ):
        mixed = mixture(own, other, pressure)
        output[cell['side']] = dict(id=target, **mixed)
        lot.create(ctx, target, mixed, parents, 'pending', cell['id'])
        ctx.update(cell, state='pending', pending=target)
    for feed in (hi, lo):
        lot.consume(ctx, feed, ctx.actual)
    incoming = lot.energy(hi) + lot.energy(lo)
    transferred = lot.energy(output['low'])
    result = dict(pair=pair, round=assembly['round'], outputs=output, input_energy=incoming,
                  transferred_energy=transferred, exchanger_loss=incoming-transferred)
    ctx.create_record('recovery', 'recovery', **result)
    return result


def drain(ctx, chamber):
    cell = ctx.get(chamber, 'chamber')
    require(cell['state'] == 'pending', 'nothing_to_drain')
    item = ctx.get(cell['pending'], 'lot')
    require(item['state'] == 'pending', 'nothing_to_drain')
    ctx.update(item, state='available', destination=None, available_at=ctx.coordinate,
               drained_by=ctx.actual)
    ctx.update(cell, state='drained')
    return dict(chamber=chamber, released=item['id'])


def depressurize(ctx, pair):
    _, cells = chambers(ctx, pair)
    require(all(c['state'] == 'drained' for c in cells), 'both_chambers_must_be_drained')
    for cell in cells:
        ctx.update(cell, state='depressurized')
    return dict(pair=pair, empty_pressure_energy=0)


def reverse(ctx, pair):
    assembly, cells = chambers(ctx, pair)
    require(all(c['state'] == 'depressurized' for c in cells), 'both_chambers_must_be_depressurized')
    round_number = assembly['round'] + 1
    for cell in cells:
        ctx.update(cell, state='empty', round=round_number,
                   side='low' if cell['side'] == 'high' else 'high', load=None,
                   pending=None, fill_receipt=None, reservation=None)
    ctx.update(assembly, round=round_number)
    return dict(pair=pair, round=round_number)


def _demand(entry):
    require(isinstance(entry, dict), 'invalid_assignment')
    require(set(entry) == {'pair', 'train', 'start', 'end', 'permeate_pressure',
                           'request_water', 'minimum_water'}, 'invalid_assignment')
    pair, train = entry['pair'], entry['train']
    require(isinstance(pair, str) and pair.strip() and isinstance(train, str) and train.strip(),
            'invalid_assignment')
    start, end = entry['start'], entry['end']
    require(type(start) is int and type(end) is int and 0 <= start < end, 'invalid_assignment')
    permeate_pressure = quantity(entry['permeate_pressure'])
    request_water = quantity(entry['request_water'])
    minimum_water = quantity(entry['minimum_water'])
    require(permeate_pressure >= 0 and request_water >= 0 and minimum_water >= 0,
            'invalid_assignment')
    return dict(pair=pair, train=train, start=start, end=end,
                permeate_pressure=permeate_pressure, request_water=request_water,
                minimum_water=minimum_water)


def _expected_through(demand, hi, lo):
    hi_liq, lo_liq = lot.composition(hi), lot.composition(lo)
    boosted = mixture(lo_liq, hi_liq, hi_liq['pressure'] * Fraction(4, 5))
    if not boosted['water']:
        return Fraction(0)
    return membrane.flux(boosted['water'], boosted['salt'], boosted['pressure'],
                         quantity(demand['rule']['area']), demand['permeate_pressure'],
                         demand['end'] - demand['start'], demand['request_water'])


def assign(ctx, ticket, high, low, items):
    require(isinstance(high, list) and isinstance(low, list)
            and isinstance(items, list) and items, 'invalid_assignment')
    require(all(isinstance(v, str) and v.strip() for v in (*high, *low)), 'invalid_assignment')
    require(len({*high, *low}) == len(high) + len(low), 'invalid_assignment')
    demands = [_demand(entry) for entry in items]
    require(len({d['pair'] for d in demands}) == len(demands), 'invalid_assignment')
    for index, demand in enumerate(demands):
        for other in demands[index+1:]:
            require(demand['train'] != other['train']
                    or not membrane.overlaps(demand['start'], demand['end'], other),
                    'invalid_assignment')
    highs = [lot.usable(ctx, source) for source in high]
    lows = [lot.usable(ctx, source) for source in low]
    for items_pool, side in ((highs, 'high'), (lows, 'low')):
        for item in items_pool:
            require(lot.mass(item) == 20, 'fill_mass')
            pressure = lot.composition(item)['pressure']
            require(pressure > 0 if side == 'high' else pressure == 0, 'fill_pressure')
    steps = ctx.list('membrane_step')
    for demand in demands:
        assembly, cells = chambers(ctx, demand['pair'])
        require(all(c['state'] == 'empty' for c in cells), 'chamber_not_empty')
        require(all(c.get('reservation') is None for c in cells), 'chamber_reserved')
        train = ctx.get(demand['train'], 'membrane_train')
        rules = [ctx.get(r, 'membrane_rule') for r in train['rules']]
        valid = [r for r in rules if r['created_at'][0] <= demand['start']
                 and r['start'] <= demand['start'] and demand['end'] <= r['end']]
        require(len(valid) == 1, 'rule_unavailable_for_interval')
        require(not any(s['train'] == demand['train']
                        and membrane.overlaps(demand['start'], demand['end'], s)
                        for s in steps), 'run_overlap')
        require(ctx.coordinate[0] <= demand['start'], 'invalid_assignment')
        high_cell, low_cell = sorted(cells, key=lambda cell: cell['side'])
        demand.update(rule=valid[0], round=assembly['round'],
                      high_cell=high_cell, low_cell=low_cell)
    count = len(demands)
    best = None
    for hi_pick in permutations(range(len(highs)), count):
        for lo_pick in permutations(range(len(lows)), count):
            throughs = [_expected_through(demand, highs[hi_pick[i]], lows[lo_pick[i]])
                        for i, demand in enumerate(demands)]
            if any(throughs[i] < demands[i]['minimum_water'] for i in range(count)):
                continue
            margins = sorted(throughs[i] - demands[i]['minimum_water'] for i in range(count))
            names = tuple((high[hi_pick[i]], low[lo_pick[i]]) for i in range(count))
            if best is None or margins > best[0] or (margins == best[0] and names < best[1]):
                best = (margins, names, hi_pick, lo_pick, throughs)
    require(best is not None, 'no_feasible_assignment')
    _, _, hi_pick, lo_pick, throughs = best
    booked = []
    for i, demand in enumerate(demands):
        through = throughs[i]
        booked.append(dict(pair=demand['pair'], train=demand['train'], rule=demand['rule']['id'],
                           high=high[hi_pick[i]], low=low[lo_pick[i]], round=demand['round'],
                           start=demand['start'], end=demand['end'],
                           permeate_pressure=demand['permeate_pressure'],
                           request_water=demand['request_water'],
                           minimum_water=demand['minimum_water'],
                           expected_water=through, margin=through - demand['minimum_water']))
    ctx.create(ticket, 'assignment', items=booked)
    for i, demand in enumerate(demands):
        for item, cell, side in ((highs[hi_pick[i]], demand['high_cell'], 'high'),
                                 (lows[lo_pick[i]], demand['low_cell'], 'low')):
            ctx.update(item, state='reserved', destination=ticket,
                       reservation=dict(assignment=ticket, chamber=cell['id'], side=side,
                                        round=demand['round']))
            ctx.update(cell, reservation=dict(assignment=ticket, source=item['id'],
                                              round=demand['round']))
    return dict(ticket=ticket, items=booked)
