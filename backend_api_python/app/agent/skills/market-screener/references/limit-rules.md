# 涨跌停规则（Phase 4 口径）

> 字段名以 Phase 4 事实快照为准：`facts.exec.limit_pct` / `limit_up` /
> `limit_up_price` / `limit_down_price` / `facts.exec.price`。

## 口径

- `limit_pct` 是**百分数**（如主板 10.0、创业板/科创板 19.8、北证 30.0），
  **不要再乘 100**
- `limit_up_price` = `price × (1 + limit_pct/100)`，`limit_down_price` 同理向下；
  两者都由 Phase 4 依据 `limit_pct` 现场复算，不是盘后快照
- `limit_up=true` 表示该票当日已封涨停（收盘价 = 涨停价）

## 涨停判定与「买不进」

- 当日封涨停的票，**收盘后按涨停价挂单通常买不到** ⇒ 不能作为当日买入标的，
  可作为**次日竞价候选**
- 距涨停价深度比裸涨跌幅更有决策意义：距跌停价很近 = 流动性稀薄，
  不是「有支撑的下跌」

## 板块与涨跌幅限制

- 主板（沪 60 / 深 00）：10%
- 创业板（30）、科创板（688）：20%
- 北交所（920 段 / 8 / 4 开头）：30%
- ST / *ST：按各自板块规则另算（可能 5%），**不要用主板百分比回退**
- 新股上市初期无涨跌幅限制：`limit_pct` 语义不同，
  **禁止套用上述百分比假设**

## 字段缺失时

- `limit_pct` 为 None（标的类别无法判定）⇒ 不推算涨停价，
  在 `unknowns` 里写明「涨跌停口径未知」，不要猜
- `price` 为 None ⇒ `limit_up_price` / `limit_down_price` 一律 None，
  维度 6 判「不可执行」
