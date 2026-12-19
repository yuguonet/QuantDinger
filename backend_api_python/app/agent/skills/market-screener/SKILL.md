---
name: market-screener
description: 从A股全市场筛选短中线标的。用户问"今天买什么股""有什么好股票""短线/短中线选什么"时使用。不含个股分析。
metadata:
  version: 3.0.0
  tags: market, screener, short_term, mid_term, a_share
  tools: run_skill
  entry_funcs: [run]
---

# 全市场短中线选股 (market-screener v3)

> **执行型技能**：取数与判读在技能内部一次完成。你只需调一次 `run_skill`，然后按返回体的
> `report_guide` 写结论。**禁止** `read`/`grep`/`bash`，**禁止**再逐个调用数据工具
> （筛选/榜单/资金/竞价/K线）——旧版逐工具取数 + 读源码是 22 次 LLM、
> 4 分钟的主因，v3 已把这段下沉为一次批量运行。

## 一、调用（唯一入口）

```json
run_skill(name="market-screener", arguments='{"kwargs": {"max_candidates": 6}}')
```

- 可选参数：`day`（YYYY-MM-DD，空=当前数据日/盘前取上一交易日）、
  `max_candidates`（1-10，默认 6）、`with_auction`（默认 true）。
- 同轮同名同参重复调用会被执行层去重短路（直接回上次结果）——**不要把它当验证**。
- 参数写在 `kwargs` 里；顶层直接写同名参数也会被折叠，但推荐 `kwargs` 写法。

## 二、返回体（证据终点，直接引用）

| 字段 | 内容 |
|---|---|
| `day` | 数据日 |
| `next_trade_day` | **执行窗口**：数据日的下一交易日（竞价候选就在这一天的开盘参与） |
| `summary` | **首行结论（确定性生成）**：`title` / `headline` / `today_buyable` / `auction_relay` / `avoid` / `auction_window`。`title` 与 `headline` 都已带日期锚定，原样复制 |
| `market` | 涨停/跌停/炸板家数、`broken_rate`、大盘主力净额、5 日方向序列、`cautious` |
| `candidates[]` | **可买候选**（已过均线多头+换手；封板票不在内）：`close/ma5/ma10/ma20/ret5_pct/pos20/dist_ma20_pct/vol_ratio/structure` + `verdict/reasons/horizons` |
| `auction_candidates[]` | **封板票 → `next_trade_day` 开盘竞价候选**：`stage/seal_yi/open_count/turnover/board` + **龙头分档** `lead_type/theme/theme_zt_count/lead_rank/theme_kind` + `verdict/reasons`。竞价承接字段取自 `next_trade_day` 那场集合竞价；未落库时 verdict 只按封板质量给 |
| `counts` | 七池计数（universe/kept/pools） |
| `unknowns[]` | 未获取维度（必须如实写进结论） |
| `source_errors` | 数据源失败明细（可用于说明原因，不用于编数） |
| `report_guide` | 输出模板与口径 |

`horizons` 只有 `T+1` 带 `confidence`（把握度）；`T+3/T+5` 只给方向与触发/证伪，不给概率。

## 三、输出格式（结论先行）

```
<标题：原样复制 summary.title>       ← 禁止自己造标题或写「明日/今天」
<次行：原样复制 summary.headline>    ← 只能复制，不得改写桶别与只数

① 市场一句：涨停/跌停/炸板/炸板率/大盘资金方向（数字取自 market）
② 可买候选表：代码/名称/池(pools)/结构(structure)/换手/判定(verdict)/依据(reasons)（≤6 行，取自 candidates）
③ 竞价候选表：代码/名称/板高(stage)/封单(亿)/**龙头档(lead_type+lead_role+theme+组内名次)**/判定（取自 auction_candidates）
④ 重点票：只对 candidates 逐票写「T+1 看多(把握X%)｜T+3 中性｜T+5 …｜条件:…｜证伪:…」
⑤ 风险一句：炸板率、连板高度、仓位建议
```

结尾一句口径：`数据截至 <day>；非投资建议。`

## 四、硬规则

1. **涨停≠可买（数据日当天）**：`auction_candidates` 里的票（含首板、2 板「可接力」、连板）
   在**数据日当天**不得写进"可买"——它们是 `next_trade_day` 开盘的执行清单。
   可买只统计 `candidates` 里 `verdict=机会区` 的票；`summary.headline` 已按此口径
   生成且带日期锚定，**原样复制**。
   ⚠ 不写「明日」：凌晨/盘前跑时数据日是上一交易日，"明日"与用户墙钟的"今天"冲突
   （实测 002045：数据日 12-17 的竞价候选，就是 12-18 今天开盘可参与的票）。
   标题与首行都从 `summary.title` / `summary.headline` 原样复制，全文只用具体日期。
2. **早盘只做龙头**（2026-12-18 用户裁定）：`auction_candidates` 的 `lead_type`
   必须如实写出（`龙头`/`跟风`/`孤票`）+ `lead_role`（日内领涨/空间高度/双料）
   + `theme` + `theme_zt_count` + `lead_rank`。**龙头 = 同板块内当日涨停最早者**
   （板块=细分行业优先，行业单只时用概念题材；**行业与题材冲突时以行业为准**；
   **竞价窗口仅 09:25~09:35**，窗口外封板不算领涨、不进竞价清单），
   组内最高板（≥2 且高于最早那只）也算龙头。
   `verdict` 含「早盘不做」的票（跟风/孤票）只能写进「不做/回避」一栏，**严禁**
   改写成可接力或建议竞价买入。
3. **auction 没有 horizons**：竞价候选只写封单/开板/换手/竞价承接与 `verdict`，
   严禁为其编造 T+1 方向、触发位或证伪位（该字段只存在于 `candidates`）。
4. **数字只来自返回体**：不引用未返回的数字，不自行排序/评分；`unknowns` 列出的维度
   写「未获取」，不猜、不编抢筹。禁止自算分数（炸板率直接写 `broken_rate`）。
5. **方向词五选一**：看多 / 看空 / 中性 / 证据不足 / 未知；`证据不足 ≠ 看空`。
6. **不改判**：`verdict`/`horizons` 已由技能确定性给出；你的职责是组织语言与取舍，
   不是二次投票。
7. 只对返回体里出现过的票下判定，不把单票结论推广到全池计数。

## 五、判据与阈值（运行期不要读 references）

- 判据（维度 0-6：支撑 > 位置 > 量价 > 资金 > 市场状态 > 可执行性）已编码在
  `scripts/run.py`；`references/` 是历史完整存档，**运行期禁止读取**（旧版正是读它耗时）。
- 可调阈值（env，重启进程生效）：`QD_SCR_BROKEN_RATE_CAUTION`(25) /
  `QD_SCR_OUTFLOW_DAYS`(3) / `QD_SCR_SEAL_MIN_YI`(0.5) / `QD_SCR_KLINE_DAYS`(30) /
  `QD_SCR_AUCTION_MIN_YI`(0.5) / `QD_SCR_FLOW_DAYS`(5) / `QD_SCR_AUCTION_TOPN`(60) /
  `QD_SCR_TAG_NOISE`（非题材标签黑名单，逗号分隔；默认 融资融券/沪深股通/专精特新/地域板块等）/
  `QD_SCR_AUC_WIN_START`(09:25) / `QD_SCR_AUC_WIN_END`(09:35)（竞价有效窗口）。

## 六、空结果 / 失败处理

- `ok=true` 但候选为空：**空也是结论**——直接交付并说明口径（七池未产出/过滤后无票）。
- `source_errors` 非空：按 `unknowns` 标注缺失维度，不重试同一参数；
  确需重试最多一次，且应改变 `day` 或条件，不要同参重跑。
- `scan_eltdx_auction` 报「竞价快照未落库」在收盘后/09:25 前属**正常**（执行日竞价还没发生）：
  不重试、不拿数据日早盘竞价顶替，竞价候选只按封板质量写。
- 技能超时/异常：如实告知失败原因，不回退到逐工具取数（那会重新引入旧版问题）。

> 本技能 = `scripts/run.py`（确定性取数与判读）+ 本文（调用契约与写作规范）。
> 数据取自既有工具（筛选池/榜单/资金流/竞价/K线），单次批量调用，不另建取数链。