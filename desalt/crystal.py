from fractions import Fraction

from . import lot
from .model import quantity, require


def balance(water, total_salt):
    dissolved = min(total_salt, Fraction(3, 10)*water)
    return dict(water=water, dissolved=dissolved, solid=total_salt-dissolved)


def phases(tank):
    return {key: quantity(tank[key]) for key in ('water', 'dissolved', 'solid')}


def open_tank(ctx, tank, water, dissolved, solid):
    initial = dict(water=water, dissolved=dissolved, solid=solid)
    require(all(x >= 0 for x in initial.values()) and
            initial == balance(water, dissolved+solid), 'invalid_initial_phases')
    ctx.create(tank, 'crystal_tank', **initial)
    return dict(tank=tank, after=initial, external_water=water, external_salt=dissolved+solid)


def admit(ctx, tank, source, pure=False):
    cell = ctx.get(tank, 'crystal_tank')
    feed = lot.usable(ctx, source)
    water, salt, pressure = lot.composition(feed).values()
    require(pressure == 0, 'pressurized_feed')
    require(not pure or salt == 0, 'pure_water_required')
    before = phases(cell)
    after = balance(before['water']+water, before['dissolved']+before['solid']+salt)
    lot.consume(ctx, feed, tank)
    ctx.update(cell, **after)
    return dict(tank=tank, source=source, before=before, after=after)


def add_water(ctx, tank, source):
    return admit(ctx, tank, source, pure=True)


def evaporate(ctx, tank, outlet, amount):
    cell = ctx.get(tank, 'crystal_tank')
    before = phases(cell)
    require(0 < amount <= before['water'], 'evaporation_amount')
    after = balance(before['water']-amount, before['dissolved']+before['solid'])
    heat = 2300*amount
    ctx.update(cell, **after)
    ctx.create(outlet, 'evaporation', tank=tank, water=amount, salt=Fraction(0), heat_kj=heat)
    return dict(tank=tank, outlet=outlet, before=before, after=after, heat_kj=heat, evaporated_water=amount)


def harvest(ctx, tank, product, dry_crystal, entrained_water):
    cell = ctx.get(tank, 'crystal_tank')
    before = phases(cell)
    require(0 < dry_crystal <= before['solid'], 'harvest_solid_amount')
    require(0 <= entrained_water <= before['water'], 'harvest_water_amount')
    salt = (entrained_water * before['dissolved']/before['water']
            if before['water'] else Fraction(0))
    after = balance(before['water']-entrained_water,
                    before['dissolved']+before['solid']-dry_crystal-salt)
    ctx.update(cell, **after)
    wet = dict(dry_crystal=dry_crystal, entrained_water=entrained_water, entrained_salt=salt,
               total_mass=dry_crystal+entrained_water+salt)
    ctx.create(product, 'wet_salt', tank=tank, **wet)
    return dict(tank=tank, product=product, before=before, after=after, wet=wet)
