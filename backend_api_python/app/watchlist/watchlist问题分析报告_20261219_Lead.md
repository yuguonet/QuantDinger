# app/watchlist 代码问题分析报告（只读审计）

- 日期：2026-12-19
- 产出：产品发布团队 Lead（署名：`product-release-lead`）
- 审计对象：`backend_api_python/app/watchlist/**`（12 个 `.py` 共 3804 行 + `pred_weights.json` + `__init__.py`）
- 已读关联面（仅用于核对边界/链路，不替其背锅）：`migrations/qd_watchlist_label.sql`、`routes/market.py`、`routes/xuangu.py`、`services/indicator_review.py`、`market_cn/auto/store.py`、`market_cn/scheduler.py`、`market_cn/post_pipeline.py`、`market_cn/index.py`、`services/chip_service.py`、`services/kline.py`、`utils/trading_calendar.py`、`utils/db_postgres.py`、`utils/db_market.py`、`agent/tools/finance/watchlist_tools.py`、`agent/chain/frozen_predict/*`、`scripts/refit_horizon.py`
- 方法（全部只读，未改任何生产代码、未执行 git、未跑真实 DB/模型/网络）：
  1. 逐文件读码 + 行号取证；
  2. 调用方 grep（含全仓 `app/`、`tests/`、`scripts/`）；
  3. AST 导入图（顶层 vs 延迟导入）；
  4. `.venv` 下 pyflakes 4.x 静态检查 + `compileall`；
  5. 落盘文件实测：`pred_weights.json` 顶层键、`data/market_cn_cache/index/000001_1d.json` 末根日期。
- 与前序审计的关系：仓库已有 `docs/watchlist_预测链路问题清单_20261216.md`（外部审计，未改码）。本报告独立复核后：该清单的 **P0-a（horizon 键被抹）、P0-c（回退静默）、P1-a（MS 三处断裂）、P2-a（并列口径）、P2-c（pooled 注释）等在当前工作区仍成立**；P0-b（陈旧指数缓存）现状已变化（calibrate 会拒用陈旧缓存并回落 `get_index_daily_kline`，但直接读取陈旧磁盘缓存的代码仍在，见 M2）。本文其余条目（store 事务、训练/服役口径、跨市场、越界、冗余、死码等）为本次新增发现。

---

## 0. 摘要（先看结论）

1. **最危险的不是算法分，而是「落库事务」**：`store.upsert_system` 在批内单票失败时调用 `db.rollback()`，会把**同一事务里此前已成功的票全部回滚**，但返回值仍按尝试数累加 `ok`（`store.py:115-143`）。这直接违反它自己声明的「单票失败不阻断整批（方案 §4.3）」，并让 job 日志的 `written` 虚高。
2. **权重文件是全包最脆弱的状态**：`apply_weights` 与 `run_auto_calibrate` 巡检都以整份 JSON 覆写落盘（`calibrate.py:98-111`、`899-904`），会**静默抹掉 `horizon_N` / `horizon_N_fit_window` / `last_detect_date`**；实测当前 `pred_weights.json` 顶层键只有 11 个，**没有任何 `horizon_*`**，`last_detect_date` 仅因最近一次巡检未触发重标才幸存。重标一旦成功，周级节流标记也会一起丢。
3. **预测侧存在全局可变状态 + 静默降级**：`predict_next_day(horizon≠1)` 临时改写模块级权重全局变量，**还原不在 `finally`**、无锁（`predict.py:445-480`）；`horizon_N` 缺失时无任何告警地回退 T+1 系数，却仍返回 `"horizon": 3/5`（与 20261216 清单 P0-a/P0-c 一致，复核仍未修）。
4. **训练与服务两套口径不一致**：`build_samples` 训练时对 `stock_raw_features(..., None)` / `zhuang_signal(..., None, ...)` 传 `chip_core=None`（`calibrate.py:221,224`），而线上 `system_label` 传真实 `chip_core`（`compute.py:253,264`）。`Z:score` 的成分权重随 chip 有无而变，模型学到的与线上算的不是同一个量。
5. **情绪特征（MS）当前是死链路且带一个性能坑**：`_payload_from_raw` 丢弃 `MS:`、`market_raw_features` 不产出 zr/br/dr、`_load_market_sentiment` 的 `_SENTIMENT = out` 写在 `except` 块里（`calibrate.py:142-145`），成功路径永不缓存 → 每次重标重扫 400×3 = 1200 次 `query_pool`。
6. **越界声明与实际不一致**：`__init__.py` 宣称「只依赖 services/utils/data_sources，有 AST 闭包断言」，但 `predict.load_market_klines` 延迟 import `app.market_cn.index`（`predict.py:145`），`calibrate` 直接读磁盘文件 `data/market_cn_cache/index/000001_1d.json`（`calibrate.py:623,632`）。仓内也**找不到**所宣称的 AST 闭包断言；仅 `qd_smoke.py:2675-2688` 有子串级、只查 agent chain 的局部守卫。
7. **口径 bug 实锤**：`s_dd20`「20 日最大回撤」把 `peak` 初始化为**整窗最高价**（`predict.py:269-275`），结果算的是「全窗最大振幅/最高价」而非最大回撤，且与 `s_range60` 近似共线；`zhuang_signal` 文档写「前 60 日均量」实际取 `vols[-60:-20]` 共 40 根（`predict.py:368-370`）。
8. **结构/冗余**：`GRADE_BY_SOURCE`、`store.delete_labels_for_symbols`、`ensure_queue.shutdown`、`entries.upsert_entry` 在仓内零调用；`system_label` 返回的机器可读 `pred` 被 `store._upsert` 静默丢弃；`compute.extract_features` 与 `predict.stock_raw_features` 对同一票重复算一遍量价/量比/振幅；`app/agent/chain/frozen_predict/` 已复制一份 predict/model/weights，双副本代码哈希已不同，而 calibrate 只写 watchlist 那份权重。

---

## 1. 严重度清单

| 编号 | 严重度 | 类别 | 位置（证据） | 一句话 |
|---|---|---|---|---|
| H1 | 高 | 事务/计数 | `store.py:115-143`（`db.rollback()` 在 138 行） | 单票失败回滚整批已写行，`ok` 仍计入，`written` 失真 |
| H2 | 高 | 并发/状态 | `predict.py:445-480`、`489` | T+N 临时改全局权重无 try/finally 无锁；缺 `horizon_N` 静默回退但标签仍写 3/5 |
| H3 | 高 | 丢数据/状态 | `calibrate.py:98-111`、`899-904`；`pred_weights.json` 实测无 `horizon_*` | 整份 JSON 覆写抹掉 `horizon_N`/`last_detect_date`；巡检用陈旧快照写回 |
| H4 | 高 | 链路/性能 | `calibrate.py:122-145`、`163-169`、`512-534`；`predict.py:101-134` | `MS:` 情绪特征三处断裂（落盘丢/线上无/训练零方差）+ `_SENTIMENT` 缓存写进 except，每次重标 1200 次查询 |
| H5 | 中高 | 口径/训练服务偏 | `calibrate.py:221,224` vs `compute.py:253,264` | 训练 `chip_core=None`、线上带 chip：`zhuang` 分与 `s_profit` 口径不一致 |
| M1 | 中 | 逻辑/跨市场 | `api.py:210-211`、`compute.py:259-262`、`predict.py:142-174` | HKStock 用上证指数 000001 做 beta/大盘特征与「大盘基础分」 |
| M2 | 中 | 数据新鲜度/越界 | `calibrate.py:615-666`；实测 `000001_1d.json` 末根 2026-10-13 | 直读磁盘旧缓存（落后 67 天），与「同 hub.index_daily 一份缓存」声明脱节；陈旧时仅 warning 后弃用 |
| M3 | 中 | 越界/分层 | `predict.py:145`（`from app.market_cn.index import ...`） | 违反「只依赖 services/utils/data_sources」自述；绕开 services 取数口 |
| M4 | 中 | 逻辑 | `predict.py:266-275` | `s_dd20` 初始化 peak=窗口最高价，最大回撤算成振幅 |
| M5 | 中 | 统计口径 | `job.py:24-71`；`store.py:201-221,224-241` | 接管统计：`higher` 无 asof 过滤、`expired` 未排除 system、`higher_expired` 按行而 `higher_active` 按票 |
| M6 | 中 | 输入校验 | `api.py:249-287`；`model.py:161-175` | `trade_date` 未校验格式；`facts_asof=now` 与 trade_date 语义混用；`validate_payload(source=)` 形参未参与校验 |
| M7 | 中 | 接口契约 | `entries.py:152-197` vs `agent/tools/finance/watchlist_tools.py:110-140` | `entries.upsert_entry` 零调用（工具 add 自己写 SQL）；docstring 关于 indicator_review 死码/列不符失实 |
| M8 | 中 | 越界防护 | `entries.py:85-92` | `validate_group` 不拦保留组名，agent 可写入「自动策略组/默认自选」 |
| M9 | 中低 | 降级可观测 | `predict.py:459-462,485-495`；`compute.py:280-284` | 大盘数据缺失 → `market.p_up=0.5` 静默展示「大盘基础分 50」，无告警日志 |
| S1 | 结构 | 死码/冗余 | 见 §4.1 | `GRADE_BY_SOURCE`、`delete_labels_for_symbols`、`shutdown`、`upsert_entry`、`pred` 输出被丢、重复特征计算 |
| S2 | 结构 | 守卫缺失/自述失真 | `__init__.py:8-9`、`store.py:5`、`entries.py:11-12` | 自称的 AST 闭包断言 / grep 闸门在仓内不存在；`__all__` 5 个符号 vs 文档「3 个符号」 |
| S3 | 结构 | 文档漂移 | `model.py:2` vs `435`；`model.py:183-186`；`compute.py:234,293`；`model.py:358,438` vs `:559`；`predict.py:351` vs `368` | 「零 I/O」实为导入即读盘；v2/v3/v4 注释混杂；exp_ret 公式/系数注释三处不一致；60 日 vs 40 日 |
| L1 | 低 | 静态卫生 | pyflakes：`api.py:167`、`ensure_queue.py:19`、`predict.py:29,198` | 未使用 import/local |

---

## 2. 缺陷与逻辑问题（逐条证据）

### H1 `store.upsert_system`：行级 `rollback()` 会回滚整批，计数却继续累加

- 位置：`store.py:115-143`。当前实现：

```python
with get_db_connection() as db:
    cur = db.cursor()
    for it in batch:
        try:
            _upsert(cur, ...)
            ok += 1
        except Exception as e:      # 单票不阻断整批
            db.rollback()
            logger.warning(...)
    db.commit()
```

- `get_db_connection` 即 `get_pg_connection`：**每个 `with` 块一个事务**，psycopg2 `autocommit=False`（`utils/db_postgres.py:622-627`）。第 k 行失败时 `db.rollback()` 撤销的是**第 1..k-1 行尚未 commit 的写入**；第 k 行之后继续 execute 开启新事务并最终 commit。
- 后果两层：
  1. 前面成功的票静默丢失（与 docstring「单票失败不阻断整批（方案 §4.3）」相反）；
  2. `ok` 已在失败前累加，函数返回值与实际入库行数不符 → `api.write_system_facts` 的 `stats["written"]`、`job` 日志、`ensure_queue` 日志全被污染（可观测性失真）。
- 项目内已有正确范式：`evaluator.update_weights` 用 SAVEPOINT 做逐层隔离（见 `docs` 与既有实现）。修法：循环内 `SAVEPOINT` / `ROLLBACK TO SAVEPOINT`（或逐票独立事务 / `execute_values` 整批失败重试），`ok` 只在提交成功后计数；补一条「第 2 行失败不影响第 1 行」的回归用例。

### H2 `predict_next_day`：T+N 系数改写模块全局且无 try/finally、无锁

- 位置：`predict.py:443-480`。
  - `horizon != 1` 时 `_model.load_pred_weights(_hw)` 改写 `model.PRED_BIAS / MARKET_LOGIT_W / STOCK_LOGIT_W / PRED_EXTRA_W`（`model.py:407-431`）；
  - 还原 `_model.load_pred_weights(None)`（重新读盘）在预测段**之后**，不在 `finally`：若 `market_raw_features / stock_raw_features / beta_regime / zhuang_signal / model.predict_from_features` 任一抛异常，全局系数永久停留在 horizon_N 版本；
  - 同进程并发调用（例如背景 `ensure_queue` 线程与请求线程）互相踩全局变量；
  - `horizon_N` 键不存在时**静默**沿用当前 T+1 系数，但返回值 `"horizon": max(1,int(horizon))`（`predict.py:489`）。
- 实测佐证：`app/watchlist/pred_weights.json` 顶层键为 `applied_at, apply_reason, fitted_at, last_detect_date, market_logit_w, pred_bias, pred_extra_w, report, report_old, score_version, stock_logit_w`——**无 `horizon_3` / `horizon_5`**，即当前 3/5 请求全部是「T+1 数字 + horizon=3/5 标签」。
- 与既有清单关系：`docs/watchlist_预测链路问题清单_20261216.md §1/§3(P0-a/P0-c)` 已指出，当前码复核仍未修；该清单给出的拍板修法（镜像键恒存在、统一写盘入口、回退补 warning）可直接沿用。
- 附注：同型缺陷已在 `app/agent/chain/frozen_predict/predict.py` 复制一份（哈希与 watchlist 版不同），修的时候不要只修一处。

### H3 权重文件写入冲突：整份覆写抹键 + 陈旧快照写回

- `calibrate.apply_weights`（`98-111`）：`payload = dict(payload)` → `WEIGHTS_PATH.write_text(json.dumps(payload...))`。`payload` 来自 `_payload_from_raw` + `recalibrate` 追加的 report/fit_window 键，**不含** `horizon_N`、`horizon_N_fit_window`、`last_detect_date`、旧 `report_old`。→ 每次 T+1 自动重标成功即抹掉这些键（P0-a 的写入侧根因）。
- `run_auto_calibrate`（`880-904`）：`meta = load_weights_file() or {}` 是入口快照；`last_detect_date` 写回用的是这份陈旧 `meta`；且写在 `recalibrate()` 之前（899-904 在 906 之前），随后 `recalibrate` → `apply_weights` 又用无 `last_detect_date` 的 payload 覆写 → **重标成功后周级节流标记丢失**，次日会立刻再次进入 `detect_decay`（重扫全量样本）。
- 非原子写：直接 `write_text`，崩溃/并发截断会留下坏 JSON；`load_pred_weights` 对坏 JSON 的处理是返回 False 保留默认常量（可兜底但不告警，默认系数与文件系数差异无日志）。
- 修法：收敛到唯一 `_save_weights(payload_patch)`：先现读磁盘 → merge → 原子写（tmp+fsync+os.replace）→ 热加载；`apply_weights` 保留既有 `horizon_*`、`*_fit_window`、`last_detect_date`；巡检写回同样走 merge；与 `scripts/refit_horizon.py:51-57` 的 read-modify-write 保持一致。

### H4 情绪特征 `MS:` 三处断裂 + `_load_market_sentiment` 缓存失效

- 落盘丢弃：`_features_row` 产出 `MS:zr / MS:br / MS:dr`（`163-169`），`_payload_from_raw`（`512-534`）只映射 `M:`/`S:`/`R:inv`/`R:indep`/`Z:score`，`MS:` 系数无去处；
- 线上无特征：`predict.market_raw_features`（`101-134`）只产出五个 `m_*`，没有 `zr/br/dr`；即使权重里有 `MS:`，`predict_from_features` 也只遍历 `market_feats.get(k)`，线上永远不消费；
- 训练无方差：`_load_market_sentiment` 返回所有最近 400 个日历日，含大量 — 以及未落库日 — `0.0`；训练窗内若三池数据只从 2026-10-12 起，则训练列恒 0、系数≈0（当前对数字「无害」，但数据一补齐立刻变成「拟合非 0 → 落盘丢」的真错）；
- **缓存 bug（`142-145`）**：

```python
except Exception:
    pass
    _SENTIMENT = out
return out
```

  `_SENTIMENT` 只在异常路径赋值；正常路径每次调用重新循环 400 天 × 3 kind = **1200 次 `query_pool`**（每次还带 `ensure_table` + 取连接 + SELECT），且 `except: pass` 把所有失败吞成「全 0 情绪」——「数据缺」与「数据源坏了」不可区分。
- 修法：二选一并做完整（不能只修一头）——(a) 在情绪数据覆盖训练窗之前整链删除 `MS:`（最简）；(b) 三处齐补：数据源覆盖校验 + `_payload_from_raw` 认 `MS:` + `market_raw_features` 产出并线上消费；同时缓存挪到 `try` 外（或用成功标志缓存），异常走 logger.warning 并让上层决定「剔除该特征」而非填 0。

### H5 训练/服役特征口径不一致（chip 有无）

- 训练：`calibrate.build_samples` `stock_raw_features(hist, None)`、`zhuang_signal(hist, None, m_hist)`（`221,224`）——`s_profit` 恒缺失、`zhuang_score` 只用 `vol_bulge / hold_vs_mkt`（+ `chip_focus / profit_jump` 恒 None）并以剩余权重再归一；
- 服役：`compute.system_label` `compute_chip_core(...)` 后 `predict_next_day(klines, market_klines or [], chip_core)`（`253,264`）——`zhuang_score` 多两个分项、权重分布与训练不同；`s_profit` 有值。若未来标定把 `s_profit` 或 chip 项拟合进权重，训练端永远学不到，服役端也无法配套。
- 结果：`Z:score` 这一进 logit 的连续特征在训练/线上是两个分布（`PRED_EXTRA_W["zhuang"]` 的贡献不可比）；属于「能跑但口径不诚实」类。
- 修法：要么训练端也构造 `chip_core`（成本高，可采样缓存），要么把 `zhuang_score` 中依赖 chip 的分项在训练/服役两端都禁用并重标；至少要在 `build_samples` 显式注释并加一致性守卫。

### M1 HKStock 误用上证指数做市场基准

- `api.write_system_facts`（`211`）对所有自选对无条件 `load_market_klines(120)`（固定 `000001`），随后逐票 `system_label(..., market_klines=market_klines)`；
- `predict.load_market_klines`（`142-174`）只取 `get_index_daily_kline("000001")`；
- `compute.system_label` 的回落分支（`260-261`）只对 `market == "CNStock"` 自动加载，HK 依赖调用方传入 —— 但 `api` 传的是上证；
- 后果：HKStock 的 beta、corr、regime、`m_*` 全基于上证指数，`extras` 还会展示「大盘相关 follow/β=...」，属**看似有据的错误口径**。`SUPPORTED_MARKETS` 同时包含 HKStock（`model.py:69`）。
- 修法：按市场取基准指数（HK→恒生等，或明确 HK 独立分支 `market_klines=[]` 并在展示端标「无基准」），在 `model` 里登记市场→指数映射；至少不要把 CN 指数喂给 HK。

### M2 陈旧指数缓存与「同 hub 一份缓存」声明失实

- `calibrate._INDEX_CACHE_DIR = <backend>/data/market_cn_cache/index`（`623`），`_load_local_index_bars` 直接读 `000001_1d.json`（`632-666`），末根 > `LOCAL_STALE_DAYS=7` 时 warning 后 `return []` 交 `load_market_klines` 兜底（`659-666`）；
- 实测文件：`000001_1d.json` mtime `2026-10-13 10:30:03`、`bars=816`、末根日期 **2026-10-13**（今天 2026-12-19，落后 67 天）；`000300_1d.json` 更早（2026-09-24）。
- 声明称「与 `hub.index_daily` 同一份磁盘缓存」（`615-616`）：`hub.index_daily`（`auto/core/data/hub.py:563-595`）确实读写该文件，但**只有被调用时才刷新**，且 `hub` 属 `market_cn.auto`（本包纪律禁止反向依赖）；`get_index_daily_kline` 现走 `kline_index_5m` 本地聚合（`market_cn/index.py:133-172`），不再写这份文件。=> 这条「本地优先」路径实质在吃一份与生产主路脱钩的历史残档，只会触发 warning 后回落，属于**冗余 + 误导**。
- 修法：删除 `_load_local_index_bars` 直读缓存分支，统一走已允许的取数口（或按之前问题清单的拍板：经用户授权后改走 `hub.index_daily` 并在权限表登记该处例外）。

### M3 分层越界：`predict.load_market_klines` 直连 `app.market_cn.index`

- `__init__.py:7-9` 明确「只依赖 `services/` / `utils/` / `data_sources/`」；实际 `predict.py:145` 延迟 `from app.market_cn.index import get_index_daily_kline`，`calibrate.py:587` 经 `predict.load_market_klines` 间接使用。
- 说明：`market_cn.index` 不属于 `market_cn.auto`，因此 `qd_smoke` 的 R2 字符串守卫（只匹配 `app.agent.chain|from chain...`，`qd_smoke.py:2675-2688`）查不出；但它仍是与「只依赖 services/utils/data_sources」自述不符的相邻层依赖，且绕开了 `compute.py:12` 自己写的「取数口只有 `services/kline`」。
- 修法：把指数日线取数封装到 `services/`（或既有 `data_sources` 通道）再由 watchlist 调用；同步修正文档禁令范围（到底是禁 `market_cn.auto` 还是禁整个 `market_cn`，需拍板后写清）。

### M4 `s_dd20`「最大回撤」算法错误

- 位置：`predict.py:266-275`：

```python
w_hi20 = max(highs[-20:])
peak = w_hi20
dd = 0.0
for i in range(20):
    peak = max(peak, highs[-20 + i])
    dd = max(dd, (peak - lows[-20 + i]) / peak if peak > 0 else 0.0)
s_dd20 = -dd
```

- `peak` 起始即整窗最高价，循环里一直是全局最高 → `dd` 实际是 `(窗口最高 high - 窗口最低 low) / 窗口最高 high`，即**振幅**而非最大回撤；峰前的低点也被算成回撤（「未来峰」相对低点），与 `s_range60 = (hi60-lo60)/close` 近乎共线。
- 修法：`peak` 从 `highs[-20]` 起步（只回看前缀），或直接用标准 `min over t of (1 - close/low? ...)`；该特征目前未进 `pred_weights.json` 的 `stock_logit_w`（当前 v4 只有 8 个旧特征），但 T+N 重标会把它纳入，先修再标。

### M5 `takeover_report` 口径不齐

- `job.takeover_report`（`24-71`）：
  - `higher = store.fetch_higher_grade_latest()`（`27`）不接收 `asof`，SQL（`store.py:229-235`）只按 `expires_at > now` 过滤、**无 `trade_date <= asof`**；`expired = store.fetch_expired_by_grade(asof)`（`28`）却按 `trade_date <= asof` + `expires_at <= now`。传历史 `asof` 时两边时间口径不一致；
  - `fetch_expired_by_grade`（`store.py:209-215`）**没有排除 `source = 'system'`**，而 `fetch_higher_grade_latest` 有 `source <> 'system'`；理论上 system 行若带过期时间会被计入「高级标签失效」告警（当前 system 不写 expires_at，属潜伏）；
  - `higher` 是 `DISTINCT ON (market, symbol)` 每票一行 → `higher_active` 按**票**计；`expired` 不做去重 → 同一票若 auto/agent 都过期会产出 2 条 → `higher_expired` 按**行**计；两列混用单位；
  - `fetch_higher_grade_latest` 的排序 `grade DESC, created_at DESC` 未带 `trade_date DESC`（`store.py:234`），若存在乱序补写（backdate 插入）会选错行；与 `fetch_candidates` 的 `trade_date DESC, created_at DESC` 不一致。
- 修法：`higher`/`expired` 都加 `(source <> 'system') AND trade_date <= asof`；`expired` 也按 `(market,symbol)` 取最高/去重；统一单位和 `trade_date` 排序键。

### M6 `submit` 输入校验与语义缺口

- `api.submit`（`249-287`）：
  - `trade_date` 可为任意字符串：`ttl_days is None` 时不校验直接入库；`ttl_days` 非空时若 `tdate` 格式非法且未来日期表非空，`next_trading_day` 只做字符串比较不会抛错（`trading_calendar.py:357-361`），可静默算出错误到期日；建议统一 `datetime.strptime(tdate, "%Y-%m-%d")` 预校验；
  - `facts_asof=datetime.now()`（`286`）而表注释称 `facts_asof` 为「所依据 bar 的日期」（migration 第 34 行）；跨日调用（例如次日晨补提交 trade_date=T）会把「依据日」记成 now；
  - `model.validate_payload(payload, source=source)` 的 `source` 形参未参与任何校验（`model.py:161-175`）——死参，易让人误以为有 per-source 校验；
  - `validate_extras` 不校验 table rows 的单元格可否 JSON 序列化；不可序列化对象在 `store._upsert` 的 `json.dumps` 才抛错（auto 侧已捕获记 warning，可预期性差）。
- 影响偏低，但 API 是「唯一写通道」，边界校验应集中且显式。

### M7 `entries.py` 与真实写路径脱节 + docstring 两条失实

- 实测 grep：`entries.upsert_entry`（`152-197`）全仓**零调用**；`agent/tools/finance/watchlist_tools.py` 的 add 模式直接内联 `INSERT INTO qd_watchlist ... ON CONFLICT ...`（`110-140`），与工具 docstring「全部转调 `app.watchlist.entries`，工具层不重复实现校验与 SQL」（`5`）相矛盾，也绕过了 `entries.resolve_cn_target` 的名称/代码规范化（工具只按 `basicinfo_db.get_stock(code)` 补名）。
- `entries.py` docstring（`24-26`）把 `routes/xuangu.py:324` 与 `services/indicator_review.py:701` 并列为「INSERT 列名（industry/concept/new_price/change_rate）与现表结构不符，疑似历史遗留死代码」：
  - `xuangu.py:324` 确实引用现表不存在的列（`init.sql:424-436` 无 industry/concept/new_price/change_rate），其 `ON CONFLICT (user_id, market, symbol)` 也不匹配现行 4 列唯一约束——该端点确属坏/死；
  - 但 `services/indicator_review.py:700-706` 实际只插 `(user_id, market, symbol, name)`，`ON CONFLICT (user_id, market, symbol, group_name)` 与现约束匹配，且 **`_add_to_watchlist` 被 `:1202` 活跃调用**（回测通过自动加自选）。把它写成「列名不符/疑似死代码」是事实错误，会误导后续清理。
- 修法：`watchlist_tools.py` add 改调 `entries.upsert_entry`（或反过来把 `upsert_entry` 删掉并在 docstring 承认工具层自写）；修正 entries docstring 的两处归类（把 indicator_review 标为活跃同类写点、xuangu 标为坏的旧写点）。

### M8 `validate_group` 不拦保留组名（与 HTTP 路由不对称）

- `entries.validate_group`（`85-92`）只做非空/50 长度校验；
- `routes/market.py` 对 `默认自选`/`自动策略组` 在 rename-group（`457-464`）与 remove-group（`501-504`）做了保护，但 agent 工具可传 `group_name="自动策略组"` → `watchlist_tools` 调 `validate_group` 后写入/删除该组行（remove 模式会删 user_id=1 的自动策略组行！）。`watchlist_tools.remove` 走 `entries.remove_entry(group_name=group)`，不查保留名。
- 修法：把保留组名集合（`DEFAULT_GROUP`、`"自动策略组"`、`AGENT_GROUP` 的写入规则）收敛到 `entries` 校验里，add/remove 拒绝非本工具可管理的组；或明确 agent 只允许写 `AGENT_GROUP` 并在 docstring 固化。

### M9 大盘数据缺失的静默降级

- `predict.load_market_klines` 异常/空 → `[]`（`172-174`）；`predict_next_day` 用 `mfeats={}`、`mres={"p_up":0.5,...}`（`460-461`），返回 `"market": {"p_up": 0.5, ...}`；`compute.system_label` extras 展示「大盘基础分 50」「大盘相关 unknown/β=None」（`280-281`）。
- 实际模型此时没有市场项贡献但仍带 `PRED_BIAS`（含市场偏移），展示的「50」与真实 logit 不一致；且无任何 warning（只有加载异常才 warning；空列表不告警）。
- 修法：空市场数据时显式标记 `market.degraded=True`/展示「—」并 `logger.warning`；`PRED_BIAS` 的语义若要「无市场时 neutral」需单独口径，不要用 50 冒充。

---

## 3. 越界与反向关联

### 3.1 允许面 vs 实际 import（AST 实测）

- 顶层 import（全部在 `app` 内）：
  - `api.py` → `app.utils(trading_calendar/logger)`, `app.watchlist*`（符合）
  - `compute.py` → `app.services.chip_service`, `app.utils.indicators/logger`, `app.watchlist*`（符合）
  - `entries.py` → `app.utils.db/logger`, `app.watchlist*`（符合）
  - `render.py` → `app.utils.trading_calendar`, `app.watchlist*`（符合）
  - `store.py` → `app.utils.db/logger`（符合）
  - `overlay.py` → `app.utils.logger`（符合）
  - `calibrate.py` → `app.utils.logger`, `app.watchlist*`（顶层符合）
  - `predict.py` → `app.utils.logger`, `app.watchlist*`（顶层符合）
- 延迟 import（app 内）：
  - `api.py` → `app.services.kline`（符合）、`app.watchlist.{compute,predict,overlay}`（符合）
  - `calibrate.py` → `app.data_sources.limit_pool_local`（data_sources 符合）、`app.services.kline`、`app.utils.db_market`（符合）、`app.watchlist*`
  - `overlay.py` → `app.data_sources` / `app.data_sources.cn_stock`（符合）
  - **`predict.py` → `app.market_cn.index`（越过自述边界，见 M3）**
  - `entries.py` → `app.data.market_symbols_seed`、`app.services.symbol_name`、`app.utils.basicinfo_db`（services/utils；`app.data` 属基座数据，可接受但不在自述白名单字面内，建议把 `data/` 补进声明）
- 反向依赖（agent → watchlist）：仅 `app/agent/tools/finance/watchlist_tools.py`（CRUD 允许）与 `app/agent/scripts/qd_smoke.py`（只读守卫）；`context_blocks.py:55` 仅为 docstring 提及，无 import。`app/agent/chain/frozen_predict/` 已复制 predict/model，与 watchlist 不再互相 import。
- 上层写通道：`app/market_cn/auto/store.py:1285` 经 `submit("auto", ...)` 写入（文档允许的唯一跨层边）；`market_cn/post_pipeline.py:131` 与 `market_cn/scheduler.py:739` 调 `job.run_daily`（两个挂点，见 §4.2）。
- 未发现 watchlist 反向 import `app.agent.*` 或 `app.market_cn.auto.*`（与条目声明一致）；但 **`app.market_cn.index` 是声明外的相邻依赖**。

### 3.2 自述守卫 / 不变量在仓内无落地

- `__init__.py:8-9` 宣称「有 AST 闭包断言」：全仓未找到针对 watchlist 的 AST 闭包测试；`tests/` 里仅 `test_v6_app_dir_syspath.py:51` 把 `"watchlist"` 列入目录名单，没有任何导入断言。实际只有 `qd_smoke.test_40` ④ 用**子串匹配**检查 watchlist `*.py` 是否含 `app.agent.chain|from chain import|import chain|from chain.|app.agent.utils`（`qd_smoke.py:2677-2688`），不覆盖 `from app.agent import` 一般形式、不覆盖 `app.market_cn.auto`。
- `store.py:5` 宣称「字符串 `qd_watchlist_label` 只允许出现在本文件（grep 闸门）」：全仓 grep 未找到实现该闸门的测试/脚本；且 `entries.py:11-12` 的 docstring 本身就包含字面量 `qd_watchlist_label`（以及 `store.py` 自己的多处 docstring），若闸门是纯 grep 会自伤，说明该声明要么不存在、要么口径未落地。
- 建议：二选一——把守卫真正补成测试（AST 检查 watchlist 对外 import 白名单；ignore docstring 的 SQL 字面量检查），或把 docstring 的「有断言/有闸门」改成「设计约束（未自动化）」，避免审计时误以为已有护栏。

### 3.3 目录外关联但会反噬本包契约的两点（需拍板，不在本包内改）

1. `qd_watchlist` 实际至少有 6 处写点（`routes/market.py` 4 端、`routes/xuangu.py`、`services/indicator_review.py`、`services/user_service.py`、`agent/tools/finance/watchlist_tools.py`、`market_cn/auto/store.py` 投影）。`entries.py` 自述「两套写者并存是已知状态」没有覆盖 `user_service.py:45` 与 `watchlist_tools.py` 直写；其中 `xuangu` 写点因列/约束不符实际坏掉，`watchlist_tools` 绕过 `entries.upsert_entry`。
2. `qd_watchlist_label` 表无外键，孤儿清理全靠 `store.delete_orphan_labels()`：`auto` 侧的 `sync_watchlist_group`（`auto/store.py:1054-1152`）删除策略组行后并不清孤儿（只在当日 `run_daily` 或 HTTP remove 后清），如果当日 job 失败，孤儿标签会存活到下次成功 job；这符合「兜底」设计，但应把「auto 删行 → 标签孤儿窗口」写进退场/告警口径。

---

## 4. 结构 / 流程 / 冗余

### 4.1 死代码与无消费者输出（grep 实证）

| 符号 | 位置 | 实证 | 处置建议 |
|---|---|---|---|
| `GRADE_BY_SOURCE` | `model.py:34` | 全仓仅定义（`frozen_predict/model.py` 也有一份） | 删或注明仅供外部调试 |
| `store.delete_labels_for_symbols` | `store.py:258-276` | 全仓零调用（自己 docstring 还警告「调用方须自行保证多用户安全」） | 删；保留 `delete_orphan_labels` 唯一清理口 |
| `ensure_queue.shutdown` | `ensure_queue.py:97-102` | 全仓零调用，无 atexit | 接 atexit 或删；若保留应清 `_worker` 引用 |
| `entries.upsert_entry` | `entries.py:152-197` | 全仓零调用（工具 add 自写 SQL，见 M7） | 收口工具调用它，或删 |
| `system_label` 的 `pred` 返回 | `compute.py:298` | `api.write_system_facts` 把它 spread 进 batch（`226`），但 `store._upsert`（`106-112`）只取固定字段，`pred` 被静默丢弃 | 要么落列/落 extras（当前只有摘要），要么删掉该键并改注释「机器可读全量」 |
| `model.validate_payload(source=)` | `model.py:161` | `api.py:270` 传入，函数体未用 | 删参或落实 per-source 校验 |
| `predict.stock_raw_features` 的 `ma60` | `predict.py:198` | pyflakes 报 assigned-never-used；`s_trend` 未用 ma60 | 删计算（同时说明 s_trend 只用 ma20/ma5） |
| `api._pick` 的 `timedelta` | `api.py:167` | 未用 | 删 |
| `ensure_queue` 的 `Sequence` | `ensure_queue.py:19` | 未用 | 删 |
| `predict` 的 `Tuple` | `predict.py:29` | 未用 | 删 |

### 4.2 链路/流程层面的冗余与并发面

- **读路径重复查关系**：`routes/market.py:323-324` 已取 `rows`，`attach_labels`（`api.py:129-130`）又调 `get_labels(user_id)`，后者再次 `store.list_user_rows` + `fetch_candidates`；`/watchlist/get` 是前端**轮询**接口（`api.py:122-127` 自己写明），每次多一轮 DB 查询。可让 `attach_labels` 接收预取的 relations（或内部走轻量 `get_labels_for_rows`）。
- **同票双算特征**：`system_label` 先 `predict_next_day`（`stock_raw_features` + `beta_regime` + `zhuang_signal` 各算一遍量比/振幅/收益），再 `extract_features`（再算 MACD/RSI/ROC/量比/60 根布林带宽循环/振幅），每票两套重叠计算。`bw_pct` 的 60 次 `calc_bollinger_bw(closes[:k+1])` 还是 O(60×20×bar) 的滑动窗口重算，全量自选（几百票）下是明显 CPU 成本。这不影响正确性，但属于明显可合并/缓存的热点。
- **支撑/压力位口径两处实现**：`compute.extract_features`（`100-111`）自己 `sorted(peaks...)` 取最近支撑/压力去算 P2/P3，`compute.build_levels`（`202-226`）又调用 `chip_service.split_levels`；当前两者结果恰好一致（都是价格排序取最近），但 `build_levels` 的 docstring 明写「禁止在 label 侧复制取近端位判定」——P2/P3 这段就是复制。应直接复用 `split_levels` 的结果算 P2/P3。
- **`run_daily` 两个挂点**：`market_cn/scheduler.py:739`（盘后批次最后）与 `market_cn/post_pipeline.py:131`（流水线 `_step_sector`）。`run_daily` 自身无「今日已跑」幂等标记（依赖调用方的 once_per_day / 完成标记）。若两条调度路径同日均活，会重复执行全量 `write_system_facts`（upsert 幂等但重算昂贵）；且 `run_daily` 内 `delete_orphan_labels`/`delete_expired_labels` 每次都会跑。建议在 `run_daily` 内加基于 `qd_scheduler_done` 或轻量日期标记的幂等守卫，或在文档/代码里明确只允许一条挂点。
- **`ensure_queue` 单队列无上限**：`_q` 是无界 `queue.Queue`；批量入自选 500 只会推 500 个任务，消费批 `_MAX_BATCH=80` 且每票串行取 K（秒级/票）→ 若持续入队，队列会积压；`_BATCH_WINDOW_S=0.8`、`_MAX_BATCH=80` 为硬编码（项目约束「阈值走 env/配置」）。另 `enqueue_ensure` 不去重（只 batch 内去重）。
- **`submit` N 次连接**：`auto/store.py:1287-1295` 对每条活跃信号调一次 `submit`，每次 `store.upsert_submitted` 各开一次 `with get_db_connection()` 并 commit；32 条 = 32 个连接/事务。可批量接收 payload 列表（保持接口稳定可新增 `submit_many`），目前量级可接受但属红线边上的写法。

### 4.3 与 `app/agent/chain/frozen_predict/` 的双副本

- 实测 `predict.py` / `model.py` 的 SHA-256 与 watchlist 原文件均**不同**（weights 当前相同）；`frozen_predict` 是 2026-12-16 解耦方案阶段 A 的冻结副本（`docs/agent解耦watchlist_方案_20261216.md`），按方案保留观察一轮是**已拍板**。
- 风险提示（非要求立即改）：`calibrate` 只写 `app/watchlist/pred_weights.json`，`frozen_predict/pred_weights.json` 不会跟随；两份代码已出现字节差异（很可能是 import/docstring 差异，但已证明可漂移）。若未来「冻结副本」需要同步模型公式修复（如 H2 的 try/finally），**必须两处都改**并在方案文档登记；否则 agent 侧的 `p_base` 会一直停在旧实现。

---

## 5. 口径 / 文档一致性与静态卫生

| 位置 | 声明 | 实况 | 建议 |
|---|---|---|---|
| `model.py:2` | 「纯声明 + 纯函数，**零 I/O**」 | `model.py:435` 在**导入时**执行 `load_pred_weights()`，会读 `pred_weights.json` | 改声明为「仅模块导入时读一次权重文件（无其他 I/O）」或把加载挪到显式初始化 |
| `model.py:183-186`、`compute.py:234,293`、`predict.py:2` | v1/v2/v3 多种口径并存，`compute` 写「v2 口径（SCORE_VERSION=2）」、注释 `# 2` | 运行时 `pred_weights.json.score_version=4`，`model.SCORE_VERSION=4`（`model.py:186` 常量为 3 但被导入时加载覆盖） | 统一版本叙事（v4），把 `SCORE_VERSION` 默认常量与 JSON 对齐/注明「默认值只作无 JSON 兜底」 |
| `model.py:358` vs `438` vs `559` | `exp_bp = clip(80 * (p_up-0.5), ±180)`；`EXP_RET_BP_K=45`「偏离 0.5 1 单位≈±45bp」；代码 `45*(p-0.5)*2.0`（=90×偏离） | 三处系数/公式不一致 | 选定一个并只保留一处真源，注释引用代码 |
| `predict.py:351` vs `368-370` | 「近 20 日均量 / 前 60 日均量」 | `vols[-60:-20]` 是 40 根（day -60..-21） | 改注释或改窗口（改窗口要重标） |
| `predict.py:521-522` | `market_logit` 忽略、`beta/mkt_weight` 仅供 breakdown | `mkt_weight` 完全未出现在 breakdown | 删参或补进 breakdown |
| `compute.py:234-236` | system_label doc「v2 口径…」 | 实际 `predict_next_day` + `model.SCORE_VERSION=4` | 同上统一 |
| `api.py:2-8` / `__init__.py:14` | 「3 个符号」 | `__init__.__all__` 实为 5 个（含 `attach_labels`、`enqueue_ensure`） | 文档改为「3 个 auto/agent 接口 + 2 个挂载/后台助手」 |
| `entries.py:24-26` | indicator_review 列名不符/疑似死代码 | 列名与约束均匹配、活跃调用（见 M7） | 修正 |
| `store.py:5` / `__init__.py:8-9` | 有 grep 闸门 / AST 闭包断言 | 仓内未找到（见 §3.2） | 补测试或改声明 |
| `render.py:167-179` | 用中文标题 `{"次日预测"}` 白名单放行 system 行动信息 | 标题是自由文本，上游改文案会静默把行动段一起藏掉 | 用稳定的 `key`/`kind` 字段而非展示标题做过滤（payload 已允许加字段） |
| `render.py:73` | `trading_age_days(row.updated_at)` 未传 `asof` | 历史 asof 查询时年龄仍按「今天」算 | 传 `asof`（`_meta` 已有行自身 `trade_date`，可派生） |
| `render.py:52` | `to_dt(ref).date()` 假定 ref 可解析 | 若 `ref` 非法字符串 → `AttributeError` 裸抛 | `to_dt(ref)` 为 None 时回退今天或返回 None |

**L1 静态卫生（pyflakes 4.x 实测）**：
- `api.py:167:5 'datetime.timedelta' imported but unused`
- `ensure_queue.py:19:1 'typing.Sequence' imported but unused`
- `predict.py:29:1 'typing.Tuple' imported but unused`
- `predict.py:198:5 local variable 'ma60' is assigned to but never used`
- `python -m compileall -q app/watchlist` 通过（0 错误）。

---

## 6. 与目录外消费方/相关写路径（仅登记，不在本包内改）

1. `watchlist_tools.py:110-140` add 模式内联 SQL + `ON CONFLICT`，不校验 CNStock 代码（传给 `resolve_cn_target` 的防中文名写 symbol 的加固被绕过），也不调用 `entries.resolve_name` 的名称解析；`market` 的 `Literal` 枚举缺 `HKStock`（`watchlist` 支持 HK，工具默认不可能写入 HK）。建议与 M7 一起收口。
2. `routes/xuangu.py:294-363` 的 `/api/xuangu/watchlist` POST 现表无 `industry/concept/new_price/change_rate` 列，且 `ON CONFLICT (user_id, market, symbol)` 不匹配现行 4 列唯一键（`init.sql:435`、`auto/store.py:186-210`）→ 该端点写入必失败（现被 entries 文档标成「疑似死代码」，实为坏端点，建议明确下线或改表）。
3. `services/user_service.py:45` 直接 `INSERT INTO qd_watchlist ...`（未在 entries 的「同类写点」清单中登记）；新增用户默认自选等场景，若 `group_name` 默认值/唯一约束变化需同步核对。
4. `routes/market.py:312,378,476,508` 用 `NOW()` 写 `qd_watchlist.updated_at`（库会话 UTC，`db_postgres.py:144`），与 `qd_watchlist_label` 全表「市场本地 naive」时钟口径不一致；用户可见时间/排序可能跨表不一致。属目录外，但本包文档强调过时钟口径，建议统一登记。
5. `market_cn/auto/store.py:1285` 调 `submit` 时 `payload.score` 已做 0..100 合法性检查（`_label_payload:1251-1263`），与 `model.validate_score` 两道校验重复但无冲突，可保留。

---

## 7. 建议修复顺序（只给方向，动手前按项目约束取得授权）

1. **H1（store 事务/计数）**——改动小、收益最大：SAVEPOINT 逐票隔离 + `written` 真实计数；补回归测试。
2. **H2 + H3（权重状态机）**——按 20261216 清单已拍板方案合并实施：单一 `_save_weights`（现读 merge + 原子写）、`horizon_N` 镜像恒在、`predict_next_day` 的 try/finally + 锁（或权重参数化），回退补 `logger.warning`；验收跑现成 `tmp/wtest/wt_real.py`。
3. **H4（情绪特征）**——最简是整链删除 `MS:`（先与用户确认数据覆盖计划）；同时把 `_SENTIMENT` 缓存挪出 except、异常不再吞。若保留，三处齐补。
4. **H5（训练/服役 chip 口径）**——先定方向（训练构造 chip vs 两端同时禁用 chip 因子），再改 `build_samples`/`zhuang_signal` 并重标；未重标前在文档显式标注该特征口径差异。
5. **M1/M2/M3（跨市场与分层越界）**——市场→指数映射、删直读陈旧缓存、指数取数封装进允许层；涉及「解除 calibrate 不 import market_cn.auto 纪律」的需用户先裁定（沿用清单 §2 说明）。
6. **M4/M5/M6/M7/M8/M9**——逐条小修；M7 需与 `app/agent` 侧（工具直写 SQL）协同改，先确认归属再动。
7. **S1/S2/S3/L1**——清理死码、把自述守卫补成测试或修正自述、统一口径注释、清 pyflakes。
8. **§4.2 性能项**（双算特征、attach_labels 双查、run_daily 双挂点幂等）——按收益排期，不影响当前正确性但影响批量自选/轮询负载。

---

## 8. 验证说明与未覆盖面

- 已验证（只读）：`compileall` 通过；pyflakes 输出 4 条；AST 导入清单；全仓调用方 grep（含 `tests/` 零 watchlist 专用测试）；`pred_weights.json` 顶层键实测无 `horizon_*`；`000001_1d.json` 末根日期 2026-10-13 实测；`qd_watchlist` 表结构/约束核对（`init.sql`、`auto/store.py` 迁移逻辑）。
- 未覆盖（无法在只读环境实证，需真实 DB/运行时）：
  - H1 的 `rollback` 行为是按 `db_postgres.get_pg_connection` 事务语义 + psycopg2 行为推导（代码事实明确），未连库跑复现；
  - `upsert_system` 在真实批次中的失败率、`qd_watchlist_label` 实际行数/孤儿量；
  - `predict_next_day` 的并发竞态未做线程复现（仅读码定性）；
  - H5 的数值影响未量化（需用现有样本重跑）；
  - `tests/` 中未发现任何直接覆盖 `app/watchlist` 的测试文件（仅 `test_v6_app_dir_syspath` 名单出现 `watchlist`），因此本包绝大多数不变量当前**无自动化测试守护**——这是本报告之外值得单独立项的风险。
- 本报告**未修改任何生产代码/SQL/测试文件**；报告文件自身位于 `app/watchlist/` 下，纯文档 Markdown，不影响运行。