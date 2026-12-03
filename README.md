# 海水淡化膜列、双腔压力交换与浓盐析晶实绩簿

`desalt` 是一个 Python 3.11+ 离线训练账。它采用标准库、SQLite、argparse 和 unittest，物料只有纯水及一种合成盐。规则及参数均为虚构的离散账务模型，适用范围是训练，排除真实海水设计、饮用水认证、现场控制、设备或服务接入及法规合规判定。

## 运行

在仓库根目录执行。`init` 可反复执行，事务中登记模式版本。`demo` 无 `--db` 时自动清理临时库，有 `--db` 时原库重跑会返回同一组回执和审计结果。正式录入、查询及审计使用明确指定的数据库路径。

```console
python3 -B -m desalt --help
python3 -B -m desalt --db /tmp/desalt-check.sqlite init
python3 -B -m desalt demo --case all
python3 -B -m desalt demo --case carryover-to-flux --db /tmp/desalt-demo.sqlite
python3 -B -m desalt show --db /tmp/desalt-demo.sqlite --case carryover-to-flux --id boosted
python3 -B -m desalt audit --db /tmp/desalt-demo.sqlite --case carryover-to-flux
python3 -B -m unittest
```

## 录入格式

`lot`、`membrane`、`exchanger`、`crystal` 的动作以及 `plan` 从 `--input` 读取单个本地 JSON 对象。把下例存为 `/tmp/intake.json` 后可执行 `python3 -B -m desalt --db /tmp/desalt-check.sqlite lot open --input /tmp/intake.json`。

```json
{
  "case": "training",
  "request": "intake-request",
  "actual": "intake-actual",
  "action": "lot.open",
  "time": 0,
  "sequence": 1,
  "params": {"target": "feed", "water": 100, "salt": "5.0", "pressure": 12},
  "expected": {}
}
```

- `case` 是案卷，`request` 是传输请求键，`actual` 是实作身份。三者均为非空字符串。`action` 可省略，传入时须与命令一致。`work_order` 和 `rejection` 可选，后者是同案同工单的业务拒绝请求键。
- `time` 和 `sequence` 是非负 JSON 整数。膜步的 `time` 是区间结束秒，其余实作为瞬时坐标。实绩按 `(time, sequence)` 严格递增。结束秒出料可供同秒后序实作及从该秒开始的后继膜步使用。计划采用独立意向身份，可记录拟用时段、料和版本。
- `expected` 将要修改的现有实体 ID 映射到当前版本整数。可额外校验读入实体或用版本 `0` 校验实体尚不存在。创建的实体从版本 `1` 开始。回执的 `entities` 和 `seen_versions` 提供提交后状态及所见版本，亦可通过 `show` 查询。
- 质量用 kg、面积用 m²、表压用 bar、时间用 s、压力能用 J，热用 kJ。实数量接受 JSON 整数、十进制字符串及分数字符串。JSON 浮点数、布尔值和零分母是输入错误。约分后的 `分子/正分母` 字符串贯穿 SQLite 文本存储和 JSON 回执，可直接复算。

### `params` 字段

| 命令 | 字段 |
| --- | --- |
| `plan` | `plan_id`, `intended_action`, `source`, `target`, `start`, `end`, `rule` |
| `lot open` | `target`, `water`, `salt`, `pressure` |
| `lot split` | `source`, `taken`, `remainder`, `amount`（按总质量） |
| `membrane configure` | `train`, `rule`, `start`, `end`, `area`, `drop` |
| `membrane run` | `train`, `source`, `permeate`, `brine`, `start`, `permeate_pressure`, `request_water` |
| `exchanger open` | `pair`, `chamber_a`, `chamber_b`（初始分别高、低） |
| `exchanger assign` | `ticket`, `high`, `low`, `items` |
| `exchanger pump` | `source`, `target`, `boost` |
| `exchanger fill` | `chamber`, `side`（`high` 或 `low`）, `source` |
| `exchanger displace` | `pair`, `high_output`, `low_output` |
| `exchanger drain` | `chamber` |
| `exchanger depressurize` / `exchanger reverse` | `pair` |
| `crystal open` | `tank`, `water`, `dissolved`, `solid` |
| `crystal admit` / `crystal add-water` | `tank`, `source` |
| `crystal evaporate` | `tank`, `outlet`, `amount` |
| `crystal harvest` | `tank`, `product`, `dry_crystal`, `entrained_water` |

膜规则窗和膜步区间均为左闭右开。第二笔规则发布须校验现有膜列版本。`displace` 要校验两腔和两腔内液份的版本，`drain` 要校验待排份及其腔，卸压校验双腔，换向校验双腔及腔对。晶槽进料和加水校验槽与来源液份。`show --id` 接受实体、实作或请求键，也可查 `@step/<actual>`、`@pump/<actual>` 和 `@recovery/<actual>` 凭证。`audit` 按提交事实复算，核对实体余额、按动作差额及按案差额。压力账式为期初压力能加泵能等于在账压力能加膜段损耗与置换耗散，回收转移量单列。水盐在账包含可用、签发保留、腔内、待排、槽存、蒸发和产品。

`exchanger assign` 在装腔前为整张交班单配齐高、低压来料。`high`、`low` 是可用料号列表，`items` 逐项给出空双腔 `pair`、下游膜列 `train`、运行起止秒 `start`/`end`、`permeate_pressure`、`request_water` 和最低交付水量 `minimum_water`。签发按置换混合口径算出低侧排液的真实组分与压力，再用膜口径核定各项预计透水量：规则须已发布且覆盖全段，已入账膜实作不得占窗，每份来料全单最多用一次，所有列达下限才签发。取舍取各列达标余量升序序列最大（余量留给最接近下限的列）的配法，平局按料号字典序，同一账况重算选择稳定。签发即占住选定的料（`reserved`，归到某轮某侧）和本轮装填位置，不装液、不记回能或产水；`fill` 只认归属位置，被占料经其余入口一律 `lot_unavailable`。无解或争料时签发整体拒绝，来料与腔位保持可用。回执逐项列出配到的料、预计透水量和达标余量。

### 回执及理由码

进程状态 `0` 对应 `ok` 或 `zero_flow`，`2` 对应输入、冲突、业务拒绝或审计不平，`3` 对应 `storage_failure`。请求重送会先复查身份，同请求同文或换键同实作事实会返回原回执。业务拒绝留存理由和所见版本，续办用新请求键和当前版本。存储失败回滚，库重开后可用原请求重试。

| 场景 | 理由码 |
| --- | --- |
| 输入格式 | `invalid_arguments`, `db_required`, `invalid_input_file`, `invalid_envelope`, `invalid_action`, `invalid_parameters`, `invalid_expected_versions`, `invalid_identity`, `invalid_quantity`, `invalid_coordinate_or_version` |
| 身份、状态与时间 | `request_conflict`, `actual_conflict`, `watermark_conflict`, `version_conflict`, `expected_version_required`, `invalid_rejection_reference`, `entity_missing`, `entity_kind`, `duplicate_entity`, `lot_unavailable` |
| 期初、拆分及计划 | `opening_time`, `invalid_opening_lot`, `invalid_split_amount`, `invalid_plan` |
| 膜步 | `invalid_rule`, `rule_overlap`, `invalid_run_interval`, `run_overlap`, `rule_unavailable_for_interval`, `lot_not_available_at_start`, `zero_feed_water`, `invalid_run_parameters` |
| 零流的 `result.reason` | `osmotic_equilibrium`, `below_osmotic_pressure`, `no_request` |
| 双腔 | `invalid_boost`, `wrong_side`, `chamber_not_empty`, `fill_mass`, `fill_pressure`, `both_chambers_must_be_full`, `nothing_to_drain`, `both_chambers_must_be_drained`, `both_chambers_must_be_depressurized` |
| 签单 | `invalid_assignment`, `no_feasible_assignment`, `chamber_reserved`, `assignment_mismatch` |
| 晶槽 | `invalid_initial_phases`, `pressurized_feed`, `pure_water_required`, `evaporation_amount`, `harvest_solid_amount`, `harvest_water_amount` |
| 审计及演示 | `audit_mismatch`, `fixture_mismatch` |

## 合成案卷与手算

`fixtures/` 中每行记录一个完整动作及预期回执字段。三个域各有独立的 `*-normal` 和 `*-failure` 空库案卷。基线另外用 SQLite 触发器在晶槽写入过程中制造实际事务中断，并用两条连接竞争同一份料。

- `membrane-to-recovery` 中，100 kg 水、5 kg 盐、12 bar，膜面积 1 m²，背压 0 bar，浓水压降 2 bar。渗透压 2 bar，10 秒透水 20 kg、透盐 0.02 kg。余 80 kg 水和 4.98 kg 盐在 10 bar。按比例拆出 20 kg 装高侧，另取 20 kg 零压料装低侧。压力能 `100×20×10=20000 J`，转交 `16000 J`，耗散 `4000 J`。
- `carryover-to-flux` 中，高侧 `16/4 kg`，低侧 `20/0 kg`。按每股 99% 自身与 1% 对侧混合，待排增压股为 `19.96/0.04 kg`、8 bar，零压股为 `16.04/3.96 kg`。排液后新渗透压 `40/499 bar`，5 秒透水 `3952/499 kg`，同压纯水对照为 8 kg。
- `brine-to-wet-salt` 中，实际排出的零压浓水进槽得 `90/27/0 kg`。蒸出 10 kg 水耗热 `23000 kJ`，相量为 `80/24/3 kg`。收 2 kg 干晶夹水 1 kg，随夹液带走 0.3 kg 溶盐，湿盐总量 3.3 kg。槽余 `79/23.7/1 kg`，加入 4 kg 纯水后为 `83/24.7/0 kg`。
