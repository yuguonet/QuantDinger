---
name: intraday-fund-flow-screener
description: 当用户基于当日实时资金流入询问"现在哪些股票还能买/还有机会"时使用——按资金流初筛、盘中数据复核、排雷后输出精简买入清单（代码/现价/买点/止损/T+N/一句话理由）。
metadata:
  version: 0.1.0
  tags: 资金流,盘中选股,实时行情,排雷,买入清单
  tools: get_kline, get_realtime_quote, get_lockup_expiry, get_hot_stocks_with_reason, market_flow_realtime, market_flow_daily, screen_candidates, screen_pool, search_stocks, resolve_stock, search_intel, python_calc
---
<!-- auto-brewed 2026-12-28 from root_id=9300 chain=agent | human-edited 后请去除 auto- 前缀接管 -->
# 盘中资金流选股技能

把"今日资金流入 + 现在还能买什么"这类实时问题，收敛成一份可执行的买入清单。技能只提供客观事实与流程，选股/过滤取舍规则由调用方按当轮要求外置决定，本技能不写死任何条件。

## 使用场景

- 用户问"从今日资金流入看，现在（某个实时时刻）哪些股还可以买"——需要资金流初筛 + 盘中复核 + 排雷的组合判断。
- 用户问"现在哪些股票有资金关注/值得关注"——同一条流水线，按当轮要求调整筛选口径即可。
- 不适用：
  - 历史日期复盘（资金流是当日实时口径，历史日请改用日线资金流 `market_flow_daily` 单独分析）；
  - 纯基本面/财报类问题（无资金流维度）；
  - 已持仓股票的买卖点精细计算（本技能输出的是"候选清单"，不是单票交易计划）。

## 执行流程

1. **确认时间口径与目标池**
   - 以用户所说"现在"为基准，记录当前日期与时刻（本技能所有实时数据都以此为快照点）。
   - 用 `resolve_stock(keyword, market='CNStock')` 把用户提到的名称/代码双向解析清楚；用户没点名具体标的时，直接进入全市场口径。

2. **资金流初筛（两条口径并行）**
   - 实时口径：`market_flow_realtime(with_overview=True, with_state=True)` 取当日分时累计净额曲线与方向状态，锁定"此刻仍在流入"的标的。
   - 日线口径：`market_flow_daily(days=30)` 取近 N 日逐日净额序列与分位，判断流入是"首日异动"还是"持续性强"。
   - 两条口径交叉：只在实时口径成立、日线口径持续为正的标的，优先级最高；仅单日脉冲的降级处理。

3. **盘中数据复核**
   - `screen_candidates(day='YYYY-MM-DD', max_candidates=10)`：盘中数据入口，取当日候选池（该入口只出数据、不下结论）。
   - `screen_pool(day='YYYY-MM-DD')`：取全市场管道的数据层（universe + daily + pools + counts + 时段/日历），确认当日交易日历与时段有效，避免把非交易时段数据当实时用。
   - `get_hot_stocks_with_reason(date='YYYY-MM-DD')`：取当日强势股及题材归因，用于给候选池补充"为什么强"的一句话理由。

4. **行情与K线确认**
   - `get_realtime_quote(codes)`（支持批量）：取最新价、涨跌幅、成交量、开高低收、涨跌停价，作为"现价"列的唯一来源。
   - `get_kline(codes, timeframe='1D', days=30, adj='qfq', kind='stock')`（支持批量）：取日K线确认趋势与买点结构（回踩位/突破位），**买点价位与止损价必须由K线结构推导，不得拍脑袋**。

5. **排雷**
   - `get_lockup_expiry(codes, forward_days=90)`（支持批量）：查未来 90 日限售解禁占比，过大的剔除或标注风险。
   - `search_intel(scope='stock', codes=...)`：查负面情报（监管、业绩暴雷等），命中即剔除。

6. **计算 T+N 期望值列**
   - 用 `python_calc(expression)` 对每只候选计算 T+1/T+3/T+5 的可量化指标（如买入价到历史相似结构的涨幅概率/幅度），表达式只做四则/幂/取整/取模与少量数学函数，不执行任意代码。

7. **按输出壳写结论（硬约束）**
   - 只回答"买什么 / 什么价位买 / T+N 能不能赚 / 走坏了能不能全身而退"四件事。
   - 禁止长篇分析，表格行数随推荐数浮动，正文保持精简，必须用下表：

   ```markdown
   ## 买什么（N 只，N=实际符合条件数；可空；可加一句共性提示如「均需回踩再买，勿追高」）
   | 代码 | 现价 | 买点价位 | 止损价 | T+1/T+3/T+5 | 一句话理由 |
   |---|---|---|---|---|---|
   | 目标代码 | 现价 | 买点价位 | 止损价 | T+1/T+3/T+5 | 一句话理由 |
   ```

   - 代码=6 位数字；买点/止损写具体价位；无符合条件标的时如实写"今日无符合条件的标的"，不得凑数。

## 注意事项

- **参数类型不要写反**：`get_realtime_quote(codes)`、`get_kline(codes, ...)`、`get_lockup_expiry(codes, ...)`、`search_intel(codes=...)` 的 codes 均为字符串/列表按签名传；日期一律 `'YYYY-MM-DD'` 字符串。
- **执行型技能入口不要乱传参**：若走 `run_skill(name, arguments)` 这类执行型技能流水线，arguments 只按入口要求的格式传（空 arguments 或 `{"fn": "run"}`），**不要**自行塞 `strategy`/`top_n` 之类未声明参数——轨迹里真实踩过这个坑：传了未知参数直接报 `未知参数` 错误。正确做法是按 hint 提示重试一次，禁止为此去 read_skill / search_resources / 激活工具重查。
- **不要重复造轮子**：拿到执行型技能的 `result` 后直接写结论；禁止再 read/grep 其 full_path、禁止 activate_tools、禁止 bash/python 重算。
- **数据缺失处理**：实时资金流接口失败时降级用 `market_flow_daily` 日线口径，并在结论里注明"实时口径缺失，基于日线口径"；`screen_candidates` 当日无数据时明确说明，不退回前一日数据冒充当日。
- **熔断**：同一入口连续两次失败后停止重试，改走替代工具链路，并在给用户的结论里标注哪些环节用了降级数据。
- **不写死规则**：筛选条件数（资金流入阈值、解禁比例上限等）由当轮用户要求或调用方决定，本技能只负责把客观数据取齐、按输出壳收敛。
