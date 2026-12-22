---
name: market-screener
description: 从A股全市场筛选短中线标的。用户问"今天买什么股""有什么好股票""短线/短中线选什么"时使用。不含个股分析。
metadata:
  version: 3.2.0
  tags: market, screener, short_term, mid_term, a_share
  tools: run_skill
  entry_funcs: [run]
---

# 全市场短中线选股 (market-screener v3.2)

> **执行型技能**：取数与判读在技能内部一次完成。你只需调一次 `run_skill`，然后按返回体的
> `report_guide` 写结论。**禁止** `read`/`grep`/`bash`，**禁止**再逐个调用数据工具
> （筛选/榜单/资金/竞价/K线）。

## 一、调用（唯一入口）

```json
run_skill(name="market-screener", arguments='{"kwargs": {"max_candidates": 10}}')
```

- 可选参数：`day`（YYYY-MM-DD，空=当前数据日/盘前与盘中取上一交易日）、
  `max_candidates`（默认 10；**买几只就说几只**，不要写大再靠正文收窄）。
- **`profile`**（默认 `standard`）：**只是 T+N 分账标签，不改任何判据**。
  · `standard` → 记 `market-screener`（与历史样本同池）
  · 其它任意标签（如 `strict`）→ 记 `market-screener@<标签>`
  用途是让盘后比较"不同规模/不同判据版本"的命中率，**不要指望它改阈值**。
- 同轮同名同参重复调用会被执行层去重短路（直接回上次结果）——**不要把它当验证**。
- 参数写在 `kwargs` 里；顶层直接写同名参数也会被折叠，但推荐 `kwargs` 写法。
- **没有** `with_auction`：开盘竞价分支已取消（v3.1）。

## 二、返回体（证据终点，直接引用）

| 字段 | 内容 |
|---|---|
| `day` | 数据日（已完结交易日） |
| `session` | `mode`（premarket/auction/intraday/postmarket）、`is_intraday`、`hhmm`、`note` |
| `summary` | **首行结论（确定性生成）**：`title`/`headline`/`buyable`/`watch`/`avoid`/`blocked`/`close_auction_anomalies`。`title`、`headline` 已带日期锚定，**原样复制** |
| `market` | 涨停/跌停/炸板家数、`broken_rate`、大盘资金 `main_net_yi`+`main_net_as_of`、`direction_seq_5d`、`net5_sum_yi`、`cautious` |
| `sector_focus` | 板块资金聚焦：盘中=当日板块榜（`top`/`breadth_in_pct`/`conservation_ratio`/`skewed`）；盘后=3/5/20 日累计（`top`/`outflow`/`inflow_boards`/`concentration`）+`signals` |
| `candidates[]` | **可买候选（已过两道资金闸）**：`close/ma5/ma10/ma20/ret5_pct/pos20/dist_ma20_pct/vol_ratio/structure` + `lead_type/lead_role/lead_kind/leader_basis/theme/zt_streak/seal_yi` + `live_change_pct/live_fund_ratio`（仅盘中，量价两条证据） + `chip`（筹码：`avg_cost/profit_pct/dist_avg_cost_pct/concentration_90/range_90/support/resistance/peaks`）+ `states`（离散状态：结构/位置/乖离/量价/资金/筹码成本/获利盘/集中度/**筹码趋势**/**均线形态 ma_align·ma20_slope·ma_cross·ma_spread_pct·above_ma_n**/**MACD macd_pos·macd_cross·macd_hist**/**theme_rank 板块内涨停名次**/**sector_rank 板块资金榜名次**）+ `score`（**仅复测分与 T+1 把握度，不参与定档、不写进报告**）/`segments_used` + `seg1_yi/seg2_yi/rt_as_of` + `verdict/reasons` + **`buy_plan{zone,stop,valid_to,hold_until}`（买点区间/止损/各视界截止交易日）** + `horizons`（三视界条件推导：T+1 分档、T+3 趋势资金延续、T+5 环境主线；只 T+1 带把握度） |
| `gate_blocked[]` | **被资金闸挡下**的票：`code/name/gate`（日线资金｜盘中资金）+`reasons` |
| `live_watch[]` | **盘中资金为王前列**（仅盘中，盘后为 `[]`）：七池全量大池按实时 `fund_ratio`（当日净额÷流通市值×100）降序前 `QD_SCR_LIVE_TOPN`(30) 只，字段 `code/name/change_pct/fund_ratio/tradeable/limit_up/pools`。`tradeable=false`=昨日未过日线过滤（只观察、不给买点）；`limit_up=true`=按实时涨幅判的当日封板；`pools` 是**昨日七池**归属 |
| `close_auction` | 收盘竞价异动（仅盘后）：`rows[]`（`cl5_ret/tail3_ret/cl5_vr/flag`）+`anomalies`+`counts`；盘中为 `null` |
| `regime` | **盘中三层事实**（仅盘中，盘后为 `{}`）：① `market`=`market_breadth`（`breadth`/`sentiment`(含`broken_rate`)/`index`/`grades`**分维度**/`split`撕裂/`size_divergence`）② `board_strength`=资金榜板块的强度三证据（`rank`/`net_yi`/`up_ratio`/`avg_change_pct`/`vs_index_pp`/`grade`）③ `scope_hints[]`=范围提示。**只作参考**：不改 verdict、不删候选，禁止写成硬规则 |
| `counts` | 池计数 + `gate1_checked/gate1_passed/final` + `watch_scored`（七池里**可评估**=有价有资金比、参与资金排序的只数）+ `watch_ranked`（**实际返回**只数，恒等于 `len(live_watch)`，上限 `QD_SCR_LIVE_TOPN`(30)；两者差=被排序但未进前 N） |
| `trace` | **判断落库结果**：`{"written": n, "dedup": n}`，或 `{"skipped": "盘中不落库（判定未定稿）"}`。盘后已写进 `qd_agent_traces` 进入 T+N 复盘 |
| `caliber` | 本期实际口径（波次/龙头/排序/权重/闸门阈值） |
| `unknowns[]` | 未获取维度（必须如实写进结论） |
| `source_errors` | 数据源失败明细（可用于说明原因，不用于编数） |
| `cache_hits[]` | 本轮命中缓存的源（说明数据新鲜度，不改结论） |
| `report_guide` | 输出模板与口径 |

`horizons` 只有 `T+1` 带 `confidence`；`T+3/T+5` 只给方向与触发/证伪，不给概率。

## 三、输出格式（四段，结论先行）

```
<标题：原样复制 summary.title>       ← 禁止自己造标题或写「明日/今天」
<次行：原样复制 summary.headline>    ← 只能复制，不得改写桶别与只数

① 可买清单（放最前，只列 verdict=机会区，按 rank 升序）：
   代码｜名称｜龙头档(lead_type + lead_kind，如「龙头·龙一(炸板)」/「跟风」)｜
   买点区间(buy_plan.zone 低~高)｜止损(buy_plan.stop)｜
   方向 `T+1 看多(78)｜T+3 看多｜T+5 中性`
   —— 用户只关心「买哪个、什么价位、到哪天有效」，一行一票，表下 ≤2 条理由。
   **不单列「有效期到」**：方向列已隐含（最后一个看多视界就是有效期）。
② 依据与背景（简短）：市场一句（涨停/跌停/炸板/炸板率 + 大盘净额与 5 日方向）、
   板块一句（前 3 行业 + 集中度，数字取自 sector_focus）、观察区与被资金闸挡下的
   票各一句话写**只数 + 前 3 只名字**（闸1 是全量过闸，被挡可能二十来只，禁止全列）。
③ 收盘竞价异动（仅盘后）：只写 flag=抢筹/抛压 的票与计数，标注「观察级」。
④ 盘中资金前列（仅盘中）：七池大池按实时资金流通比降序的前几只，
   代码｜名称｜涨幅%｜资金流通比%｜状态（可买池内／仅观察(日线未过关)／已封板）。
   —— 这是**观察面**，与①可买清单是两件事，不混排；只列前若干只，
   标注「观察级，不给买点」，并写一句「七池 N 只 → 可评估 M 只 → 前列 K 只」
   （N=`counts.pools` 合计，M=`counts.watch_scored`，K=`counts.watch_ranked`=`len(live_watch)`）。
```

`states`（结构/位置/乖离/量价/资金/筹码/均线/MACD）是**回溯用证据**，不要铺成主表列；
你的工作是把它们组合成 ≤2 条「为什么」，**不要折算成分数、不要加权、不要写总分**。
`leader_basis` 在表下一句注明（盘后=分时涨停时间｜盘中=盘中量价齐升｜空间高度=板高）。
`buy_plan` 的价位与日期**照抄**，不要自己算价、不要改日期（`valid_to` 是交易日历）。

## 四、硬规则

1. **涨停≠可买（仅盘中）**：**盘中**已封住的票买不到 —— 但**不再删票**，而是保留在候选里
   并标 `tradable=false`、`buy_plan.zone=null`（`reason="当日封板，盘中买不进；次日回踩区间才有效"`）。
   理由是封板票是「板块强度 + 龙头地位」的唯一证据（2026-12-21 口径："在 106 只股里选"）。
   **盘前/盘后**全部并入候选（T+1 有买入机会，`pools` 含 `zt`、`limit_up=true`）。
2. **两道资金闸是前置的**：`gate_blocked` 里的票只是"被挡"，**不得**改写成可买；
   `unknowns` 含"资金未获取"时写「资金闸未获取」，不得当作通过或否决。
3. **不改判**：`verdict`/`horizons` 由技能按**分层判据**确定性给出；你只组织语言与取舍，
   不重算分数、不二次投票、不写加权/总分。`观察区 ≠ 可买`，`证据不足 ≠ 看空`。
   `score` 只是复测分（还用作 T+1 把握度），不参与定档，也不要写进表格。
4. **分段不是权重游戏**：盘中段1/段2/段3 = 0.2/0.3/0.5 只用于合成复测分；盘后只有段3。
   档位来自分层判据（结构→位置→资金），禁止给盘后编"盘中资金"。
5. **收盘竞价只做观察**：`close_auction` 仅盘后有；只写 `flag` 与计数，不写方向、买点、
   仓位建议。15:00 前该块为 `null` 属正常。
6. **数字只来自返回体**：不引用未返回的数字，不自行排序/评分（candidates 已带 `rank`，
   按 rank 输出）；炸板率直接写 `market.broken_rate`（分母是 涨停+炸板），不要自拼比例。
7. **日期锚定**：全文只用具体日期（`summary.title`/`headline` 已锚定），
   禁止「明日/今天/次日」这类相对日期词。
8. 只对返回体里出现过的票下判定，不把单票结论推广到全池计数。

## 五、口径（运行期不要读 references）

- **波次**：连续 `QD_SCR_WAVE_BREAK_DAYS`(3) 个无涨停日断波；窗口涨停占比**严格 >**
  `QD_SCR_WAVE_MIN_DENSITY`(0.5)；波首=断波后首个涨停。例：`00011001`=3 板、`00110001`=1 板、
  `00011`=2 板。
- **龙头（盘后/盘中两套口径）**：同板块（细分行业优先，成员≥2；行业单只才用去噪概念）内
  **盘后**取当日**最先涨停**者=龙一（在整个板块/概念成员里选，封板池 ∪ 炸板池，时间取
  分时首次涨停）；**盘中**只在该板块**已识别的龙头/跟风梯队内**按「谁先领涨」重排——
  领涨 = **量价齐升**：当日涨幅与资金流入强度（`fund_circ_ratio`，按流通市值归一）两条轴
  同时靠前，单边大不算；涨幅前三记龙一/龙二/龙三。
  同 2 分钟内涨停记龙二/龙三（盘后口径）；
  组内最高板（≥2 且高于最早、且是封板票）=空间高度；同一只=双料；行业与题材冲突以行业为准。
  炸板票可认龙一/龙二/龙三，但带 `lead_kind=炸板` 且不参与「空间高度」；
  `leader_basis` 标明该档是按分时涨停时间、实时涨幅还是板高认定的，报告须如实写出。
- **排序**：**盘后**龙头档 → |2−连板| → 封单↓ → 代码，取前 10；「<3板 且 强封单+开板0」
  追加在后。**盘中**改由实时资金排序：非封板且昨日过关的票按 `fund_ratio`（资金流通比）降序
  优先，同额再按规则③兜底 —— 只换「先看谁」，档位/买点判据完全不动。
- **盘中三层顺序（大盘 → 板块 → 个股，`regime`，仅盘中）**：开盘先看大盘分维度档位与
  `split`（撕裂必须显式说撕裂，禁止说成"中性"）；再看 `board_strength` 三证据定板块强弱；
  最后看个股属于强/中/弱板块、与 `size_divergence` 的大小盘风格是否匹配。**这些是参考不是闸**：
  大盘强→可放开范围含跟风；大盘弱→只看强板块龙头；撕裂→按撕裂选（创业板强则优先创业板票、
  小盘活跃则优先小流值龙头）。**禁止**据此删票或改 verdict。
- **盘中资金为王（`live_watch`，仅盘中）**：盘中**不重筛池**，直接复用 `screen_pool` 已落盘的
  七池全量（实测 232 只），按实时 `fund_circ_ratio`（当日净额 ÷ 流通市值 × 100，已按盘子归一）
  降序取前 `QD_SCR_LIVE_TOPN`(30) —— 口径是「资金为王」，涨幅只作第二参照，**不是涨幅榜**。
  明确放弃只按当下可判的两条：无涨幅（停牌/无 tick）、无资金流通比（无流通股本/无净额），
  其余全部纳入（实测 232 → 可评估 196）。它只作盘中观察面：`tradeable=false` 是昨日未过
  MA10>MA20+换手≥4% 的票，**不给买点**；买点判据单源仍是 `kept`，票池与判据不混。
- **评分**：盘中把 段1(最近5分钟) / 段2(09:30→T−5min) / 段3(日线) 按 0.2/0.3/0.5 合成
  **复测分**；盘后只有段3。**档位不看分数**，看分层判据：结构主档（均线空头→偏空区）→
  位置（20日位置>85 或乖离>15% 不判机会）→ 资金（5/20日双流出不判机会）→
  **炸板龙头（`lead_kind=炸板`）不判机会区（降为观察区）** → **所属板块未进资金榜前5
  （`sector_top5=false`，仅板块数据可用时判）不判机会区（降为观察区）** → 量价/筹码
  只做状态标注。`score` 仅用于 T+1 把握度与跨轮复测。
- **筹码（参考项）**：`chip.avg_cost` = 筹码平均成本（**主力价位代理**），
  `chip.concentration_90` = 筹码集中度（**主力仓位代理**：高=控盘强，低=筹码发散），
  `chip.profit_pct` = 获利盘（>80% 兑现压力、<20% 套牢重）；`chip.evolution` 是近 5 日
  演化（成本上移 + 宽度收敛=吸筹，宽度扩张=派发/换手）。它**不设门槛、不参与加减分、
  不参与排序键、不得单独改变 verdict**——筹码好而结构/资金差，照样不买。
  来源 = K 线三角分布+时间衰减（`compute_chip_core`），是**分布代理不是真实持仓**，
  禁止写成「主力持仓 xx%」；数据缺失时 `chip=null`，states 里对应项为 null。
- **盘中 VWAP（仅盘中）**：`states.vwap` = 当日成交量加权均价（`ΣΔvol×last / 累计量`，
  来自 `realtime_snapshot` 分钟快照），`dist_vwap_pct` = 现价偏离%，`px_vs_vwap` =
  均价上方/下方/附近（±0.15%）。它是**当天多空成本线**：长时间压在均价下方 = 今天进场
  的人整体亏钱、反弹有抛压；站上均价且回踩不破 = 承接有效。盘后不出该项（日线没有
  成交额字段，VWAP 对次日已无实时意义），缺失时 `states` 无此键。
- **均线/MACD 形态（参考标签）**：`states.ma_align`（多头排列/空头排列/均线纠缠）、
  `ma20_slope`（上翘/走平/下弯，阈值 ±0.3%）、`ma_cross`（近 5 日 MA5 上穿/下穿 MA20）、
  `ma_spread_pct`（MA5 与 MA20 距离%）、`above_ma_n`（站上几条均线）、`macd_pos`（零轴
  上/下）、`macd_cross`（近 3 日金叉/死叉/多头/空头排列）、`macd_hist`（红/绿柱放大·缩短）。
  全部由同一份 K 线确定性算出（MACD 12/26/9），只作综合判断的印证，**不参与定档**。
- **资金形态（`states.flow_pattern` / `states.flow_worst_pos`，仅标注不参与定档）**：
  由「30 日逐日净额」派生，把资金的**走法**交给模型，代码不做加减。
  · `先撤后回`（20日<−10% 且 5日>5%）：回测（955 只全市场随机、2026-04-28~12-18、
    事件级冷却 20 日）48 次，T+5 超额 +1.01pp、中位 +0.18%（基准中位 −1.04%）、胜率
    42%→53%，事件跨 7 个月 ⇒ **有利形态，必须写进依据**；但 t=0.80 不显著、阈值很脆
    （5 日放宽到 >0 失效、收紧到 >10 转负）⇒ **不得据此上调档位**。
  · `持续流入`（20日>5% 且 5日>5%）：1743 次，T+5 超额 −0.63pp、**t=−2.83**（显著跑输）
    ⇒ 写成**兑现风险提示**。
  · `持续流出`（20日<−10% 且 5日<−5%）：全市场下跌市超额 +0.93pp（超跌反弹），但七池
    强票池里 T+3 −0.80%（趋势破位）⇒ 只陈述、不下结论。
  · `flow_worst_pos`（1=5日内最早 … 5=数据日）：落在 4~5 须标「近两日大额流出」，其
    T+3/T+5 比落在前段(1-2) 差 0.86pp（20403 样本，两种口径一致）。
  该形态较稀少（全市场约 0.3 次/日，七池约 0.07 次/日），未命中就不写。
- **两道闸**：闸1（`stock_flow_daily`）**只拦真差的** —— 20日 与 5日净占比**双负**
  （低于 `QD_SCR_GATE_D20/D5`(0)）**且** 数据日单日仍净流出 → `block=双负·仍在流出`；
  双负但数据日已转净流入只标注「正在回流」；单腿负不否决。
  「累计流入偏大」（5日 > `QD_SCR_FLOW_HEAVY_R5`(20) 或 20日 > `QD_SCR_FLOW_HEAVY_R20`(10)）
  只标 `flow_heavy`，交模型判断兑现风险，**不否决** —— 资金强不是缺点。
  逐日数据在返回的 `data`（30 日序列）里，判「仍在流出」用它而非累计值（累计滞后）。
  闸1 对**全部候选**执行（不预筛名额），取数按 20 只分块，报告按 `counts.gate1_checked` 披露。
  闸2=当日分钟净额为正（`stock_flow_realtime`，仅盘中）。
- **判断落库 + T+N 复盘**：盘后跑会写 `qd_agent_traces`（`layer='chain'`、
  `name='market-screener'`、`parent_id IS NULL`），每只候选按 T+1/T+3/T+5 **各一行**，
  `action` 由方向映射（看多→buy／中性→hold／看空→sell／证据不足→skip），`factors` 存
  verdict+states+chip+龙头档。`chain/evaluator.auto_evaluate()` 每日扫 pending，按交易日历
  算成熟日（T+1/T+3/T+5）后回写 `pnl_pct/correct`；**中性样本 `correct=NULL`，不进胜率**。
  幂等（同 day+code+timeframe 不重复写）；盘中不落库；`QD_SCR_TRACE=0` 可关闭。
- **阈值 env**（重启进程生效）：`QD_SCR_GATE_D20`(0) / `QD_SCR_GATE_D5`(0) /
  `QD_SCR_FLOW_HEAVY_R20`(10) / `QD_SCR_FLOW_HEAVY_R5`(20)（仅 `flow_heavy` 标注阈值，不参与否决） /
  `QD_SCR_GATE_RT_YI`(0) / `QD_SCR_SEG_MIN`(5) / `QD_SCR_SEG_SCALE_YI`(0.3) /
  `QD_SCR_SEAL_MIN_YI`(0.5) / `QD_SCR_BROKEN_RATE_CAUTION`(25) / `QD_SCR_LIVE_TOPN`(30) /
  `QD_SCR_CAU_RET`(1.0) / `QD_SCR_CAU_VR`(2.0) / `QD_SCR_WAVE_BREAK_DAYS`(3) / `QD_SCR_CHIP_DAYS`(60) /
  `QD_SCR_WAVE_MIN_DENSITY`(0.5) / `QD_SCR_KLINE_DAYS`(30) / `QD_SCR_FLOW_DAYS`(5) /
  `QD_SCR_TAG_NOISE`（非题材标签黑名单，逗号分隔）。

## 六、空结果 / 失败处理

- `ok=true` 但候选为空：**空也是结论**——直接交付并说明口径（七池未产出/过滤后无票/被闸挡下）。
- `source_errors` 非空：按 `unknowns` 标注缺失维度，不重试同一参数；
  确需重试最多一次，且应改变 `day`。
- 盘中「分钟级资金未获取」：段1/段2 缺失，权重已按段3 归一——如实写"盘中资金未获取"，
  不要编盘中净额，也不要因此否决候选。
- 收盘竞价 `counts.samples=0`：写"尾盘 bar 不足/未定稿"，不重试、不编数据。

> 本技能 = `scripts/run.py`（确定性取数与判读）+ 本文（调用契约与写作规范）。
> 数据取自既有工具（筛选池/榜单/资金流/K线/板块资金），单次批量调用，不另建取数链。