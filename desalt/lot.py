from .model import quantity, require


def liquid(water, salt, pressure):
    return dict(water=quantity(water), salt=quantity(salt), pressure=quantity(pressure))


def mass(liq):
    return quantity(liq['water']) + quantity(liq['salt'])


def energy(liq):
    return 100 * mass(liq) * quantity(liq['pressure'])


def composition(data):
    return liquid(data['water'], data['salt'], data['pressure'])


def usable(ctx, source):
    item = ctx.get(source, 'lot')
    require(item['state'] == 'available', 'lot_unavailable')
    return item


def create(ctx, target, liq, parents=(), state='available', destination=None):
    return ctx.create(target, 'lot', **liq, parents=list(parents), state=state, destination=destination)


def consume(ctx, item, destination, state='consumed', **extra):
    return ctx.update(item, destination=destination, state=state, **extra)


def opening(ctx, target, water, salt, pressure):
    require(ctx.coordinate[0] == 0, 'opening_time')
    liq = liquid(water, salt, pressure)
    require(all(v >= 0 for v in liq.values()) and mass(liq) > 0, 'invalid_opening_lot')
    create(ctx, target, liq)
    return dict(external_water=water, external_salt=salt, external_pressure=energy(liq))


def split(ctx, source, taken, remainder, amount):
    item = usable(ctx, source)
    liq = composition(item)
    require(0 < amount < mass(liq), 'invalid_split_amount')
    ratio = amount / mass(liq)
    consume(ctx, item, ctx.actual)
    for target, fraction in ((taken, ratio), (remainder, 1 - ratio)):
        create(ctx, target, liquid(liq['water'] * fraction, liq['salt'] * fraction,
                                   liq['pressure']), [source])
    return dict(source=source, taken=taken, remainder=remainder, amount=amount)
