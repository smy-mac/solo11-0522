"""验收域的证据链核验与报送处理器。

处理器沿用 ledger.Context 的实体版本机制，但不扣液、不记产水，只创建
`acceptance_*` 实体。全部验收动作都是非物理动作，不推进坐标水位，旧账的
膜实作与审计入口保持原样可用。
"""
import json

from . import acceptance as acc
from .model import identity, quantity, require

OBSERVATION_FIELDS = ('permeate', 'outlet_pressure', 'outlet_salt')
PREFERENCES = ('backpressure', 'salt')
BROKEN = 'acceptance_chain_broken'


def _fact(ctx, actual):
    row = ctx.db.execute(
        'SELECT body, receipt FROM facts WHERE case_id=? AND actual=?',
        (ctx.case, actual)).fetchone()
    require(row is not None, BROKEN)
    return dict(json=json.loads(row[0]), receipt=json.loads(row[1]))


# ---------------------------------------------------------------- 试车链

def _round_fills(ctx, pair, round_number):
    """本对在指定轮次的两笔装腔事实（按腔隔离，换向后的新装腔不混入）。"""
    rows = ctx.db.execute(
        "SELECT body FROM facts WHERE case_id=? "
        "AND json_extract(body,'$.action')='exchanger.fill'",
        (ctx.case,)).fetchall()
    fills = {}
    for (body,) in rows:
        fact = json.loads(body)
        chamber_id = fact['params'].get('chamber')
        if chamber_id not in pair['chambers']:
            continue
        chamber = ctx.get(chamber_id, 'chamber')
        if chamber.get('fill_receipt') != fact['actual'] or chamber['round'] != round_number:
            continue
        fills[fact['params']['side']] = fact
    require(set(fills) == {'high', 'low'}, BROKEN)
    return fills


def verify_chain(ctx, params):
    """沿装腔、置换、排液和膜实绩找回两股 20 kg 原料与直供低侧进料。

    只有同一轮成功置换的低侧待排料、经 drain 释放后未再加工、直接作为膜步
    进料，链条才成立。另一轮排液、未排出的料或中间又增压的料一律拒绝。
    """
    pair = ctx.get(params['pair'], 'exchanger_pair')
    ctx.get(params['train'], 'membrane_train')
    displace = _fact(ctx, params['displace_actual'])
    drain = _fact(ctx, params['drain_actual'])
    step = _fact(ctx, params['step_actual'])
    require(displace['json']['action'] == 'exchanger.displace'
            and drain['json']['action'] == 'exchanger.drain'
            and step['json']['action'] == 'membrane.run', BROKEN)

    dpar = displace['json']['params']
    require(dpar['pair'] == params['pair'], BROKEN)
    recovery = displace['receipt']['result']
    require(set(recovery['outputs']) == {'high', 'low'}, BROKEN)
    low_output = dpar['low_output']
    round_number = recovery.get('round')
    require(round_number is not None, BROKEN)

    # 装腔必须与置换同轮：找回两股各 20 kg 原料及其配方、高侧表压。
    fills = _round_fills(ctx, pair, round_number)
    high_feed = ctx.get(fills['high']['params']['source'], 'lot')
    low_feed = ctx.get(fills['low']['params']['source'], 'lot')
    for feed in (high_feed, low_feed):
        require(quantity(feed['water']) + quantity(feed['salt']) == 20, BROKEN)
    high_pressure = quantity(high_feed['pressure'])
    require(high_pressure > 0 and quantity(low_feed['pressure']) == 0, BROKEN)

    # 排的腔必须属于本对，释放的就是该轮低侧待排份。
    require(drain['json']['params']['chamber'] in pair['chambers'], BROKEN)
    require(drain['receipt']['result']['released'] == low_output, BROKEN)
    drained = ctx.get(low_output, 'lot')
    # 该料由本次排液释放，随后被膜步消耗（或仍可用）；未排液/增压料无法通过。
    require(drained.get('drained_by') == params['drain_actual']
            and drained['state'] in ('available', 'consumed'), BROKEN)

    # 膜步直接以这股排液为进料，并采用指定膜列规则窗内的规则。
    spar = step['json']['params']
    require(spar['source'] == low_output and spar['train'] == params['train'], BROKEN)
    source_lot = ctx.get(low_output, 'lot')
    # 置换产物的父母必须就是本轮两股装腔原料；增压/再加工料来源不同而无法通过。
    require(sorted(source_lot.get('parents', ()))
            == sorted(f['params']['source'] for f in fills.values()), BROKEN)
    rule_id = step['receipt']['result']['rule']
    rule_item = ctx.get(rule_id, 'membrane_rule')
    require(quantity(spar['start']) >= rule_item['start']
            and quantity(step['json']['time']) <= rule_item['end'], BROKEN)

    return dict(
        high_water=quantity(high_feed['water']), high_salt=quantity(high_feed['salt']),
        low_water=quantity(low_feed['water']), low_salt=quantity(low_feed['salt']),
        high_pressure=high_pressure,
        area=quantity(rule_item['area']), drop=quantity(rule_item['drop']),
        duration=quantity(step['json']['time']) - quantity(spar['start']),
        back_pressure=quantity(spar['permeate_pressure']),
        request_water=quantity(spar['request_water']),
        low_output=low_output, rule=rule_id,
        displace_actual=params['displace_actual'],
        drain_actual=params['drain_actual'], step_actual=params['step_actual'])


# ---------------------------------------------------------------- 参数规整

def parse_observations(raw):
    require(isinstance(raw, dict) and raw, 'invalid_observation')
    require(set(raw) <= set(OBSERVATION_FIELDS), 'invalid_observation')
    return {key: acc.parse_observation(value) for key, value in raw.items()}


def parse_draft(item):
    require(isinstance(item, dict), 'invalid_parameters')
    draft = dict(
        draft_id=identity(item['draft_id']),
        high_mass_total=quantity(item['high_mass_total']),
        low_water=quantity(item['low_water']), low_salt=quantity(item['low_salt']),
        high_pressure=quantity(item['high_pressure']), drop=quantity(item['drop']),
        area=quantity(item['area']), duration=quantity(item['duration']),
        request_water=quantity(item['request_water']),
        minimum_permeate=quantity(item['minimum_permeate']),
        salt_low=quantity(item['salt_low']), salt_high=quantity(item['salt_high']),
        back_low=quantity(item['back_low']), back_high=quantity(item['back_high']))
    require(draft['salt_low'] <= draft['salt_high']
            and draft['back_low'] <= draft['back_high']
            and draft['minimum_permeate'] >= 0, 'invalid_parameters')
    return draft


# ---------------------------------------------------------------- 动作

def open_dossier(ctx, **params):
    c_range = acc.parse_interval(params['c_low'], params['c_high'])
    e_range = acc.parse_interval(params['e_low'], params['e_high'])
    require(0 <= c_range[0] and c_range[1] <= 1
            and 0 <= e_range[0] and e_range[1] <= 1, 'invalid_parameters')
    chain = verify_chain(ctx, params)
    ctx.create(params['dossier'], 'acceptance_dossier',
               pair=params['pair'], train=params['train'],
               service_segment=identity(params['service_segment']),
               c_range=list(c_range), e_range=list(e_range),
               measurements=[], conflicts=[], **chain)
    return dict(dossier=params['dossier'], c_range=list(c_range),
                e_range=list(e_range), chain=chain)


def _accepted_measurements(ctx, dossier):
    return [ctx.get(mid, 'acceptance_measurement')
            for mid in dossier['measurements']]


def record_measurement(ctx, **params):
    dossier = ctx.get(params['dossier'], 'acceptance_dossier')
    require(ctx.find(params['measurement']) is None, 'duplicate_entity')
    observations = parse_observations(params['observations'])
    chain = verify_chain(ctx, params)
    for key in ('displace_actual', 'drain_actual', 'step_actual'):
        require(chain[key] == dossier[key], BROKEN)

    history = [{'observations': m['observations']}
               for m in _accepted_measurements(ctx, dossier)]
    combined = acc.build_regions(dossier, history + [{'observations': observations}])
    witness = acc.union_witness(combined)
    if witness is None:
        # 冲突单仍须落库留痕、档案登记冲突，但证据版本不变；不抛业务异常以免
        # 触发 savepoint 回滚。回执 code=observation_conflict，由入口映射为状态 2。
        ctx.create(params['measurement'], 'acceptance_measurement',
                   dossier=params['dossier'], state='conflict',
                   observations=observations, chain=chain)
        updated = ctx.update(dossier,
                             conflicts=[*dossier['conflicts'], params['measurement']])
        return dict(code='observation_conflict',
                    measurement=params['measurement'],
                    dossier_version=updated['version'],
                    conflict=params['measurement'])
    measurement = ctx.create(params['measurement'], 'acceptance_measurement',
                             dossier=params['dossier'], state='accepted',
                             observations=observations, chain=chain)
    updated = ctx.update(dossier,
                         measurements=[*dossier['measurements'], measurement['id']])
    return dict(measurement=params['measurement'], state='accepted',
                dossier_version=updated['version'],
                witness=dict(c=witness[0], e=witness[1]))


def propose_draft(ctx, **params):
    dossier = ctx.get(params['dossier'], 'acceptance_dossier')
    draft = parse_draft(params['draft'])
    regions = acc.build_regions(
        dossier, [{'observations': m['observations']}
                  for m in _accepted_measurements(ctx, dossier)])
    verdict = acc.evaluate_draft(regions, dossier, draft)
    return dict(draft_id=draft['draft_id'], verdict=verdict)


def issue_permit(ctx, **params):
    dossier = ctx.get(params['dossier'], 'acceptance_dossier')
    require(ctx.find(params['permit']) is None, 'duplicate_entity')
    preference = params.get('preference', 'backpressure')
    require(preference in PREFERENCES, 'invalid_parameters')
    drafts = [parse_draft(item) for item in params['drafts']]
    require(drafts and len({d['draft_id'] for d in drafts}) == len(drafts),
            'invalid_parameters')
    regions = acc.build_regions(
        dossier, [{'observations': m['observations']}
                  for m in _accepted_measurements(ctx, dossier)])
    verdicts = [dict(draft_id=d['draft_id'], draft=d,
                     verdict=acc.evaluate_draft(regions, dossier, d)) for d in drafts]
    qualified = [v for v in verdicts if v['verdict']['ok']]
    require(qualified, 'no_qualified_draft')
    chosen = acc.select_permit(qualified, preference)[0]
    ctx.create(params['permit'], 'acceptance_permit', dossier=params['dossier'],
               preference=preference, measurement_version=dossier['version'],
               measurements=list(dossier['measurements']),
               draft=chosen['draft'], verdicts=verdicts,
               worst_case=chosen['verdict']['worst_case'],
               witness=chosen['verdict']['witness'])
    return dict(permit=params['permit'], selected=chosen['draft_id'],
                qualified=[v['draft_id'] for v in qualified],
                rejected=[v['draft_id'] for v in verdicts if not v['verdict']['ok']],
                range=dict(salt=[chosen['draft']['salt_low'],
                                 chosen['draft']['salt_high']],
                           back=[chosen['draft']['back_low'],
                                 chosen['draft']['back_high']]),
                measurement_version=dossier['version'])


def check_work_order(ctx, **params):
    """拿已签出的许可核对开机单；只认许可自身留痕的范围与证据版本。"""
    permit = ctx.get(params['permit'], 'acceptance_permit')
    order = dict(salt=quantity(params['salt']),
                 back=quantity(params['back_pressure']),
                 permeate=quantity(params['permeate']))
    rng = {key: acc._num(value) for key, value in permit['draft'].items()
           if key not in ('draft_id',)}
    inside = (rng['salt_low'] <= order['salt'] <= rng['salt_high']
              and rng['back_low'] <= order['back'] <= rng['back_high'])
    if not inside:
        return dict(code='outside_permit_range', permit=params['permit'],
                    measurement_version=permit['measurement_version'], order=order)
    require(order['permeate'] >= rng['minimum_permeate'], 'permeate_below_minimum')
    return dict(code='ok', permit=params['permit'],
                measurement_version=permit['measurement_version'], order=order,
                range=dict(salt=[rng['salt_low'], rng['salt_high']],
                           back=[rng['back_low'], rng['back_high']]))


HANDLERS = {
    'acceptance.open-dossier': open_dossier,
    'acceptance.measurement': record_measurement,
    'acceptance.propose': propose_draft,
    'acceptance.issue': issue_permit,
    'acceptance.check': check_work_order,
}
