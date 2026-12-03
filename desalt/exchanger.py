from fractions import Fraction

from . import lot
from .model import require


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
                   load=None, pending=None, fill_receipt=None, capacity=20)
    return dict(pair=pair, chambers=[chamber_a, chamber_b])


def fill(ctx, chamber, side, source):
    cell = ctx.get(chamber, 'chamber')
    require(cell['side'] == side, 'wrong_side')
    require(cell['state'] == 'empty', 'chamber_not_empty')
    feed = lot.usable(ctx, source)
    require(lot.mass(feed) == cell['capacity'], 'fill_mass')
    pressure = lot.composition(feed)['pressure']
    require(pressure > 0 if side == 'high' else pressure == 0, 'fill_pressure')
    lot.consume(ctx, feed, chamber, 'in_chamber')
    ctx.update(cell, state='full', load=source, fill_receipt=ctx.actual)
    return dict(chamber=chamber, source=source, round=cell['round'], side=side)


def chambers(ctx, pair):
    assembly = ctx.get(pair, 'exchanger_pair')
    return assembly, [ctx.get(c, 'chamber') for c in assembly['chambers']]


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
        mixed = lot.liquid((99*own['water']+other['water'])/100,
                           (99*own['salt']+other['salt'])/100, pressure)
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
                   pending=None, fill_receipt=None)
    ctx.update(assembly, round=round_number)
    return dict(pair=pair, round=round_number)
