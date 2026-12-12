---
name: market-screener
description: 从A股全市场筛选短中线标的。用户问"今天买什么股""有什么好股票""短线/短中线选什么"时使用。不含个股分析。
metadata:
  version: 1.0.0
  tags: market, screener, short_term, mid_term, a_share
  tools: run_skill, screen_pool, scan_eltdx_auction
  # 管道工具化（2026-12-11）：选人层 universe 加载+KPI 过滤已迁 tools/finance/screen_pool（金融域通用，其他链可 search/直调）；本技能为薄壳（方法论+展示），管道经注册表标准执行面调用（落盘渐进披露）。
  # 2026-12-12：tools 声明补齐正文实际消费面——run_skill（跑 run.py 流水线）+ screen_pool（薄壳管道直调）+ scan_eltdx_auction。
  entry_funcs: run, phase1, phase2, phase3, phase4, backfill
---

# 全市场短中线选股 (market-screener)

## 何时用 / 何时不用

- **用**：用户问「今天买什么」「有什么好股票」「短线/短中线选什么」这类**全市场筛选**问题
- **不用**：用户指定了具体股票代码/个股分析——那是单票分析链路，不要走本技能

## 当前实现范围

Phase 1（代码已落地）：六池取数 → 均线换手过滤 → 龙头/跟风判定 → 三道闸 → 历史池落库。
Phase 2（市场事实 + 板块/概念统计预测，见下）。Phase 3（盘中实时分析，见下）：
对 3.1 排序结果附加描述性事实与标签，不改排序、票数与权重。
Phase 4（LLM 深度分析评估，见下）：为 top N 候选装配事实快照，
交 LLM 按六维框架做定性评估，产出为并列新维度，排序与票数仍不变。

**Agent 消费面 = `run()`**：一次跑完 Phase 1→2，返回约 18KB 的结论包
（top N 完整 + 全池排名 + 板块前 N + 市场摘要 + `report_guide`），
供主 agent 一次写结论；Phase 3/4 用可选参数或直接调用。见「调用方式」。

## Phase 2 · 市场事实与板块统计

输出全部按 **realtime（盘中实时滚动，收盘后=当日最终值）/ daily（日线与多日历史）**
两个口径分块，下游不得混用。

### 第一步 · 市场事实快照（`_market.market_state`，判断逻辑复制自 v8.5.0 归档）

- realtime 块：当日大盘资金净额；三大指数涨跌与相对开盘位置（`index_intraday`，
  vs_open_pct）；涨停/跌停/炸板家数与炸板率；板块今日强弱（行业资金流按涨跌分桶）；
  `mood/mood_score`（描述性情绪分，阈值走 env）；`intraday_bias`（偏强/震荡/偏弱，
  指数相对开盘 + 当日资金）；`cautious`（偏弱 或 近3日连续流出 ⇒ 走弱环境标记）
- daily 块：`fund_flow_days` 含 direction_seq（近5日方向序列，看持续性）、
  last_day_net_yi（末日单日净额，亿）、net5_sum_yi（近5日净额合计，亿）——
  末日单日值不得写成「5日累计」，两者口径不同不得互替；窗口锚定目标日 as_of，
  历史回放不会把「现在」的资金方向错配给目标日；
  历史日的当日净额 `fund_flow_day`（kline_1m 全天定稿口径，realtime 块资金对
  历史日恒 None，两块口径不同不得混用）
- 进程内 memo TTL `QD_SCR_MKT_TTL`（默认 60s，键含目标交易日）
- 源失败/空池显性化写入 `source_errors`，不把源故障伪装成情绪冰点
- **mood/intraday_bias/cautious 是描述性标签，非入场规则**，怎么用由调用方决定

### 第二步 · 入选票板块/概念统计与预测（`_boards.board_stats`，输入=phase1 kept rows）

- realtime 块：板块今日涨停/炸板家数（当日**全部**涨停/炸板池，不只入选票）；
  板块封板资金 = 池内 `seal_amount` 之和（亿）；今日板块资金流（主力净流入/净占比/
  总流入/总流出/板块涨幅/领涨股）；入选票数、连板高度、龙头代码
- daily 块：板块 5 日资金流（`flow_5d`，`flow5` 因子并入 score 公式）；
  今日/5日 × 行业/概念共 4 路取数**并发**执行（东财源无响应时串行会各等一遍超时，
  4×~7s ⇒ 30s+ 墙钟；并发后墙钟 ≈ 单次超时，单路失败返回空列表不炸整块）
- 强弱预测 `score/predict`：同 kind 板块内百分位归一 + env 加权
  （`QD_SCR_BOARD_W_ZT/SEAL/FLOW/CHG/LB/BROKEN/FLOW5`，
  默认 0.30/0.25/0.25/0.10/0.10/0.10/0.15，broken 为负向因子），
  score∈[0,100]，标签阈值 `QD_SCR_BOARD_PRED_HI/MID/LO/WEAK`
  （70/55/35/20）⇒ 强/偏强/中性/偏弱/弱；**描述性预测，非入场规则**
- 板块资金流名与成员表名对不齐时 `flow_missing`/`flow5_missing=True`，
  对应因子按中性 0.5 计，不伪造 0

### 第三步 · 个股排序（`_boards.rank_stocks`，日线主导，输入=phase1 kept rows + day）

- 因子（全部 T0 收盘后可得，透明加权，`QD_SCR_RANK_W_RET5/LB/ALIGN/SLOPE`
  默认 0.35/0.25/0.20/0.20；K 线统一从 `kline_batch` 复算（`QD_SCR_RANK_PRICE_BARS`
  默认 20），与历史回放同源，不依赖 parquet 落库字段）：
  ret5 近5日涨幅同批百分位、连板高度 min(lb, cap)/cap（cap=`QD_SCR_RANK_LB_CAP`
  默认 5，取自 rows）、多头排列 close>MA10>MA20（0/1）、MA10 三日斜率同批百分位
- K 线缺失/取数失败 ⇒ ret5/align/slope 全部中性 0.5（仅剩连板可分），meta 标 `kline_ok=False`
- 实时信息（role/封单/板块 score/市场 mood）**不进公式**，保留在输出行与
  `meta.market_context` 作描述性参考
- 输出 `ranked` 按 score 降序（并列依次看连板/封单/代码），行含
  `rank/code/name/score/predict/ret5/slope/align/lianban/seal_yi/role/boards/board_best`；
  `predict` 复用 `QD_SCR_BOARD_PRED_*` 阈值；**描述性排序，非入场规则**
- 富集字段（只读不进评分）：`ma5/dist_ma5_pct`（近锄5乖离，近锚强度计）、
  `pos_in_day`（收盘在当日高低区间位置）、`profit_pct/avg_cost`（筹码近似：
  近N日日线量价均匀分布累积，N=`QD_SCR_CHIP_BARS` 默认20，粗近似非精确 CYQ）、
  `lhb_net_yi`（龙虎榜净买入，席位一日游特性仅供关注度参考）

调用：`run.phase2(day=None, p1=None)`（p1 传已有 phase1 结果可复用，缺省自动跑
phase1(persist=True)）；返回 `{ok, day, count, codes, market, boards, missing}`。

## Phase 1 流水线

### 第一步 · 六池取数与归一化

| 池 | 数据来源 | 保留字段 | 口径 |
| --- | --- | --- | --- |
| a 龙虎榜 | `cnd_dragon_tiger_list` | 买入/卖出额、买卖席位数 | D 日榜 17:00 后发布，盘中须显式取 D-1 |
| b 热榜 | `cnd_hot_rank_list` | 排名 rank | 前 100（`QD_SCR_HOT_TOP`） |
| c 炸板池 | `cnd_limit_pool_list` | 首次涨停时间、炸板次数 | 丢炸板次数 > 5（`QD_SCR_BROKEN_MAX`） |
| d 涨停池 | `cnd_limit_pool_list` | 封单额、换手率、连板数、板块 | 当日收盘池 |
| e 连板池 | 由 d 历史派生 | 近 10 日涨停天数 | 涨停 ≥ 8 天即入池（`QD_SCR_LB_WINDOW/MIN`），容忍断板 |
| f 历史池 | skill 内 `_history`（JSON/Parquet） | 近 5 个**工作日**已入选代码（**不含当天**） | 回溯前序筛选结果；5 天 = 5 个工作日，按交易日历枚举 |

所有代码归一化为 6 位裸码，统计每票出现在哪些池（`pool_count`）。

### 第二步 · 均线换手过滤

- MA10 > MA20（多头排列），且两者斜率均向上（今日 > 昨日）
- 换手率 ≥ 4%（`QD_SCR_TURNOVER_MIN`）；优先用涨停池收盘值，缺失用盘中快照补并标注口径
- 周期参数 `QD_SCR_MA_FAST` / `QD_SCR_MA_SLOW`

### 第三步 · 龙头与跟风

- **连板高度优先于涨停时间**：高度越高越可能是龙头；同高度内按首板时间排龙1…龙n
- 同板块同 1 分钟内发力视为并列龙头（`QD_SCR_LEAD_WINDOW`），数据粒度限制无法区分秒级
- 晚于龙头 > 1 分钟视为跟风；用跟风股数量辅助判断板块强弱
- 板块/概念归属取 `stock_basic_info` 标签（当前快照，历史回测有成分静态残留）
- 筛选结果落本 skill 的 `data/history/`，按日分片，粒度 = 日 × 股 × 板块

### 历史池存储

- 格式 `QD_SCR_HISTORY_FORMAT`：`parquet`（默认，列存压缩）或 `json`（零依赖可读）；不支持的值直接报错，不静默降级
- 目录 `QD_SCR_HISTORY_DIR`：缺省为 skill 目录下 `data/history/`；文件名 `history_YYYY-MM-DD.<ext>`
- 同日重跑原子覆盖，幂等；f 池按交易日历枚举前 N 个**工作日** `[prev(day,N), prev(day,1)]`，**不含 day 当天**（跨周末不丢交易日），缺日仅记 `missing` 不伪造空结果
- **`backfill()` 是一次性初始化工具，非生产链路**：仅初始化时手动执行一次，从早到晚逐日筛选 5 个工作日；每日 f 池只读更早历史，不会自我强化。日常由 `phase1()` 的 persist 逐日滚动积累历史池；`phase1()` 内不隐式回填

### 第四步 · 丢弃闸

| 闸 | 规则 | 阈值 |
| --- | --- | --- |
| 4.1 | 今日涨停 + 封单 < 5000万 ⇒ 丢弃（龙头/跟风同判） | `QD_SCR_GATE_SEAL_MIN` |
| 4.2 | 高开 > 1% 且收盘涨幅 < -3% 且当日缩量（高开低走阴跌）⇒ 丢弃；价格数据缺失 ⇒ 不判（放行） | `QD_SCR_GATE_GAP_MIN` / `QD_SCR_GAP_CLOSE_TH` |
| 4.2 量能三态 | `QD_SCR_GATE_GAP_VOL_MODE`：`shrink`（缩量，默认）/ `expand`（放量）/ `off`（不判量） | 默认 `shrink` |
| 4.3 | 收盘价 < MA10 或 < MA20×(1+3%)（破线/贴线），或 近5日涨幅 < 2%（动量衰竭）⇒ 丢弃；价格/均线/前第5日K线缺失 ⇒ 不判（放行） | `QD_SCR_GATE_MA20_BUF`（默认 3）/ `QD_SCR_GATE_RET5_TH`（默认 2）/ `QD_SCR_GATE_RET5_MODE` |

4.1 按板块行判定（强板块高封单不掩盖弱板块烂板）。4.2/4.3 价格字段取自
`kline_batch`（`QD_SCR_GATE_PRICE_BARS` 回看天数，默认 10，ret5 腿需 ≥6），均线用第三步
filter 算好的 `ma10/ma20`，按股票维度聚合判定。
ret5 = 今收/5个交易日前收盘 − 1（含今日涨幅 ⇒ 涨停票天然不命中该腿，只作用于非涨停滞涨票）；
`QD_SCR_GATE_RET5_MODE`：`on`（默认）/ `off`（停用该腿）。
量能口径实测：缩量阴跌次日显著更差（T1 −5.27% vs 域 −0.94%、涨停率 0%）；放量高开低走反而
与整体持平（换手充分有承接）—— 两方向勿混用。

## Phase 3 · 盘中描述性分析

`run.phase3()` 输出只进 `signals` 块，`ranked` 与 Phase 2 返回对象逐键一致；
所有标签 `decision=False`，不进评分、不进入场规则、不改 top 数。

### 3A · 竞价信号（双口径：当日真竞价优先 + 1m 代理回放）

**当日真竞价口径**（`auction_0925` 落库后可用，**盘中当日 1m 未落库 ⇒ 代理恒空，
此路是盘中唯一竞价证据**）：`gap_pct`（开盘竞价涨幅）、`amount_yi`（竞价金额亿）、
`match_volume_wan`、`order_count`、`overnight_ratio`（隔夜承接比 = 今开竞价金额 ÷
昨日收盘竞价金额，昨日行取 prev 日 `auction_0925` 的 `close_amount`；阈值
`QD_AUCTION_OVERNIGHT_RATIO_HI` 默认 5）。昨日无竞价行时承接比如实缺省不伪造。

**1m 代理口径**（`screen_query.auction_proxy_1m`，204 交易日可复测，盘后/历史日可用）：
`open_gap`（09:31 开/前收）、`op5_ret`（09:35 收/09:31 开）、`op5_vr`、
`tail3_ret`（15:00 收/14:57 收）、`cl5_ret`（15:00 收/14:55 开）、`cl5_vr`。
两口径因子键无冲突，合并进同一 `factors`，`source` 标实际来源。

| 标签 | 触发 | 作用方向 |
|---|---|---|
| `tail_overheat` | `cl5_ret` ≥ `QD_SCR_P3_TAIL_TH`（默认 0.14） | 否决/减仓提示 |
| `gap_overheat` | `open_gap` 或 `gap_pct` ≥ `QD_SCR_P3_GAP_TH`（默认 3.0） | 否决/减仓提示 |
| `op5_strong` | `op5_ret` ≥ `QD_SCR_P3_OP5_TH`（默认 1.40） | top1-5 确认提示 |
| `overnight_strong` | `overnight_ratio` ≥ 5 且非低开 | 隔夜抢筹确认提示 |

量比按 `QD_SCR_P3_VR_CAP`（默认 10）截尾并标 `vr_capped`，不删原值语义。
增强只投 top1-5（`QD_SCR_P3_TOP_N`，默认 5）；top6~20 为系统性负区间、top21+ 中性，均不做增强。
**全市场**竞价异动扫描（热度榜 + 承接比，盘前/盘中快速预判）走 agent 直调工具
`scan_eltdx_auction`（tools/finance/eltdx_auction_tools，按竞价金额降序 + 信号标签）。

### 3B · 5 分钟板块资金异动（描述性，不进决策）

`screen_query.board_window` 复用 `window_panel(end_day=day)` 的同源窗口净额口径，
按 `stock_basic_info` 标签聚合成板块，输出 `net_pct` 排行与
`board_inflow_top` / `board_outflow_top`。三重去噪：票窗成交额低于当日窗口
amt p25 不计入、`fund_circ_ratio` 截尾 p99、成分数区间
`QD_SCR_P3_BOARD_MIN_MEMBERS/MAX_MEMBERS`（默认 8~300）；属性标签剔除复用
`QD_SCR_BOARD_EXCLUDE`。

板块信号需连续 `QD_SCR_P3_BOARD_PERSIST`（默认 3）个窗口同向才标
`persistent=True`——板块 5 分钟净占比 top1 在下一窗口仍居前 3 的比例实测仅 2.6%，
单窗口排行不可当信号。个股候选 `pull_candidate`（流入板块内资金流通比最大）与
`support_candidate`（流出板块内按 `QD_SCR_P3_SUPPORT_MODE`，默认 `min` 超跌口径）
均带 `decision=False`，只作关注列表。`circ_shares` 缺失的票显式进 `missing`，
不伪造 0、不参与极值评选。

### 3C · 早盘 09:25~09:50 三框架扫描（`_phase3.early_scan`，用户关注框架）

盘中/当日数据可得时随 `phase3()` 一起产出（失败隔离不拖垮主体）：

| 框架 | 判定 | 阈值 |
|---|---|---|
| ① 高位票健康度 | ret5 ≥ 阈的高位票 → 四态（放量上涨/缩量回撤/放量下跌/缩量横盘，量比=当日累计量/昨日全天量）；高位集体放量下跌 ⇒ 早盘市场转弱信号 | `QD_SCR_EARLY_HI_RET5`（默认 30%）、`QD_SCR_EARLY_SHRINK_VOL`（默认 0.7） |
| ② 1进2 / 2进3 | 昨 1/2 连板 + 今盘中涨幅达起步阈（`promo_run`）或竞价承接比达阈（`promo_auction`）⇒ 当日晋级候选 | `QD_SCR_EARLY_PROMO_PCT`（默认 3%）、`QD_AUCTION_OVERNIGHT_RATIO_HI`（默认 5） |
| ③ 涨幅回踩 | ret5 ≥ 20% 且当日回撤 ∈ (0, 回踩带] ⇒ 回踩观察；站稳动态 MA5=健康（重点关注）、跌破=破位（不接） | `QD_SCR_EARLY_PULLBACK_BAND`（默认 8%） |

数据口径：当日实时价/量 = `realtime_snapshot`（盘中权威源）；昨收/昨量/近 4 收 =
`kline_batch`；竞价 = `auction_0925`。历史日回测无 snapshot ⇒ 行进 missing，不伪造。
三张清单全部 `decision=False`，是关注框架非交易指令；**高位票健康度是市场信号，
读法优先于个股结论**（高位集体破位 ⇒ 当日买入档位整体降档）。

### 双源纪律与 LLM 边界

盘中链路只用 `realtime_snapshot`、回测链路只用 `kline_1m`，整条锁同一源；
两源净额差 55%~78%，只比方向与名次、不比数值。实时门控类取样 ≥14:00。
Phase 3 只产事实与标签，不接 LLM；Phase 4 才由 LLM 消费事实快照做定性评估，
输出不进任何数值权重（见下）。

## Phase 4 · LLM 深度分析评估

`run.phase4()` 对 3.1 排序的 **top N**（默认 5，`QD_SCR_P4_TOP_N`）逐票调用 LLM 做
定性评估，产出 `facts`（事实快照）+ `assessments`（评估结果）两块；
`ranked` 与 Phase 3 返回对象逐键一致。

### 事实快照（LLM 的唯一输入源）

`_phase4.build_facts` 装配六维事实：价格结构（MA5/10/20、乖离、20 日位置、
收盘位置、振幅、量比）、资金（当日净额/成交额/流通市值比、前 N 日同窗均值与比值、
逐日净额序列）、位置（5 日涨幅、连板、龙头/跟风）、题材（所属板块与最强归属）、
市场状态（mood/涨跌停/炸板率/谨慎标志/资金方向/时段）、可执行性（涨跌停幅度与
涨跌停价、是否买不进）。

资金两个口径**分母不同，禁止混用**：`net_pct_of_amt` 分母是成交额（判当日流入是否有效），
`fund_circ_ratio` 分母是流通市值（跨票比大小）。

### 判读契约

规则在 `references/`（`analysis-framework.md` 六维框架为真源，另有 `limit-rules.md`、
`market-sentiment.md`、`trading-logic.md`）。LLM 按该框架对事实做交叉验证，
输出 `verdict`（机会区/观察区/偏空区/深亏高发区/买不进/证据不足，判据见
`references/analysis-framework.md`）、六维结论、证据冲突、伪信号、可执行性、
三档周期方向与置信度、缺失项。

### LLM 边界（硬约束）

- **LLM 不产出任何数值指标**，不参与排序、加权、阈值；数值与排名永远由上游负责
- **LLM 只消费结构化事实快照**，不自己取数、不自己推算派生量
- 事实缺就标 `unknowns`，不让 LLM 补；「证据不足」≠「看空」
- 单票调用 `temperature=0.0`；输出不可解析重试一次，仍失败则该票标
  `llm_ok=False`，**不阻塞池内其余票**
- 支撑位是**粗口径**（仅 MA5/MA10/MA20 与 20 日位置），非多方法交叉验证的精确价位

## 调用方式

选人层管道已工具化：`screen_pool`（全市场六池加载 + 均线/换手过滤）属金融域通用工具，
其他链可直接调用；本技能只负责方法论与展示，不重复实现该管道（2026-12-11 薄壳化）。

经 `run_skill` 工具派活执行 `run.py::run()`（**Phase 1→2 交付入口**）；
也可在 Python 侧直接调用分 Phase 入口（连字符目录名须用 `importlib`）：

```python
import importlib
run = importlib.import_module("app.agent.skills.market-screener.run")

# Agent 交付入口：一次跑完 Phase 1→2，回紧凑结论包（推荐；run_skill 走这条）
out = run.run()                            # 最近交易日；top_n 默认 15（QD_SCR_DELIVER_TOP_N）
out = run.run(day="2026-12-02", top_n=10)  # 指定历史日/只数
out = run.run(codes="688820,301316")       # 只交付指定票（仍跑一次 Phase 1→2）
out = run.run(with_intraday=True)          # 附加 Phase 3 竞价/板块标签摘要

run.backfill()                             # 一次性初始化：回填 5 个工作日历史池（非生产链路，仅手动跑一次）
result = run.phase1()                      # Phase 1 原样（688 行级明细，供脚本/回测）
result = run.phase2(day="2026-12-01")     # Phase 2 原样（ranked/boards/market 全量）
result = run.phase2(p1=phase1_result)    # 传已有 phase1 结果复用，不重跑
r3 = run.phase3(p2=result)               # Phase 3：盘中描述性标签（ranked 原样透传）
r3 = run.phase3(day="2026-12-01", t1="10:00", t2="10:05")  # 指定历史日与 5 分钟窗口
r4 = run.phase4(p3=r3)                    # Phase 4：top N 候选的 LLM 深度评估（ranked 原样透传）
r4 = run.phase4(day="2026-12-01", top_n=3)  # 指定历史日与评估只数
```

> `backfill()` 是一次性初始化工具，不嵌入 `phase1()` 隐式执行：5 个工作日全流程有耗时成本，
> 且生产链路靠 `phase1()` 的 persist 逐日滚动积累历史池，不需要每天回填。

> 目录名含连字符，`from ... import` 是非法语法，必须用 `importlib.import_module`。

### run() 交付包（Agent 唯一消费面）

`run()` 只压缩**展示视图**，评分/排序/票数一律沿用 Phase 1/2，不做二次加权：

| 键 | 内容 |
| --- | --- |
| `report_guide` | 写作口径（字段含义、输出结构、方向纪律、口径边界）；`CONTRACT` 段声明本结果即全部证据、无旧口径字段/参数（平台提示词仍是旧契约，技能唯一可控的指令信道）；**放最前键** |
| `day` / `caliber` | 交易日与「最近交易日收盘口径」说明；`caliber.kline_as_of`=排序因子 K 线最后一根 bar 日期（应=day；滞后时进 `missing` 并须在结论注明） |
| `count` / `market` | 入选票数 + 市场摘要（mood/涨跌停/炸板率/资金方向/指数/历史日当日资金 `fund_flow_day`/源错误） |
| `boards` | 行业/概念各前 N（默认 6）：score/predict/涨停/炸板/封单/资金流/龙头/入选票 `kept_codes` 前 8 |
| `top` | 前 N（默认 15）完整行：rank/score/predict/ret5/slope/align/连板/封单/角色/收盘/涨跌幅/MA5(含乖离)/MA10/MA20/换手/vol_up/pos_in_day/获利盘/筹码成本/龙虎榜净买/最强板块 |
| `rest` | 其余票的 `[rank, code, name, score, predict]` 清单（上限 `QD_SCR_DELIVER_REST_N` 默认 100，超出聚合进 `rest_more` 统计） |
| `rejected` / `stages` / `meta` / `missing` | 丢弃原因计数、漏斗计数、权重与 K 线降级标记、源缺口 |

**为什么不再直接回 phase1/phase2 原样**（2026-12-03 实测）：phase1 rows 为
日×股×板块粒度（80 票 688 行 ≈ 366KB），phase2 boards 为全市场板块（300+ 行 ≈ 102KB），
超出 `run_skill` 47KB 预览上限后会按整条目裁尾，模型只能看到第一组板块的 4~5 只票，
于是反复重派、上下文 4 轮涨到 19 万字符。交付包约 18KB，一次调用即完整。

`run()` 返回 `{report_guide, ok, day, caliber, count, market, boards, top, rest,
rest_more?, rejected, stages, meta, missing, note[, signals]}`（`rest_more` 仅超上限时
出现；`signals` 为 `with_intraday=True` 时的竞价/板块标签摘要，不含逐拍原文）；
全量明细仍用 Python 直调 `phase1()/phase2()`（含 `rows`/`ranked`/全部板块行）。

## 数据纪律

- 取数走 `cn_stock_ext` / `screen_query` / `dragon_tiger_local`；历史池读写留在本 skill 的 `_history`，
  不依赖外部表与写库句柄
- 锚点纪律：高动量票（ret5>=20%）的强弱证伪以 **MA5 近锚**为准（拉开=强/跌破=弱），
  MA10=波段底线、MA20=趋势底线；远离 MA10 的票禁用「回踩 MA10」入场条件
- 筹码近似（profit_pct/avg_cost）为日线量价均匀分布累积，粗近似非精确 CYQ，
  仅供定性（高位密集/套牢盘重/成本压力位），禁当精确仓位
- 龙虎榜净买入仅作当日资金关注度参考（席位普遍一日游），不构成持续流入证据
- 竞价证据：Phase 3 标签覆盖排名前 `QD_SCR_P3_TOP_N`（默认 5）只，
  早晚竞价是短线重点证据，默认不跑、按需 with_intraday=true 触发
- 源故障 fail-fast，不把「取不到」伪装成「那天没票」
- 所有阈值走 `QD_SCR_*` 环境变量，禁硬编码
- 交付视图阈值 `QD_SCR_DELIVER_TOP_N`（默认 15）/ `QD_SCR_DELIVER_BOARD_N`（默认 6）/
  `QD_SCR_DELIVER_REST_N`（默认 100）只控制展示裁剪，不参与评分、排序与票数
- 换手率混入盘中快照时在 `caliber` 标注，不静默与日线口径混排
