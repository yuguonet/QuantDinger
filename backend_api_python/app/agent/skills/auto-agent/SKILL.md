---
name: auto-agent
description: 判断目标股票在指定价位附近是否适合短线建仓，评估T+1/T+3持有期胜率与风险，输出建仓/观望/放弃建议。当用户询问"某只股票跌到某价位能否建仓/买入/抄底"且给出持有周期时使用。
metadata:
  version: 0.2.0
  tags: 短线建仓评估,K线分析,筹码分布,资金流向,技术面综合,持有期胜率
  tools: get_realtime_quote, get_kline, stock_daily_analysis, get_fund_flow
---
<!-- auto-brewed 2026-12-10 from root_id=6488 chain=agent | 2026-12-12 契约同步至现役工具面（get_kline / stock_daily_analysis / get_fund_flow mode=daily） -->
# 股票短线建仓时机评估

## 使用场景

- 用户询问"目标股票跌到某价位附近能不能建仓/买入/抄底"，并指定短线持有周期（T+1/T+3/1W/1M）
- 需要综合技术面、筹码结构、资金流向给出客观的多空事实，辅助判断当前价位的风险收益比
- **不适用**：长线价值投资决策、需要预测未来涨跌的请求（本技能只提供历史统计与当前状态事实，不构成涨跌预测）、盘中实时交易指令输出

## 执行流程

### 步骤 1：获取目标股票实时行情

调用 `get_realtime_quote(codes="<目标代码>")`，返回统一三键信封，从 `data.<目标代码>` 取：

- `last`（当前价）、`changePercent`（涨跌幅）、`high`/`low`（当日高低点）、`limit_up`/`limit_down`（涨跌停价）、`previousClose`（前收）。
- **加工**：用现价与目标建仓价（如"跌到9.5附近"中的9.5）的距离、当日涨跌幅所处位置，判断现价是否已接近目标区。

### 步骤 2：获取日K线与趋势摘要

调用 `get_kline(codes="<目标代码>", timeframe="1D", days=30, adj="qfq")`：

- 明细从 `data.<目标代码>` 取（每根 `t/o/h/l/c/v`）；趋势/区间摘要**直接用** `summary.<目标代码>`：
  `ma5`/`ma10`/`ma20`（均线排列）、`high_20d`/`low_20d`（近20日高低点）、`vol_ratio`（量能比）——不要从明细逐行自己算。
- **加工**：用 `ma5/ma10/ma20` 判断短期趋势方向；把目标建仓价与 `low_20d`/`high_20d` 对比，判断该价位是否处于近期区间下沿、是否有技术支撑。

### 步骤 3：技术面 + 筹码（一次取数，六份同给）

调用 `stock_daily_analysis(codes="<目标代码>", days=120)`。该工具一次取数即返回六份分析（technical / bull_bear / pattern / chart / stats / chip），本次只需前两份：

- **技术面**：`data.<目标代码>.technical` → `score`（0-100）、`direction`、`confidence`、`signal`（含形态识别）、`boll`（布林带上下轨/带宽）、`calibrated`。综合分 50 附近中性，突破 60 偏多、跌破 40 偏空；`signal` 里的顶部/底部反转形态要与 `direction` 交叉验证。
- **筹码**：`data.<目标代码>.chip` → `avg_cost`（平均成本）、`profit_ratio`/`profit_ratio_pct`（获利盘比例）、`loss_ratio`/`loss_ratio_pct`（套牢盘比例）、`concentration_90_lower`/`concentration_90_upper`（90%筹码集中区间）、`support_prices`/`resistance_prices`（支撑/压力位）。
- **加工**：目标建仓价若落在筹码密集区下沿且套牢盘比例高 ⇒ 上方有抛压；获利盘比例低 ⇒ 多数持仓者亏损，割肉盘可能提供支撑。若 `bull_bear`/`pattern` 需要补充佐证，直接读同一次返回里的对应子结构，**不要再调取数工具**。

### 步骤 4：获取资金流向

调用 `get_fund_flow(codes="<目标代码>", mode="daily", days=20)`，从 `data.<目标代码>` 取：

- `recent_5d_main_net` / `recent_20d_main_net`（近5/20日净额）、`recent_5d_net_ratio` / `recent_20d_net_ratio`（区间净额÷成交额，跨票可比）、`main_net_streak` / `main_net_streak_dir`（连续净流入/流出天数与方向）；当日值取 `data.<目标代码>.data` 最后一行的 `main_net`。
- **口径**：返回带 `approx=true` 与 `main_net_semantics`——这是**价格方向近似值**（按涨跌方向分配成交额），不代表主力/机构账户净流入；结论中必须标注此局限。
- **加工**：若近 5 日/20 日净额方向相反（如 20 日净流入但 5 日转为净流出），提示可能是短期获利了结而非趋势反转。

### 步骤 5：综合研判并输出建议

将上述四步结果汇总，按以下维度组织输出：

1. **当前状态**：现价、涨跌幅、短期趋势（均线排列）、技术评分
2. **目标价位评估**：目标建仓价与筹码密集区/`low_20d` 支撑、`resistance_prices` 压力的关系
3. **资金面**：近 5/20 日净额方向与区间净额比（必须标注"价格方向近似、非真实主力分类"）
4. **风险提示**：技术形态信号、套牢盘比例、波动率（布林带带宽）
5. **结论**：给出"可建仓/观望等待/放弃"建议，附关键观察价位

## 注意事项

- **资金流向数据局限**：`get_fund_flow(mode="daily")` 的 `approx=true`，主力净额由涨跌方向分配成交额近似得出，非真实主力分类；small/mid/large/super 分级虽在逐日行里，但同属近似口径，不可表述为确定性事实。
- **技术评分非确定性**：`technical.score` 是多因子加权模型输出，50 分为中性区间；`confidence=high` 不代表方向确定。`calibrated=false` 表示未经校准，评分仅供参考。
- **筹码分布滞后性**：`chip` 基于近期成交分布计算，反映历史持仓成本结构，不代表未来筹码变动；大幅涨跌后筹码结构会快速变化。
- **K线为前复权**：`get_kline` 默认 `adj="qfq"`（前复权），与实时行情可能存在除权差异，对比时注意口径一致。
- **目标价位需用户明确**：若用户未指定目标建仓价，应先询问或从上下文推断（如"跌到9.5附近"中的9.5），不可自行假设。
- **不输出交易指令**：本技能输出的是客观事实汇总与风险收益分析，最终买卖决策由用户自行判断。