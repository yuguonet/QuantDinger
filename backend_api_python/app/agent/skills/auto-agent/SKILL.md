---
name: stock-analyzer
description: 对目标个股做持仓决策分析：给出当前数据时点的结论、execution_core（买点/卖点/hold_days/风险收益比）、多周期视界与极简依据。当用户已持有某标的并询问如何操作/加减仓/止损止盈时使用。
metadata:
  version: 0.1.0
  tags: 个股分析,持仓决策,execution_core,技术点位,压力位支撑位修正
  tools: get_kline, get_realtime_quote, predict_direction_prob, predict_tail_prob, stat_mining_slices, market_context_frame, python_calc
---
<!-- auto-brewed 2027-01-01 from root_id=12944 chain=agent | human-edited 后请去除 auto- 前缀接管 -->
# 个股持仓决策分析（stock-analyzer）

## 使用场景

- 用户已持有目标标的，询问“拿着还是走 / 加仓还是减仓 / 止损止盈在哪”。
- 用户对上一轮分析中的压力位、支撑位等点位提出质疑（“上一轮分析有明显错误”），需要基于当前数据时点重新校准并给出结论。
- 输出形态：先按当前数据时点用一句话给结论，再给 execution_core 四要素，最后极简依据；不重列完整表格。
- 不适用：纯选股/全市场扫描（用 screen_candidates / screen_pool）、纯板块资金流分析（用 sector_* 系列）、需要下单执行的交易链路（本技能只给条件触发参考价，不是下单指令）。

## 执行流程

1. **激活技能**：`run_skill(name="stock-analyzer", arguments="<目标代码>")`，参数必须是字符串形式的标的代码。调用失败时先检查参数是否缺失/类型错误，不要重试相同调用。
2. **拉取行情数据**（多源交叉，避免单点数据导致点位错误）：
   - `get_realtime_quote(codes="<目标代码>")` → 最新价、涨跌幅、开高低收、涨跌停价；
   - `get_kline(codes="<目标代码>", timeframe="1D", days=30, adj="qfq")` → 日线序列，用于重新计算压力位/支撑位；
   - `market_context_frame(limit=3)` → 近 3 个交易日市场宽度/情绪/板块热度事实。
3. **概率与统计证据**：
   - `predict_direction_prob(codes="<目标代码>", horizon="T+1")` → 方向概率；数据不足返回 null 时写“未知”并点明缺什么，禁止兜底 0.5；
   - `predict_tail_prob(codes="<目标代码>")` → 次日尾部大涨概率（注意是尾部事件概率，不是上涨概率）；
   - `stat_mining_slices(horizon="T+1")` → 历史条件切片命中率/lift/置信区间，作为点位修正的客观依据。
4. **计算点位**：用 `python_calc(expression)` 对 K 线高低点、均线、前高前低做四则/幂/取整运算，得到压力位、支撑位、盈亏比。禁止用 bash/python 重算行情，禁止 read/grep 技能内部实现。
5. **组织结论**：按固定结构输出——
   - 一句话结论（按当前数据时点）；
   - execution_core 四要素：买点/卖点为条件触发参考价（不是下单指令），hold_days 为预计持仓时间，risk_reward_ratio 为持仓风险收益比；任一为 NULL 就写“未知”并点明缺什么；
   - horizons 仅 T+1/T+3/T+5 三个视界；
   - 极简依据（不重列完整表格）。

## 注意事项

- **参数类型坑**：`run_skill` 的 arguments 必须传字符串；曾出现 `analyze() missing 1 required positional argument: 'code'`，即目标代码未作为位置参数传入。失败后修正参数重试一次，不要原样重试。
- **点位错误修正**：用户对上一轮压力位/支撑位提出质疑时，必须以当前数据时点重新拉 K 线重算，不得沿用旧结论；多源数据交叉验证（实时行情 + 日线 + 市场情境帧）。
- **NULL 处理**：execution_core 任一要素缺失时写“未知”并点明缺什么，禁止用经验值或 0.5 兜底填充。
- **概率语义**：`predict_tail_prob` / `select_tail_topk` 给出的是尾部事件概率（P(次日涨幅>7% 或涨停)），不是上涨概率，引用时不得混用。
- **禁止越界**：不直接下单、不替用户做最终交易决定；输出仅为条件触发参考价与风险收益比。
