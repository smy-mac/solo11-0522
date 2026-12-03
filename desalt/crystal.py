import json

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


def _order_for(ctx, tank):
    for entry in ctx.list('shipping_order'):
        if entry['tank'] == tank:
            return entry
    return None


def admit(ctx, tank, source, pure=False):
    cell = ctx.get(tank, 'crystal_tank')
    feed = lot.usable(ctx, source)
    water, salt, pressure = lot.composition(feed).values()
    require(pressure == 0, 'pressurized_feed')
    require(not pure or salt == 0, 'pure_water_required')
    order = _order_for(ctx, tank)
    marked = salt if order is not None and source in order['sources'] else Fraction(0)
    before = phases(cell)
    after = balance(before['water']+water, before['dissolved']+before['solid']+salt)
    lot.consume(ctx, feed, tank)
    ctx.update(cell, **after)
    return dict(tank=tank, source=source, before=before, after=after, marked_salt=marked)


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
    order = _order_for(ctx, tank)
    position = 1 + sum(1 for item in ctx.list('wet_salt') if item['tank'] == tank)
    wet = dict(dry_crystal=dry_crystal, entrained_water=entrained_water, entrained_salt=salt,
               total_mass=dry_crystal+entrained_water+salt)
    ctx.update(cell, **after)
    ctx.create(product, 'wet_salt', tank=tank, position=position,
               order=order['id'] if order else None, shipping_state='available', **wet)
    return dict(tank=tank, product=product, before=before, after=after, wet=wet, position=position)


# ---------------------------------------------------------------------------
# 发运核定：指定来料标记盐的联合上界
#
# 标记盐只在槽内液相/固相之间分配，受各步实际相量约束。收一包湿盐时：
#   夹液标记盐 = (y/W) * mL  （收取前液相标记量 mL 的固定比例，alpha = y/W）
#   干晶标记盐 p 仅受 0 <= p <= min(x, M-mL) 约束
# 各事件之间允许一切与相量、出处和守恒相容的分配。整段历史因此是一个线性
# 规划：求已发包与拟发包在同一套可行分配下合计可带走的最大标记盐。
# 单纯逐包上界相加会违反守恒（两包各能带 2 kg 不代表合计 4 kg）。
# ---------------------------------------------------------------------------


class _BigM:
    """符号 Big-M 数：a + b·M，比较先按 M 系数再按常数项，全程精确分数。

    人工变量在目标中带 -M，单纯形据此自动把人工变量驱出基；
    最优解若仍有人工变量取正值即不可行。符号化避免了为 M 选取有限大常数。
    """

    __slots__ = ('a', 'b')

    def __init__(self, constant=0, big=0):
        self.a = constant if isinstance(constant, Fraction) else Fraction(constant)
        self.b = big if isinstance(big, Fraction) else Fraction(big)

    def __add__(self, other):
        other = other if isinstance(other, _BigM) else _BigM(other)
        return _BigM(self.a + other.a, self.b + other.b)

    def __sub__(self, other):
        other = other if isinstance(other, _BigM) else _BigM(other)
        return _BigM(self.a - other.a, self.b - other.b)

    def __mul__(self, other):
        if isinstance(other, _BigM):  # 本问题不会出现 M^2 项
            return _BigM(self.a * other.a, self.b * other.a + self.a * other.b)
        return _BigM(self.a * other, self.b * other)

    __radd__ = __add__
    __rmul__ = __mul__

    def __truediv__(self, other):
        if isinstance(other, _BigM):
            require(other.b == 0, 'shipment_account_infeasible')
            other = other.a
        return _BigM(self.a / other, self.b / other)

    def __neg__(self):
        return _BigM(-self.a, -self.b)

    def __lt__(self, other):
        other = other if isinstance(other, _BigM) else _BigM(other)
        return (self.b, self.a) < (other.b, other.a)

    def __gt__(self, other):
        other = other if isinstance(other, _BigM) else _BigM(other)
        return (self.b, self.a) > (other.b, other.a)

    def __eq__(self, other):
        other = other if isinstance(other, _BigM) else _BigM(other)
        return self.a == other.a and self.b == other.b

    def __hash__(self):
        return hash((self.a, self.b))


def _linear_program(variables, constraints, objective):
    """符号 Big-M 单纯形（Bland 规则），分数精确运算。

    最大化 objective；constraints 为 (coeff_dict, sense, rhs)。
    每个 >=/== 约束配人工变量并在目标中赋 -M，由单纯形自动驱出；
    最优时仍有人工变量为正即不可行。返回 (原始变量赋值, 最优目标值)。
    """
    columns = list(variables)
    rows, basis, artificial = [], [], []
    counters = {'s': 0, 'a': 0}

    def add_column(kind):
        name = kind + str(counters[kind])
        counters[kind] += 1
        columns.append(name)
        for row in rows:
            row.setdefault(name, _BigM(0))
        return name

    for coeff, sense, rhs in constraints:
        rhs = Fraction(rhs)
        data = {name: Fraction(value) for name, value in coeff.items()}
        if rhs < 0:  # 归一化为非负右端
            data = {name: -value for name, value in data.items()}
            rhs = -rhs
            sense = {'<=': '>=', '>=': '<=', '==': '=='}[sense]
        row = {name: _BigM(value) for name, value in data.items()}
        row['_rhs'] = _BigM(rhs)
        rows.append(row)
        if sense == '<=':
            column = add_column('s')
            row[column] = _BigM(1)
            basis.append(column)
        elif sense == '>=':
            surplus = add_column('s')
            row[surplus] = _BigM(-1)
            column = add_column('a')
            row[column] = _BigM(1)
            artificial.append(column)
            basis.append(column)
        else:
            column = add_column('a')
            row[column] = _BigM(1)
            artificial.append(column)
            basis.append(column)

    cost = {name: _BigM(value) for name, value in objective.items()}
    for column in artificial:
        cost[column] = _BigM(0, -1)  # 人工变量目标系数 -M

    reduced = {name: -cost.get(name, _BigM(0)) for name in columns}
    z_value = _BigM(0)
    for i, base in enumerate(basis):
        factor = reduced[base]
        if factor != _BigM(0):
            for name in columns:
                reduced[name] = reduced[name] - factor * rows[i].get(name, _BigM(0))
            z_value = z_value - factor * rows[i]['_rhs']

    while True:
        # Bland：固定列序中第一个检验数为负的变量进入
        entering = next((name for name in columns if reduced[name] < _BigM(0)), None)
        if entering is None:
            break
        ratios = []
        for i, row in enumerate(rows):
            coefficient = row.get(entering, _BigM(0))
            if coefficient > _BigM(0):
                ratios.append((row['_rhs'] / coefficient, basis[i], i))
        require(ratios, 'shipment_account_infeasible')
        _, _, leave = min(ratios, key=lambda item:
                          ((item[0].b, item[0].a), columns.index(item[1])))
        pivot_row = rows[leave]
        divisor = pivot_row[entering]
        normalized = {name: pivot_row.get(name, _BigM(0)) / divisor for name in columns}
        normalized['_rhs'] = pivot_row['_rhs'] / divisor
        for i, row in enumerate(rows):
            if i == leave:
                continue
            factor = row.get(entering, _BigM(0))
            if factor != _BigM(0):
                for name in columns:
                    row[name] = row.get(name, _BigM(0)) - factor * normalized.get(name, _BigM(0))
                row['_rhs'] = row['_rhs'] - factor * normalized['_rhs']
        rows[leave] = normalized
        basis[leave] = entering
        factor = reduced[entering]
        for name in columns:
            reduced[name] = reduced[name] - factor * normalized.get(name, _BigM(0))
        z_value = z_value - factor * normalized['_rhs']

    for i, base in enumerate(basis):
        if base in artificial and rows[i]['_rhs'] > _BigM(0):
            require(False, 'shipment_account_infeasible')
    require(z_value.b == 0, 'shipment_account_infeasible')
    assignment = {name: Fraction(0) for name in variables}
    for i, base in enumerate(basis):
        if base in assignment:
            require(rows[i]['_rhs'].b == 0, 'shipment_account_infeasible')
            assignment[base] = rows[i]['_rhs'].a
    return assignment, z_value.a

def _load(body):
    return json.loads(body)


def _tank_history(ctx, order_entity):
    """按提交坐标重放专用晶槽，返回相量、标记供给容量和每次收盐事件。"""
    tank = order_entity['tank']
    tracked = set(order_entity['sources'])
    rows = ctx.db.execute(
        'SELECT body FROM facts WHERE case_id=? ORDER BY rowid', (ctx.case,)).fetchall()
    state = None
    events = []
    for (body,) in rows:
        fact = _load(body)
        params = fact['params']
        if params.get('tank') != tank:
            continue
        action = fact['action']
        if action == 'crystal.open':
            state = balance(quantity(params['water']),
                            quantity(params['dissolved'])+quantity(params['solid']))
            continue
        if state is None:
            continue
        event_index = len(events)
        if action in ('crystal.admit', 'crystal.add-water'):
            feed = ctx.get(params['source'], 'lot')
            salt = quantity(feed['salt'])
            # 指定料份里的盐全部带标记：标记入量上界即该料含盐；未指定料上界为 0
            marked_cap = salt if params['source'] in tracked else Fraction(0)
            state = balance(state['water']+quantity(feed['water']),
                            state['dissolved']+state['solid']+salt)
            events.append(dict(kind='admit', event_index=event_index,
                               marked_cap=marked_cap, after=dict(state)))
        elif action == 'crystal.evaporate':
            amount = quantity(params['amount'])
            state = balance(state['water']-amount, state['dissolved']+state['solid'])
            events.append(dict(kind='evaporate', event_index=event_index, after=dict(state)))
        elif action == 'crystal.harvest':
            before = dict(state)
            x = quantity(params['dry_crystal'])
            y = quantity(params['entrained_water'])
            entrained = y * before['dissolved']/before['water'] if before['water'] else Fraction(0)
            state = balance(before['water']-y,
                            before['dissolved']+before['solid']-x-entrained)
            events.append(dict(kind='harvest', event_index=event_index,
                               product=params['product'], before=before, after=dict(state),
                               dry=x, water=y, entrained=entrained))
    require(state is not None, 'entity_missing')
    return events


def joint_bound(ctx, order_entity, selected):
    """selected: 湿盐包 id 集合（已发 ∪ 拟发）。返回 (合计上界, 每包明细)。

    每次入槽的标记盐量本身是决策变量 q：指定料 0<=q<=该料含盐，未指定料 q=0。
    收盐事件之间按实际入量建立守恒，从而允许新指定料在任意时点补入标记盐。
    """
    events = _tank_history(ctx, order_entity)
    harvests = [event for event in events if event['kind'] == 'harvest']
    selected = set(selected)
    variables, constraints, objective = [], [], {}

    # 为每次入槽建立标记入量变量，记录其在事件流中的序号
    input_vars = {}
    for index, event in enumerate(events):
        if event['kind'] != 'admit':
            continue
        q_name = 'q%d' % index
        variables.append(q_name)
        cap = event['marked_cap']
        input_vars[index] = (q_name, cap)
        constraints.append(({q_name: 1}, '>=', 0))
        constraints.append(({q_name: 1}, '<=', cap))

    details = {}
    for k, event in enumerate(harvests):
        ml_name, p_name, m_name = 'mL%d' % k, 'p%d' % k, 'M%d' % k
        variables += [ml_name, p_name, m_name]
        before, after = event['before'], event['after']
        w, d, s = before['water'], before['dissolved'], before['solid']
        alpha = event['water']/w if w else Fraction(0)
        event['alpha'] = alpha
        # 守恒：收取前总标记 = 上次收取后留存 + 本段各次入槽标记量
        flow = {}
        # 本段入料事件位于上一次收盐（不含）到本次收盐（不含）之间
        start = 0 if k == 0 else harvests[k-1]['event_index'] + 1
        for index in range(start, event['event_index']):
            if index in input_vars:
                flow[input_vars[index][0]] = -1
        if k == 0:
            # 首次收盐前：M_0 = Σq（期初盐不带标记）
            flow[m_name] = 1
            constraints.append((flow, '==', 0))
        else:
            # M_k = M_{k-1} - p_{k-1} - α_{k-1}mL_{k-1} + Σq
            prev_ml, prev_p = 'mL%d' % (k-1), 'p%d' % (k-1)
            prev_alpha = harvests[k-1]['alpha']
            flow['M%d' % (k-1)] = -1
            flow[prev_p] = 1
            flow[prev_ml] = prev_alpha
            flow[m_name] = 1
            constraints.append((flow, '==', 0))
        # 收取前液相标记量的可行区间与干晶转移上限
        constraints.append(({ml_name: 1}, '>=', 0))
        constraints.append(({ml_name: 1}, '<=', d))
        constraints.append(({m_name: 1, ml_name: -1}, '>=', 0))
        constraints.append(({m_name: 1, ml_name: -1}, '<=', s))
        constraints.append(({p_name: 1}, '>=', 0))
        constraints.append(({p_name: 1}, '<=', event['dry']))
        constraints.append(({m_name: 1, ml_name: -1, p_name: -1}, '>=', 0))
        # 收取后留在槽内的标记盐不能超过槽内总盐
        remaining = after['dissolved']+after['solid']
        constraints.append(({m_name: 1, p_name: -1, ml_name: -alpha}, '<=', remaining))
        if event['product'] in selected:
            objective[p_name] = 1
            objective[ml_name] = alpha
        details[event['product']] = (ml_name, p_name, alpha, event)
    if not harvests:
        return Fraction(0), {}
    assignment, optimum = _linear_program(variables, constraints, objective)
    breakdown = {}
    for product, (ml_name, p_name, alpha, event) in details.items():
        dry = assignment[p_name]
        carried = assignment[ml_name]*alpha
        breakdown[product] = dict(marked_salt=dry+carried, dry_marked=dry,
                                  entrained_marked=carried,
                                  entrained_salt=event['entrained'],
                                  position=ctx.get(product, 'wet_salt')['position'])
    return optimum, breakdown


def _packages(ctx, order_entity, packages):
    require(packages and isinstance(packages, list) and len(set(packages)) == len(packages),
            'shipment_empty')
    items = []
    for product in packages:
        item = ctx.get(product, 'wet_salt')
        require(item['tank'] == order_entity['tank'], 'tank_mismatch')
        items.append(item)
    return items


def open_order(ctx, order, tank, sources, limit):
    cell = ctx.get(tank, 'crystal_tank')
    require(_order_for(ctx, tank) is None, 'duplicate_order')
    require(quantity(limit) >= 0, 'invalid_order_limit')
    require(isinstance(sources, list) and sources and len(set(sources)) == len(sources),
            'invalid_parameters')
    for source in sources:
        feed = ctx.get(source, 'lot')
        origin = ctx.db.execute(
            "SELECT body FROM facts WHERE case_id=? AND actual=?",
            (ctx.case, feed['origin'])).fetchone()
        require(origin is not None and _load(origin[0])['action'] == 'membrane.run',
                'invalid_order_source')
        fact = _load(origin[0])
        require(fact['params']['brine'] == source
                and quantity(feed['pressure']) == 0, 'invalid_order_source')
    admitted = ctx.db.execute(
        "SELECT count(*) FROM facts WHERE case_id=? AND json_extract(body,'$.action') "
        "IN ('crystal.admit','crystal.add-water') "
        "AND json_extract(body,'$.params.tank')=?", (ctx.case, tank)).fetchone()[0]
    require(admitted == 0, 'order_tank_busy')
    entity = ctx.create(order, 'shipping_order', tank=tank, sources=list(sources),
                        limit=quantity(limit))
    ctx.update(cell, order=order)
    return dict(order=order, tank=tank, sources=list(sources), limit=quantity(limit))


def _proposal(ctx, order_entity, packages, capacity):
    items = _packages(ctx, order_entity, packages)
    for item in items:
        require(item['shipping_state'] == 'available', 'package_not_available')
    mass = sum((quantity(item['total_mass']) for item in items), Fraction(0))
    if capacity is not None:
        require(mass <= quantity(capacity), 'capacity_exceeded')
    delivered = [item['id'] for item in ctx.list('wet_salt')
                 if item['tank'] == order_entity['tank'] and item['shipping_state'] == 'delivered']
    bound, breakdown = joint_bound(ctx, order_entity, set(delivered) | set(packages))
    return items, mass, bound, breakdown, delivered


def check(ctx, order, packages, capacity=None):
    order_entity = ctx.get(order, 'shipping_order')
    items, mass, bound, breakdown, delivered = _proposal(ctx, order_entity, packages, capacity)
    limit = quantity(order_entity['limit'])
    return dict(order=order, packages=list(packages), vehicle_mass=mass,
                cumulative_bound=bound, limit=limit, headroom=limit-bound,
                delivered=delivered, packages_detail=[breakdown[p] for p in packages],
                acceptable=bound <= limit)


def ship(ctx, order, packages, capacity=None):
    order_entity = ctx.get(order, 'shipping_order')
    items, mass, bound, breakdown, delivered = _proposal(ctx, order_entity, packages, capacity)
    limit = quantity(order_entity['limit'])
    require(bound <= limit, 'shipment_limit_exceeded')
    positions = [item['position'] for item in items]
    for item in items:
        ctx.update(item, shipping_state='delivered', delivered_at=ctx.coordinate,
                   shipment=ctx.actual)
    record = ctx.create_record('shipment', 'shipment', order=order, packages=list(packages),
                               vehicle_mass=mass, cumulative_bound=bound,
                               freed_positions=positions)
    return dict(order=order, shipment=record['id'], packages=list(packages),
                positions=positions, vehicle_mass=mass, cumulative_bound=bound,
                limit=limit, headroom=limit-bound,
                packages_detail=[breakdown[p] for p in packages])


def suggest(ctx, order, capacity):
    """无指定清单时的默认建议单（确定性，重查稳定）。

    选定规则（依次比较）：
      1. 只考虑整车联合上界不超过累计限额的组合；
      2. 装车总质量最大（尽量装满 4 kg 车载上限）；
      3. 同质量下累计上界最小（给后车保留最大最坏额度余量）；
      4. 再相同则包名元组字典序最小（稳定的默认交车办法）。
    """
    order_entity = ctx.get(order, 'shipping_order')
    limit = quantity(order_entity['limit'])
    capacity = quantity(capacity)
    available = sorted((item for item in ctx.list('wet_salt')
                        if item['tank'] == order_entity['tank']
                        and item['shipping_state'] == 'available'),
                       key=lambda item: item['id'])
    delivered = [item['id'] for item in ctx.list('wet_salt')
                 if item['tank'] == order_entity['tank'] and item['shipping_state'] == 'delivered']
    choices = [[]]
    for item in available:
        choices += [choice + [item['id']] for choice in choices]
    best = None
    for choice in choices:
        mass = sum((quantity(ctx.get(p, 'wet_salt')['total_mass']) for p in choice), Fraction(0))
        if mass == 0 or mass > capacity:
            continue
        bound, _ = joint_bound(ctx, order_entity, set(delivered) | set(choice))
        if bound > limit:
            continue
        # 同质量、同上界下偏好包数更少、包名字典序更小的组合，保证默认办法确定
        key = (mass, -bound, -len(choice), tuple(choice))
        if best is None or key > best[0]:
            best = (key, choice, mass, bound)
    if best is None:
        bound, _ = joint_bound(ctx, order_entity, set(delivered))
        return dict(order=order, capacity=capacity, packages=[], positions=[],
                    vehicle_mass=Fraction(0), cumulative_bound=bound,
                    headroom=limit-bound)
    _, choice, mass, bound = best
    positions = [ctx.get(p, 'wet_salt')['position'] for p in choice]
    return dict(order=order, capacity=capacity, packages=choice, positions=positions,
                vehicle_mass=mass, cumulative_bound=bound, headroom=limit-bound)
