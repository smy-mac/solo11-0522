"""检修试车验收：证据链、未知比例区间推理与开机工况许可。

本域不扣液、不记产水，只在既有实作事实之上建立只读解释：

- 每个试车档案绑定一台双腔交换器、一列膜和一段检修后状态，登记未知盐串入
  比例 c 与传压比例 e 的初始闭区间；同一档案的全部测量共用同一对未知值。
- 每张测量单引用一次成功的双腔置换，以及随后直接使用该轮低侧排液的膜实作。
  另一轮的排液、尚未排出的料或中间又增压的料不能替代这股直供进料。
- 透水量、低侧出口表压、盐质量是另抄的观测，可报精确值或闭区间；实绩簿按
  标称系数（99/1% 混合、4/5 传压）生成的数值只用于还原试车经过，不作证据。
- 物理口径：低侧出料按自己的 (1-c) 与高侧的 c 混合，表压为高侧进料表压乘 e；
  出料的水盐比和表压一起送入膜算式，保留零流、进料水量上限和请求量截顶。

全部判定使用 Fraction 精确算术。区间端点取等号有效；无解与全域成立一律由
精确的分式线性定号和区间分治给出，禁止用定步长抽样断定安全或无解。
"""
from fractions import Fraction

from .model import quantity, require

# 分治深度上限：只用于防御异常深的无理交叉，正常案卷在浅层即由包围盒定案。
MAX_DEPTH = 256


# ---------------------------------------------------------------- 观察值

def parse_observation(value):
    """手抄观察：精确量（int/十进制/分数字符串）或 [下界, 上界] 闭区间。"""
    if isinstance(value, list):
        require(len(value) == 2, 'invalid_observation')
        low, high = quantity(value[0]), quantity(value[1])
        require(low <= high and low >= 0, 'invalid_observation')
        return low, high
    point = quantity(value)
    require(point >= 0, 'invalid_observation')
    return point, point


def parse_interval(low, high, *, non_negative=True):
    lo, hi = quantity(low), quantity(high)
    require(lo <= hi, 'invalid_parameters')
    if non_negative:
        require(lo >= 0, 'invalid_parameters')
    return lo, hi


# ---------------------------------------------------------------- 分式线性

class Mobius:
    """m(c) = (a*c + b) / (d*c + f)。"""

    __slots__ = ('a', 'b', 'd', 'f')

    def __init__(self, a, b, d, f):
        self.a, self.b, self.d, self.f = (Fraction(v) for v in (a, b, d, f))

    def __call__(self, c):
        return (self.a * c + self.b) / (self.d * c + self.f)

    def image(self, clo, chi):
        values = (self(clo), self(chi))
        return min(values), max(values)


def _quadratic_nonnegative(alpha, beta, gamma, clo, chi):
    """q(x)=alpha x^2+beta x+gamma >= 0 在闭区间 [clo,chi] 上处处成立（精确）。"""
    alpha, beta, gamma = (Fraction(v) for v in (alpha, beta, gamma))
    if alpha * clo * clo + beta * clo + gamma < 0:
        return False
    if alpha * chi * chi + beta * chi + gamma < 0:
        return False
    if alpha < 0:  # 凹函数的最小值可能在区间内部顶点
        vertex = -beta / (2 * alpha)
        if clo < vertex < chi and 4 * alpha * gamma - beta * beta > 0:
            return False
    return True


def _quadratic_nonpositive(alpha, beta, gamma, clo, chi):
    return _quadratic_nonnegative(-alpha, -beta, -gamma, clo, chi)


def _quadratic_positive(alpha, beta, gamma, clo, chi):
    """q(x) > 0 在闭区间 [clo,chi] 上处处成立（精确，含端点严格）。"""
    alpha, beta, gamma = (Fraction(v) for v in (alpha, beta, gamma))
    if alpha * clo * clo + beta * clo + gamma <= 0:
        return False
    if alpha * chi * chi + beta * chi + gamma <= 0:
        return False
    if alpha < 0:  # 凹函数最小值可能在内部顶点
        vertex = -beta / (2 * alpha)
        if clo < vertex < chi and 4 * alpha * gamma - beta * beta >= 0:
            return False
    return True


def _difference_polynomial(left, right):
    """right-left 通分后的分子二次式系数（公分母为正，符号与 right-left 相同）。"""
    nr_dl = right.a * left.d
    nr_fl_br_dl = right.a * left.f + right.b * left.d
    br_fl = right.b * left.f
    nl_dr = left.a * right.d
    nl_fr_bl_dr = left.a * right.f + left.b * right.d
    bl_fr = left.b * right.f
    return (nr_dl - nl_dr, nr_fl_br_dl - nl_fr_bl_dr, br_fl - bl_fr)


def _mobius_le(left, right, clo, chi):
    """left(c) <= right(c) 在闭区间上处处成立；两式分母在区间内均为正。"""
    alpha, beta, gamma = _difference_polynomial(left, right)
    return _quadratic_nonnegative(alpha, beta, gamma, clo, chi)


def _mobius_lt(left, right, clo, chi):
    """left(c) < right(c) 在闭区间上处处严格成立（含端点）。"""
    alpha, beta, gamma = _difference_polynomial(left, right)
    return _quadratic_positive(alpha, beta, gamma, clo, chi)


# ---------------------------------------------------------------- 证据区域

class Region:
    """(c,e) 平面候选区域：e 的分式线性上下界 + 收紧后的 c/e 闭盒。"""

    def __init__(self, c_box, e_box):
        self.clo, self.chi = (Fraction(v) for v in c_box)
        self.elo, self.ehi = (Fraction(v) for v in e_box)
        self.lower = []          # e >= m(c)
        self.upper = []          # e <= m(c)
        self.denominators = []   # m(c) 的分母必须为正

    def clone(self):
        other = Region((self.clo, self.chi), (self.elo, self.ehi))
        other.lower = list(self.lower)
        other.upper = list(self.upper)
        other.denominators = list(self.denominators)
        return other

    def low_envelope(self, c):
        return max([self.elo] + [m(c) for m in self.lower])

    def high_envelope(self, c):
        return min([self.ehi] + [m(c) for m in self.upper])

    def denominators_positive(self, c):
        return all(m(c) > 0 for m in self.denominators)

    def contains(self, c, e):
        if not (self.clo <= c <= self.chi and self.elo <= e <= self.ehi):
            return False
        if not self.denominators_positive(c):
            return False
        return self.low_envelope(c) <= e <= self.high_envelope(c)

    def pin(self):
        """只做两类精确收窄，到不动点为止。

        - 分母分式在 c 盒上的最小像非正 => 区域为空（乘分母定号的前提失效）。
        - 当 e 盒被常数观察（如出口表压）压成一个点 K 时，把 K 与每条上下界
          曲线联立：``m(c) <= K`` / ``m(c) >= K`` 在正分母下是一次不等式，据此
          精确收窄 c 盒，可把“等式曲线 + 常数 e”联立成孤立 c 点（如 c=0）。

        不用曲线在 c 盒上的极值去收紧 e 盒：随 c 变化的不等式边界取全局像会
        把可行区域误压空（零流支即如此）。一般可行性由见证分治按点与包围盒
        判定，全域成立由 always_e_ge 的逐对二次定号给出，均无定步长抽样。
        """
        for _ in range(MAX_DEPTH):
            before = (self.clo, self.chi, self.elo, self.ehi)
            for m in self.denominators:
                low, _ = m.image(self.clo, self.chi)
                if low <= 0:
                    self._mark_empty()
                    return self
            if self.elo == self.ehi:
                point_e = self.elo
                for m in self.lower:      # e >= m(c) 且 e=K：m(c) <= K
                    self._restrict_c_by(m, point_e, ge=True)
                for m in self.upper:      # e <= m(c) 且 e=K：m(c) >= K
                    self._restrict_c_by(m, point_e, ge=False)
            if self.clo > self.chi:
                self._mark_empty()
                return self
            if (self.clo, self.chi, self.elo, self.ehi) == before:
                return self
        return self

    def _restrict_c_by(self, m, bound_e, ge):
        """在正分母上把 e>=m(c)（ge）或 e<=m(c) 反解为 c 盒的线性收窄。

        e>=m(c) 且 e 取下界常数 K：m(c) <= K；e<=m(c) 且 e 取上界常数 K：
        m(c) >= K。乘正分母后均为一次式，按斜率方向精确更新端点，端点取等号。
        """
        if ge:  # m(c) <= bound_e
            slope = m.a - bound_e * m.d
            intercept = m.b - bound_e * m.f
        else:   # m(c) >= bound_e
            slope = bound_e * m.d - m.a
            intercept = bound_e * m.f - m.b
        # slope*c + intercept <= 0
        if slope == 0:
            if intercept > 0:
                self._mark_empty()
            return
        boundary = -intercept / slope
        if slope > 0:
            self.chi = min(self.chi, boundary)
        else:
            self.clo = max(self.clo, boundary)

    def _mark_empty(self):
        self.clo, self.chi = Fraction(1), Fraction(0)
        self.elo, self.ehi = Fraction(1), Fraction(0)

    def feasible_box(self, c0, c1):
        """闭盒 [c0,c1]×[elo,ehi] 是否整体落在区域内（纯包围，无抽样）。"""
        for m in self.denominators:
            low, _ = m.image(c0, c1)
            if low <= 0:
                return False
        for m in self.lower:
            _, high = m.image(c0, c1)
            if high > self.ehi:
                return False
        for m in self.upper:
            low, _ = m.image(c0, c1)
            if low < self.elo:
                return False
        return (self.low_envelope(c0) <= self.high_envelope(c0)
                and self.low_envelope(c1) <= self.high_envelope(c1))

    def provably_empty(self):
        """精确判定区域确定无解（无抽样）。

        只要存在一对“下界来源”与“上界来源”，使得前者在整个 c 区间严格大于
        后者，则没有任何 e 能同时满足，区域必空。下界来源是各 lower 曲线与
        常数盒底 elo；上界来源是各 upper 曲线与常数盒顶 ehi。
        """
        if self.clo > self.chi or self.elo > self.ehi:
            return True
        for m in self.denominators:
            low, _ = m.image(self.clo, self.chi)
            if low <= 0:
                return True
        low_sources = self.lower + [Mobius(0, self.elo, 0, 1)]
        high_sources = self.upper + [Mobius(0, self.ehi, 0, 1)]
        for low_m in low_sources:
            for high_m in high_sources:
                if _mobius_lt(high_m, low_m, self.clo, self.chi):
                    return True
        return False

    def witness(self):
        """返回区域内一个精确有理见证 (c,e)；区域空则 None。"""
        region = self.clone().pin()
        if region.provably_empty():
            return None
        return region._witness(MAX_DEPTH)

    def _witness(self, depth):
        if self.clo > self.chi or self.elo > self.ehi:
            return None
        if self.provably_empty():
            return None
        if self.feasible_box(self.clo, self.chi):
            c = self.clo
            return c, min(self.ehi, self.high_envelope(c))
        for c in (self.clo, self.chi, (self.clo + self.chi) / 2):
            if self.clo <= c <= self.chi and self.denominators_positive(c):
                low = max(self.elo, self.low_envelope(c))
                high = min(self.ehi, self.high_envelope(c))
                if low <= high:  # 在上下包络交集中任取一点
                    return c, low
        if depth == 0:
            raise RuntimeError('acceptance_reasoning_limit')
        mid = (self.clo + self.chi) / 2
        if mid == self.clo:
            return None
        for c0, c1 in ((self.clo, mid), (mid, self.chi)):
            child = self.clone()
            child.clo, child.chi = c0, c1
            found = child._witness(depth - 1)
            if found is not None:
                return found
        return None

    def always_e_ge(self, m):
        """区域内处处 e >= m(c) 的精确定号。

        区域内 e 的最小值是下包络 ``max(elo, 各 lower 曲线)``。只要存在 lower
        曲线，包络由这些曲线主导（常数盒底 elo 仅在无曲线时单独决定最小值）。
        故当且仅当 m(c) 处处不超过每条 lower 曲线；没有 lower 曲线时退化为
        ``m <= elo``。另需 m 的分母在全域为正。上包络与“最小值是否达标”无关。
        """
        bounds = self.lower or [Mobius(0, self.elo, 0, 1)]
        for lower in bounds:
            if not _mobius_le(m, lower, self.clo, self.chi):
                return False
        low, _ = Mobius(m.d, m.f, 0, 1).image(self.clo, self.chi)
        return low > 0


def union_witness(regions):
    for region in regions:
        found = region.witness()
        if found is not None:
            return found
    return None


# ---------------------------------------------------------------- 试车物理

def osmotic(so, wo):
    """膜算式的渗透压项 40·盐/水，与 membrane.run 同口径。"""
    return 40 * so / wo


def effective_pressure(so, wo, po, back):
    """有效驱动压力 = 出口表压 − 背压 − 渗透压。"""
    return po - back - osmotic(so, wo)


# ---------------------------------------------------------------- 观察翻译

def _add_pressure(region, p_hi, interval):
    lo, hi = interval
    region.elo = max(region.elo, lo / p_hi)
    region.ehi = min(region.ehi, hi / p_hi)


def _add_salt(region, so_a, so_b, interval):
    """盐量观察 so_a c + so_b in [lo,hi] 直接线性收窄 c 盒（约束的是 c 而非 e）。"""
    lo, hi = interval
    if so_a == 0:
        require(lo <= so_b <= hi, 'observation_conflict')
        return
    region.clo = max(region.clo, (lo - so_b) / so_a)
    region.chi = min(region.chi, (hi - so_b) / so_a)


def _permeate_regions(base, coeff, interval, back, area, duration, request):
    """透水观察翻译成候选区域（未截顶支 / 请求截顶支）。"""
    wa, wb, sa, sb, p_hi = coeff
    k = Fraction(1, 5) * area * duration
    qlo, qhi = interval
    regions = []

    def eff_bound(q):
        # e >= [40(sa c+sb) + (back+q/k)(wa c+wb)] / [p_hi(wa c+wb)]
        return Mobius(40 * sa + (back + q / k) * wa,
                      40 * sb + (back + q / k) * wb,
                      p_hi * wa, p_hi * wb)

    # 支 A：未截顶膜通量。零流单独成支。
    a = base.clone()
    a.denominators.append(Mobius(wa, wb, 0, 1))
    if qhi == 0:
        # eff <= 0：e <= 40(so)/[p_hi wo]
        a.upper.append(Mobius(40 * sa, 40 * sb, p_hi * wa, p_hi * wb))
        regions.append(a)
        return regions
    if qlo < request:
        a.lower.append(eff_bound(qlo))
        if qhi < request:
            a.upper.append(eff_bound(qhi))
        regions.append(a)

    # 支 B：请求量截顶。读到 request 只证明能力至少达到 request。
    if qlo <= request <= qhi:
        b = base.clone()
        b.denominators.append(Mobius(wa, wb, 0, 1))
        b.lower.append(eff_bound(request))
        regions.append(b)
    return regions


def _num(value):
    """实体经 SQLite 文本存储后，Fraction 会变分数字符串；入口统一转回。"""
    return value if isinstance(value, Fraction) else quantity(value)


def build_regions(dossier, measurements):
    """由初始盒与全部已采信观察重建 (c,e) 候选区域（观察间为合取）。"""
    dossier = dict(dossier)
    for key in ('high_water', 'high_salt', 'high_pressure', 'low_water', 'low_salt',
                'back_pressure', 'area', 'duration', 'request_water'):
        dossier[key] = _num(dossier[key])
    c_range = tuple(_num(v) for v in dossier['c_range'])
    e_range = tuple(_num(v) for v in dossier['e_range'])
    high = dict(water=dossier['high_water'], salt=dossier['high_salt'],
                pressure=dossier['high_pressure'])
    low = dict(water=dossier['low_water'], salt=dossier['low_salt'])
    wa = high['water'] - low['water']
    wb = low['water']
    sa = high['salt'] - low['salt']
    sb = low['salt']
    regions = [Region(c_range, e_range)]
    for measurement in measurements:
        obs = measurement['observations']
        obs = {key: tuple(_num(v) for v in interval) for key, interval in obs.items()}
        next_regions = []
        for region in regions:
            if 'outlet_pressure' in obs:
                _add_pressure(region, high['pressure'], obs['outlet_pressure'])
            if 'outlet_salt' in obs:
                _add_salt(region, sa, sb, obs['outlet_salt'])
            if 'permeate' in obs:
                next_regions.extend(_permeate_regions(
                    region, (wa, wb, sa, sb, high['pressure']), obs['permeate'],
                    dossier['back_pressure'], dossier['area'], dossier['duration'],
                    dossier['request_water']))
            else:
                next_regions.append(region)
        regions = next_regions
    return [r.pin() for r in regions]


# ---------------------------------------------------------------- 草案核定

def evaluate_draft(regions, dossier, draft):
    """核定草案整个闭盒范围 × 每一对仍可解释试车的 (c,e)。"""
    draft = {key: (_num(value) if not key.endswith('_id') else value)
             for key, value in draft.items()}
    salt_lo, salt_hi = draft['salt_low'], draft['salt_high']
    back_lo, back_hi = draft['back_low'], draft['back_high']
    p_hi = draft['high_pressure']
    if back_hi > p_hi or draft['drop'] > p_hi:
        return dict(ok=False, reason='draft_not_runnable')
    if draft['minimum_permeate'] > draft['request_water']:
        return dict(ok=False, reason='permeate_below_minimum')
    # 水量按总质量扣盐；盐越多高侧水越少，wo 在盐上界最紧。
    hi_w_at_hi_salt = draft['high_mass_total'] - salt_hi
    lo_w = draft['low_water']
    lo_s = draft['low_salt']
    k = Fraction(1, 5) * draft['area'] * draft['duration']
    # eff = po - b - 40 so/wo >= target，阈值含最紧背压 back_hi。
    threshold = back_hi + draft['minimum_permeate'] / k

    active = [r for r in (r.clone().pin() for r in regions) if r.witness() is not None]
    if not active:
        return dict(ok=False, reason='no_explaining_evidence')
    for region in active:
        wa = hi_w_at_hi_salt - lo_w
        wb = lo_w
        # 进料水量下限：wo 是 c 的线性式，最小值在 c 盒端点取得。
        for c in (region.clo, region.chi):
            if wa * c + wb < draft['minimum_permeate']:
                return dict(ok=False, reason='permeate_below_minimum')
        # 透水下限：最紧角 s=salt_hi、b=back_hi，要求全域 e >= m(c)。
        # po=p_hi e >= (b+target) + 40(sa c+sb)/(wa c+wb)
        sa = salt_hi - lo_s
        sb = lo_s
        m = Mobius(40 * sa + threshold * wa, 40 * sb + threshold * wb,
                   p_hi * wa, p_hi * wb)
        if not region.always_e_ge(m):
            return dict(ok=False, reason='permeate_below_minimum')
    witness = union_witness(active)
    worst = _flux_at(active, salt_hi, back_hi, hi_w_at_hi_salt, lo_w, lo_s,
                     p_hi, draft['area'], draft['duration'], draft['request_water'])
    return dict(ok=True, reason='ok', witness=witness, worst_case=worst)


def _flux_at(regions, salt, back, hi_w, lo_w, lo_s, p_hi, area, duration, request):
    """在区域下包络角点/见证处复核最紧通量（精确值，供回执与许可留痕）。"""
    wa, wb = hi_w - lo_w, lo_w
    sa, sb = salt - lo_s, lo_s
    k = Fraction(1, 5) * area * duration
    points = []
    for region in regions:
        for c in (region.clo, region.chi):
            e = region.low_envelope(c)
            if region.contains(c, e):
                points.append((region, c, e))
        found = region.witness()
        if found is not None:
            points.append((region, *found))

    def flux(point):
        _, c, e = point
        wo, so, po = wa * c + wb, sa * c + sb, p_hi * e
        eff = po - back - 40 * so / wo
        return min(wo, k * max(Fraction(0), eff), request)

    region, c, e = min(points, key=flux)
    return dict(c=c, e=e, salt=salt, back=back, flux=flux((region, c, e)))


def covers(outer, inner):
    """outer 的适用闭盒是否完全覆盖 inner（端点取等号有效）。"""
    return (outer['salt_low'] <= inner['salt_low']
            and inner['salt_high'] <= outer['salt_high']
            and outer['back_low'] <= inner['back_low']
            and inner['back_high'] <= outer['back_high'])


def select_permit(qualified, preference):
    """去掉被其他合格范围完全覆盖的草案，再按取舍偏好选一张交班。"""
    keep = [v for v in qualified
            if not any(v is not other and covers(other['draft'], v['draft'])
                       for other in qualified)]
    if preference == 'salt':
        keep.sort(key=lambda v: (-(v['draft']['salt_high'] - v['draft']['salt_low']),
                                 -(v['draft']['back_high'] - v['draft']['back_low']),
                                 v['draft_id']))
    else:  # 默认 backpressure：优先给膜背压留余地
        keep.sort(key=lambda v: (-(v['draft']['back_high'] - v['draft']['back_low']),
                                 -(v['draft']['salt_high'] - v['draft']['salt_low']),
                                 v['draft_id']))
    return keep
