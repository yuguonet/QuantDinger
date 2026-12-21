---
name: auto-market-screener
description: 面向 A 股全市场的多因子选股筛选技能。当用户要求"选股/筛选/找标的/强势股/板块轮动/资金流选股/集合竞价异动/解禁避雷"等泛化选股任务时使用；按七池管道加载目标日强势池，再叠加均线/换手/资金流/解禁等客观因子过滤，输出候选标的清单。
metadata:
  version: 0.1.0
  tags: 选股,screener,强势股,板块资金流,集合竞价,解禁,A股
  tools: screen_pool,get_hot_stocks_with_reason,scan_eltdx_auction,get_realtime_quote,get_kline,stock_daily_analysis,stock_flow_daily,market_flow_realtime,market_flow_daily,sector_board,sector_flow_realtime,sector_flow_daily,sector_members,search_intel,get_lockup_expiry,resolve_stock,python_calc,regex_test,read_artifact,recall,remember
---
<!-- auto-brewed 2026-12-21 from root_id=16328 chain=market-screener | human-edited 后请去除 auto- 前缀接管 -->
# A 股全市场选股筛选器

## 使用场景

- 用户提出泛化的选股/筛选诉求：找今日强势股、按板块资金流筛票、集合竞价异动扫描、解禁避雷、均线/换手形态过滤等。
- 需要"先扫池、再过滤、最后归因"的两阶段以上筛选链路。
- 需要把筛选结果沉淀为长期结论（remember）或读取历史相似案例（recall/search_knowledge）辅助判断。

**不适用**
- 单一个股深度诊断（应走个股分析类技能，不走全市场扫描）。
- 纯行情查询（get_realtime_quote/get_kline 直接调用即可，无需本技能）。
- 涉及 create_alert_job / watchlist / stock_rank 等近期胜率偏低工具的链路，尽量改用 screen_pool + 客观因子组合替代。
- 非 A 股市场标的（resolve_stock 默认 market=CNStock，跨市场需显式传参）。

## 执行流程

1. **解析目标实体与筛选意图**
   - 对用户提到的名称/代码/板块，先用 `resolve_stock(keyword, market='CNStock', limit=0)` 双向解析为规范代码；模糊名走 limit>0 取候选。
   - 明确目标交易日：用户说"今天/当日"时，以行情时间戳为准；历史回筛则显式传 `day`/`start_date`/`end_date`。

2. **加载强势池（七池管道）**
   - 调用 `screen_pool(day=<目标日>, with_lhb=True, with_close_auction=False)`。
   - 该工具内部完成七池加载 → 均线/换手过滤，Agent 直调即可，不要自行重复实现均线过滤。
   - 输出为当日候选池；对池内每只票，记录代码、名称、池归属字段。

3. **叠加集合竞价异动（可选）**
   - 若用户关注"开盘前异动/隔夜承接"，调用 `scan_eltdx_auction(date=<目标日>, top_n=0, min_amount_yi=0.1, codes='', analyze=False)`。
   - 默认全市场扫描；已有候选池时把 codes 传入做交集收敛。
   - 输出热度榜 + 隔夜承接标记，与步骤 2 的池做代码级交集。

4. **板块资金流确认方向**
   - 实时确认：`sector_flow_realtime(board_type='concept', windows=1, with_curve=True)` 取当日累计净额。
   - 中期确认：`sector_flow_daily(board_type='industry', days=20)` 取 3/5/10/20 日累计与连续净流入天数。
   - 用 `sector_board(view='hot', limit=0)` 拿热门板块涨跌幅/涨停家数/领涨股作为归因佐证。
   - 用 `sector_members(mode='board_stocks', boards=<板块>, limit=...)` 把板块热度落到个股集合。

5. **个股层面客观因子过滤**
   - 批量取数：`get_kline(codes=<候选列表>, timeframe='1D', days=30, adj='qfq', kind='stock')`。
   - 或一次性六维分析：`stock_daily_analysis(codes=<候选列表>, days=120)`（技术面/多空/形态/图形/统计/筹码）。
   - 资金流：`stock_flow_daily(codes=<候选列表>, days=30)`；注意返回带 `as_of`/`stale` 字段，过期数据要剔除或降权。
   - 解禁避雷：`get_lockup_expiry(codes=<候选列表>, forward_days=90)`；未来 90 日有解禁且占比高的标的应显式标注风险。

6. **数值加工与归因**
   - 用 `python_calc(expression)` 做四则/幂/取整/取模与少量数学函数运算（如区间累计、Z-score、分位）。**不要**用它执行任意代码。
   - 用 `regex_test(pattern, text, flags='', max_matches=20)` 在文本结果里抽取字段/做格式校验。
   - 情报归因：`search_intel(scope='stock', codes=<候选>, name='', market='CNStock')` 补题材/政策归因；也可 `search_intel(scope='sector', ...)` 做板块级归因。

7. **输出与沉淀**
   - 输出候选清单：代码、名称、池来源、竞价异动标记、所属强势板块、资金流方向、解禁风险、客观因子数值。
   - 关键结论用 `remember(text)` 写入长期记忆；相似历史案例用 `recall(query=<关键词>, count=10)` 或 `search_knowledge(query, count=8, source='')` 召回对照。
   - 大段中间结果用 `read_artifact(path, ...)` 回读校验，避免凭记忆转述失真。

## 注意事项

- **参数类型**：`codes`/`boards`/`keyword` 一律字符串；批量场景用逗号分隔字符串传入，**不要**传 Python list/tuple。`get_index_quote` 的 codes 虽签名支持 Union[str, List[str]]，但本技能尽量避免使用该工具（近期胜率偏低）。
- **日期格式**：`screen_pool.day`、`scan_eltdx_auction.date`、`start_date/end_date` 用 `YYYY-MM-DD`；跨日回筛务必显式传参，不要依赖"今天"默认值。
- **数据时效**：`stock_flow_daily` 返回 `as_of`/`stale`；`market_flow_realtime` 是当日分时累计曲线，跨日失效；`get_realtime_quote` 带行情时间戳，三者混用时要先对齐时间基准。
- **批量上限**：`get_kline`/`stock_daily_analysis`/`stock_flow_daily`/`get_lockup_expiry` 支持批量但单次不宜过大（建议 ≤30 只），超过时分段调用并合并。
- **resolve_stock 模糊匹配**：同名/简称歧义时 limit=0 会返回多条，需人工或用 market 收窄；不要默认取第一条。
- **避免低胜率工具**：create_alert_job / get_index_quote / search_resources / search_stocks / stock_rank / watchlist 近期链路胜率偏低，能用 screen_pool + 客观因子组合替代的，一律替代；确需使用时在输出中标注"该环节置信度较低"。
- **不要写死选股规则**：均线阈值、换手区间、解禁占比红线等取舍规则由用户当次指定或由上层 planner 决定；本技能只提供客观事实（价格、资金流、解禁日历、形态），不内置买卖结论。
- **python_calc 边界**：仅安全表达式，禁止拼接可执行代码；复杂逻辑拆成多次调用。
- **MCP 工具谨慎**：mcp_call_tool / mcp_list_servers / mcp_list_tools 仅在需要外部 MCP 能力时使用，且需先 mcp_list_servers 确认 server 在 PATH 可用，再 mcp_list_tools 查 schema，避免盲调。
- **元工具不进白名单**：list_resources / search_resources / activate_tools / read_skill / run_skill / call_capability 等发现层与执行层元工具由运行时统一提供，技能正文可提及但不得写入 metadata.tools。
