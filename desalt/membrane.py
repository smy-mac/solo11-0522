from fractions import Fraction

from . import lot
from .model import quantity, require


def overlaps(start, end, other):
    return start < other['end'] and other['start'] < end


def flux(water, salt, pressure, area, permeate_pressure, duration, request_water):
    osmotic = 40 * salt / water
    effective = pressure - permeate_pressure - osmotic
    return min(water, Fraction(1, 5) * area * max(0, effective) * duration, request_water)


def configure(ctx, train, rule, start, end, area, drop):
    require(start < end and area > 0 and drop >= 0, 'invalid_rule')
    existing = ctx.find(train)
    if existing is None:
        ctx.create(train, 'membrane_train', rules=[rule])
    else:
        existing = ctx.get(train, 'membrane_train')
        require(not any(overlaps(start, end, ctx.get(r, 'membrane_rule'))
                        for r in existing['rules']), 'rule_overlap')
        ctx.update(existing, rules=[*existing['rules'], rule])
    ctx.create(rule, 'membrane_rule', train=train, start=start, end=end, area=area, drop=drop)
    return dict(train=train, rule=rule)


def run(ctx, train, source, permeate, brine, start, permeate_pressure, request_water):
    end = ctx.coordinate[0]
    require(start < end, 'invalid_run_interval')
    train_item = ctx.get(train, 'membrane_train')
    rules = [ctx.get(r, 'membrane_rule') for r in train_item['rules']]
    valid = [r for r in rules if r['created_at'][0] <= start and r['start'] <= start and end <= r['end']]
    require(len(valid) == 1, 'rule_unavailable_for_interval')
    rule = valid[0]
    require(not any(step['train'] == train and overlaps(start, end, step)
                    for step in ctx.list('membrane_step')), 'run_overlap')
    feed = lot.usable(ctx, source)
    require(feed['available_at'][0] <= start, 'lot_not_available_at_start')
    water, salt, pressure = lot.composition(feed).values()
    drop = quantity(rule['drop'])
    require(water > 0, 'zero_feed_water')
    require(0 <= permeate_pressure <= pressure and drop <= pressure and request_water >= 0,
            'invalid_run_parameters')
    osmotic = 40 * salt / water
    effective = pressure - permeate_pressure - osmotic
    through = flux(water, salt, pressure, quantity(rule['area']), permeate_pressure,
                   end - start, request_water)
    carry = through * salt / water / 50
    out_permeate = lot.liquid(through, carry, permeate_pressure)
    out_brine = lot.liquid(water - through, salt - carry, pressure - drop)
    incoming = lot.energy(feed)
    outgoing = incoming
    outputs = {}
    reason = None
    if through:
        require(permeate != brine, 'duplicate_entity')
        lot.consume(ctx, feed, ctx.actual)
        for name, target, stream in (('permeate', permeate, out_permeate), ('brine', brine, out_brine)):
            if lot.mass(stream):
                lot.create(ctx, target, stream, [source])
            outputs[name] = dict(id=target if lot.mass(stream) else None, **stream,
                                 pressure_energy=lot.energy(stream))
        outgoing = lot.energy(out_permeate) + lot.energy(out_brine)
    else:
        reason = ('no_request' if request_water == 0 else
                  'osmotic_equilibrium' if effective == 0 else 'below_osmotic_pressure')
    result = dict(train=train, source=source, rule=rule['id'], start=start, end=end,
                  osmotic_pressure=osmotic, inlet_pressure=pressure,
                  permeate_pressure=permeate_pressure, brine_pressure=pressure-drop,
                  outputs=outputs, water=through, permeated_salt=carry, reason=reason,
                  input_energy=incoming, output_energy=outgoing, membrane_loss=incoming-outgoing)
    ctx.create_record('step', 'membrane_step', **result)
    return result
