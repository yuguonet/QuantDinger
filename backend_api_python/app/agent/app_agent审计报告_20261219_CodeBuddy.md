# app/agent 缺陷审计报告（2026-12-19）· 修复核对清单 v3

- 产出：CodeBuddy / 2026-12-19；v1 初稿 → v2 剔除已修项 → **v3 吸收外部复核**（同日）
- v3 修订说明：外部复核意见对报告提出 7 条事实性反主张与多项修法/验收修正。按"只认当前代码"口径，**全部反主张已逐条回码验证，结论：7/7 成立**（轮转与 N9 引用保护 `_observe.py:391-403`；报告脚本经文件被卡消费 `cards/calibration/module.py:25`、`cards/failure_mining/module.py:92`；scanner 开发期定位 `scanner.py:2-17`；压缩摘要保留契约 `qd_config.py:188-202`；complete_direct 唯一调用方 c3p 且 attempts=1 `chain/c3p.py:207-216`、签名默认 attempts=2 `llm.py:689-699`；grounding 全部方法 `_` 前缀无公开口；postgres `_ensure_init` 在建表前 `async with self._init_lock`（:115）故首次尝试必绑定 loop）。据此撤回 3 项、降级/重分类 7 项、修正 12 条修法与验收标准；新增"施工雷区"节。
- 定性口径：【坐实】人工读码核验；【实证】探查引文未二次复核（动手前先读码）；【休眠】当前未触发；【撤回】主张不成立勿修；【待拍板】策略取舍非 bug。
- 行号漂移警告：行号为 2026-12-19 快照，核对以符号名/文件名为准。审计全程只读、未执行 git。

---

## 0. 使用规则（修复时）

1. **按批次施工，不按编号顺序**；标【撤回】的勿修，标【待拍板】的先拿数据/先问。
2. 修完把 `- [ ]` 改 `- [x]`，追加 `修复记录：<署名>/<日期>/<验证证据>`（增量追加）。
3. 标【实证】条目动手前先读码复核。
4. 涉及 `app/agent` 目录外文件（requirements.txt、env.example、.dockerignore、migrations/*.sql、app/routes/、app/market_cn/、app/__init__.py）先取得许可。
5. 每批修完跑第九节验证命令；同模式穷尽；已修项不叠加防护；倾向 fail loud。

## 0.5 复核裁决总表（v2 → v3 变化一览）

| 编号 | 主题 | v3 处置 |
|---|---|---|
| D1 | 评测语料挂错对象 | 保留 P0；修法/验收标准修正（公开快照接口；分数允许相同） |
| D2 | 瞬态控制语错配+缺口 | 保留 P0 |
| D3 | T+N 系数污染 | 保留 P0；止血=try/finally+锁，根因方向=权重显式参数化 |
| D4 | run_lock 无属主+获取放行 | 保留 P0；雷区：需表字段迁移（目录外），先许可 |
| D5 | _TAIL_PENDING 永久持 agent | 保留 P0；雷区：双集合+atexit 并发 |
| D6 | complete_direct 吞 BaseException | **P0→P1**（唯一调用方=C3P 旁路，attempts 默认 1） |
| D7 | pre_action 等三处 inject 丢弃 | **P1→待拍板**（休眠接口缺口，无现产损失） |
| D8 | verdict miss=0.3 异标度 | 保留 P1；雷区：需版本化/重算历史样本 |
| D9 | tool_plan 残留变量 | 保留 P1；修法修正（按 out 覆盖维度判定） |
| D10 | route 卡键错配 | 保留 P1；修法修正（查侧取同源指纹，禁降级 q-only） |
| D11 | card.yaml 声明性字段零消费 | 保留 P1 |
| D12 | run 异常状态三合一问题 | 保留 P1；修法修正（三分：终态完整/plan-lint/失败样本；用户中断≠模型失败） |
| D13 | MCP in_flight 并发置 0 | 保留 P1 |
| D14 | 技能缓存终身空 dict | 保留 P1；**拆分**：只修异常路径；合法空表属发布机制设计 |
| D15 | postgres_memory 双缺陷 | 保留 P1；跨循环因果收紧为"条件触发"（机制已读码坐实） |
| D16 | 产物清理缺口 | **大幅收窄**：撤回"artifacts 无 GC / qd_agent_runs 无轮转 / final_answers 不轮转"三个子主张；保留 skill_output、plan_pairs/plan_stats、card_metrics 管辖确认、code_call 写入触发 sweep 确认 |
| D17 | message_queue 边界 | **P1→登记**（daemon 硬杀与 stop 窗口属已接受语义/边界）；保留 timeout=0 校验为 P2 小项 |
| D18 | _qd_plan_flags 只增不减 | 保留 P1（轻） |
| D19 | GBK 控制台非 ASCII print | 保留 P1（环境依赖） |
| D20 | LLM 挂起面 | 保留 P1；分通道：主模型 5 次重试与 complete_direct attempts=2/c3p=1 分开评 |
| D21 | 截断指纹漏匹配 | 保留 P1；修法修正（消费结构化元数据，不再加文本指纹） |
| D22 | 内层中性信封 | 保留 P1 |
| D23 | 预选 R4 保护名单 | **P1→待拍板**（策略取舍，需质量/成本对照） |
| D24 | 提示词口径 | 保留 P2 |
| D25 | self_check BOM | **P1→P2**（清理项非运行时问题） |
| D26 | 连体死码 | 保留 P2 |
| D27 | 零消费模块 | **撤回 3 脚本**（calibration_report/failure_report/card_failure_baseline——独立 CLI+卡片文件消费，card_failure_baseline 消费方未证实需查）；其余保留 |
| D28 | 重复实现收口 | 保留 P2 |
| D29 | smolagents 死依赖 | 保留 P2 |
| D30 | Docker 体积/文档契约 | 保留 P2 |
| D31 | 杂物与运行产物 | 保留 P2；修法修正（确认无消费者后移 del/，.lock 查活进程，不直删） |
| D32 | 文档 | 保留 P2；同上移 del/ 不直删 |
| D33 | 外部深穿 | 保留 P3 |
| D34 | chain 层域件居住 | 保留 P3 |
| D35 | 框架层域硬编码 | **scanner 子项撤回 bug 定性**（开发期工具，改配置化属改进）；其余保留 P3 |
| D36 | 私有穿透收口 | 保留 P3 |
| D37 | 软环 | 保留 P3 |
| D38 | LRU 淘汰 TOCTOU | 保留 P3；雷区：禁止在 self._lock 内等会话锁，用活跃预留/引用计数+原子淘汰 |
| D39 | 锻造链 fail-open | 保留 P3；与 D4 同批（同 fail-open 口径+同表迁移许可） |
| D40 | 轮界压缩丢工具证据 | **重述**：原始 role=tool 语料消失成立；"必然完全失明"撤回（_QD_COMPACT_NOTES 七条保留契约+守卫测试）；准确问题=grounding 语料源缩水+摘要保真是软约束；ledger 切 active 非默认修复 |
| D41 | _prefetch 无全局预算 | 保留（待办） |
| D42 | 预选整体作废回老路 | **P1→待拍板**（与 D23 同批，需对照数据） |

---

## 一、P0 止血清单

### D1【坐实·修法修正】【降智·评测】观测语料测量挂错对象

- [ ] 未修
- 位置：`scripts/qd_bench.py:627`、`scripts/qd_dispatch_ab.py:164`（`agent._observation_corpus() if hasattr(...) else ""`）；真身 `qd_grounding.py:314` 属 `GroundingService`（该类全部方法 `_` 前缀，无公开快照口——已读码确认）
- 修法（v3）：在 `GroundingService` 新增**公开只读快照方法**（如 `evidence_snapshot()`，返回 corpus/样本 out_files 句柄），两个评测脚本共用。不采用私有穿透 `agent._grounding._observation_corpus()`（与 D36 原则冲突），也不在 QDAgent 加第二委托口（双访问口必漂移）。
- 验收标准（v3 修正）：① 采集对象正确（走新公开接口）；② 有工具调用的题 corpus 非空；③ native 与 empty-corpus 两组输入确实不同。**分数允许相同**——部分题答案不依赖被外置的语料，强制"分数必须不同"是错误验收。

### D2【坐实】【降智】瞬态控制语前缀错配 + 未登记

- [ ] 未修
- 错配：`breakers/bash_spiral.py:85` 产出 `（bash 螺旋断路）` vs `qd_config.py:262` 登记 `【bash 螺旋断路】` → startswith 永不命中。
- 未登记产出点（已读码）：`breakers/format_error.py:22`、`breakers/swap_spiral.py:31`、`breakers/skill_deviation.py:48`、`breakers/methodology_gate.py:32`、`breakers/spiral_replan.py:55`、`cards/route/module.py:27`（【路由·已知形状】）、`kernel/loop.py:200-201`+`kernel/step.py:284-296`（FormatError 原文 user 消息）、`qd_agent.py:1073/1145-1156`（换参回炉提示）。
- 守卫缺陷：`tests/test_h13_transient_registry_20261217.py` 只锁登记表不锁产出物；docstring 声称的"全量兜底扫描"未实现。
- 修法：口径二选一改齐 → 全部登记 → test_h13 改双向对账守卫（产出 ⊆ 登记）。
- 核对：构造 bash 螺旋 advise，断言下一轮 `_purge_transient_control` 能清掉。

### D3【坐实·修法修正】【健壮性】frozen_predict 系数污染（止血+根因两层）

- [ ] 未修
- 位置：`chain/frozen_predict/predict.py:447-459`（装载）、`:461-475`（预测，无保护）、`:477-482`（还原独立 try，不在 finally）
- 现象：预测段异常 → 还原被跳过 → 全局 T+1 系数被 horizon_N 永久污染；无锁并发互踩。
- 修法（v3 分层）：**止血**=装载→预测→还原包 try/finally + 模块级锁（锁必须覆盖完整区间；先确认 `predict_from_features` 无递归/内部不会再调 predict，防自锁死锁）。**根因方向**=权重脱离模块全局态：`load_pred_weights` 参数化/上下文化，预测调用显式携带权重集，消除"临时覆盖→还原"模式本身。
- 核对：止血后构造预测段抛异常，断言还原仍执行；根因方案落地后无全局态可污染。

### D4【坐实·雷区】【健壮性】run_lock 无属主校验 + 获取失败保守放行

- [ ] 未修
- 位置：`chain/store.py:1229-1253`（acquire 返回 bool 不发 token；:1251-1253 基础设施故障 `return True`）、`:1256-1263`（release 按 lock_name 裸删）
- 现象：租约过期被抢占后旧属主 release 删新属主的锁 → SKILL.md 并发酿造。
- 修法（v3 明确工作量）：这不是两函数小改——需要 `qd_run_locks` 加 owner 列（**迁移 SQL 在 app/agent 外，先取得许可**）、acquire/release 签名变更、全部调用点（`qd_agent.py:1554-1560`、`chain/skill_brewer.py:60-68` 等）与租约规则一起改。与 D39 同批统一 fail-open 口径。
- 核对：单测"抢锁后旧属主 release 不删新锁"；DB 断连行为按拍板口径。

### D5【坐实·雷区】【健壮性·内存】_TAIL_PENDING 永久持 agent

- [ ] 未修
- 位置：`qd_aftercare.py:149`、`_register_pending_tail :176-183`、`_wait_pending_tails :186-200`
- 现象：每轮收尾登记 agent（含 messages），仅 atexit 弹出 → 长跑进程 QDAgent 永不可 GC，LRU 淘汰形同虚设。
- 修法（v3 注意）：`_TAIL_INFLIGHT`（:154，已有 done 回调摘除）与 `_TAIL_PENDING` 是**两个不同集合**，勿混。给 `_TAIL_PENDING` 加摘除时要处理 atexit `pop()` 与 done 回调 `remove` 的并发（按 identity discard；atexit 只等仍在表内的）。
- 核对：N 轮 run 后 `_TAIL_PENDING` 为空；atexit 仍能等在飞收尾；并发路径无竞态。

---

## 二、P1 清单（现役 bug / 口径 / 数据失真）

### D6【坐实·重定性 P0→P1】【健壮性】complete_direct `except BaseException` 吞 Ctrl+C

- [ ] 未修
- 位置：`llm.py:755-760`；签名 `attempts: int = 2, gap_s: float = 6.0`（:689-699）
- 影响面（v3 修正）：唯一业务调用方是 `chain/c3p.py:207-216`（C3P 证据提取旁路，实际传 `attempts=QD_C3P_LLM_ATTEMPTS 默认 1`）——attempts=1 时 KeyboardInterrupt 会被捕获后以原类型 re-raise（断点丢失但不吞死）；attempts>1 时才真吞+sleep 重试。主模型通道（mimo tenacity 5 次）不走此函数。
- 修法：`except Exception`（一行）；KeyboardInterrupt/SystemExit 上抛。
- 核对：attempts=2 时重试窗口内 Ctrl+C 立即中断。

### D8【坐实·雷区】【逻辑】verdict level-miss 0.3 与真源 0.0 冲突

- [ ] 未修
- 位置：`chain/resolver.py:359` vs `chain/schema.py:403`（VERDICT_SCORE miss=0.0，:397 注释明文）
- 雷区（v3）：0.3→0.0 **改变校准语义**——历史样本按旧口径产生，直接改值会新旧混训、读数仍失真。必须二选一：评估产出版本号（resolver 版本标记进样本），或重算历史样本，再切换计分。其余 resolver 硬编码分数改引 VERDICT_SCORE 同批做。
- 核对：样本表带口径版本；新样本 level-miss y=0.0；新旧不混。

### D9【坐实·修法修正】【逻辑】tool_plan 表补齐分支复用循环残留变量

- [ ] 未修
- 位置：`plan/tool_plan.py:282`（`_t` 赋值于维度枚举循环）、`:287`（`_t not in out` 判定）
- 现象：`_t` 是上一循环最后维度的代表工具，通常已入 out → 补齐分支常见路径不生效；`_t` 为空串时又意外全放行。
- 修法（v3 修正）：不能用 `_dim in _dims`（那是"发现了哪些维度"，不是"out 已覆盖哪些维度"）。正确判定：**计算 out 已覆盖的维度集合**（`covered = {d for t in out for d in _dims.get(t, [])}`），对 `_SINGLE_STOCK_DIM_TOOLS` 中未覆盖的维度才补代表工具。
- 核对：构造 out 已含 A 维工具、缺 B 维工具的用例，断言只补 B。

### D10【坐实·修法修正】【逻辑】route 卡 forge_key 查/写口径错配

- [x] 已修（TraeCode / 2026-12-19，证据见第十一节）
- 位置：`cards/route/module.py:19` `forge_key(q, ())` vs `qd_agent.py:1328`（含排序 refs+gap）
- 根因（v3 补充）：查侧挂在 pre_plan 时点，refs/gap 在 plan 解析后才产生——是**时点+口径**双重错配。
- 修法（v3）：让查侧取得与锻造侧**相同的指纹输入**（route 卡改挂 post_plan 类 hook 用与 :1328 同源键），或 lookup 实现无 refs/gap 的前缀匹配并与锻造侧登记约定。**禁止为省事降级 q-only**：同 query 不同 refs/gap 的任务会路由碰撞。
- 交叉：route 卡 `【路由·已知形状】`（module.py:27）未登记瞬态清单（并入 D2）。

### D11【坐实（depends）】【逻辑】card.yaml 声明性字段零消费 + 死指路

- [ ] 未修
- 14 张卡 `card.yaml:13` 声明 `depends`（ledger 指向不存在的 numbers_extract）；`cards/registry.py` 无 depends 字段（读码确认零消费）。【实证】`layer`/`budget` 消费缺失（runtime.py:121-135 走 qd_config 全局值，动手前复核）。
- 修法：depends 补启动期校验或删声明；ledger 死指路清理；layer/budget 先读 runtime.py 定案（补消费或删声明）。

### D12【坐实·修法修正】【追责】run 异常状态一处三问题

- [x] 已修（TraeCode / 2026-12-19，证据见第十一节）
- 位置：`qd_agent.py:1081-1083`（类名元组契约 + 裸字面量）+ `qd_aftercare.py:245-248`（`_ABNORMAL_RUN_STATUS` 六值，缺 INTERRUPTED/ERROR——读码确认）
- 修法（v3 三分，不可一塞了之）：
  1. **终态/trace 完整性**：status 改用 `RunStatus` 枚举（INTERRUPTED/ERROR 已在 `chain/run_status.py:40-41`）；类名元组换 `TerminatingException` 基类判定；
  2. **异常标签**：`_ABNORMAL_RUN_STATUS` 补 `ERROR`（异常穿透是系统/模型失败）；
  3. **失败样本口径**：用户主动取消/探针中断（INTERRUPTED）**不得**计入模型决策失败样本——`_record_case` 侧区分"用户取消"与"模型失败"，否则污染案例记忆与校准（复核方裁定）。
- 核对：中断 run 的 trace 终态完整；案例记忆无"用户取消=失败"样本。

### D13【坐实】【健壮性】MCP in_flight 并发绝对置 0

- [x] 已修（TraeCode / 2026-12-19，证据见第十一节）
- `tools/mcp_client.py:511/532`：并发 2 RPC 同服务器，先结束者清 0 → 在途 RPC 失去 sweep 保护（:438）。修法：递减计数或锁内更新。

### D14【坐实·拆分】【健壮性】技能缓存异常路径终身缓存

- [ ] 未修
- `qd_service.py:560-593`：**只修异常路径**（`:590-592` except 缓存 `{}` → 失败不缓存或可重试）；"自动发现无技能"路径（:588）可以是合法状态，缓存 `{}` 非故障——是否 TTL 重扫属发布机制设计，不并入本项。

### D15【坐实·因果收紧】【健壮性】postgres_memory 双缺陷

- [ ] 跨事件循环锁已修（threading.Lock + executor 内同步临界区）；`conn._conn` 公开契约需目录外授权，未绕道
- `:94` `_init_lock` 跨 `asyncio.run` 循环：机制已读码坐实——`_ensure_init`（:115）在建表前 `async with self._init_lock`，**首次尝试（无论成败）即绑定当前 loop**；失败后 `_initialized` False → 下次调用（新 loop）acquire → RuntimeError。触发条件：首启 DB 恰好不可用 + 调用侧短循环（qd_service.py:1700-1702【实证】）。修法：init 失败重建锁 / per-loop 初始化。
- `:64` `conn._conn`：私有穿透坐实；但直用底层 cursor 是为支持 `psycopg2.sql.Composed`（:56-63 注释）——**修法不是改回 `conn.cursor()`**，而是在 db 层提供公开的底层 cursor/Composed 支持能力，再让 memory 走公开口。

### D16【坐实·大幅收窄】【健壮性·磁盘】产物清理的真实剩余缺口

- [ ] 未修
- 撤回（v3）：~~artifacts 无 GC~~（与 observe 共用 `tmp/tool_output` 根，由 `_observe._sweep_once` 管辖）、~~qd_agent_runs.jsonl 无轮转~~（`_observe.py:391-401` M1 超 20MB 按天归档）、~~final_answers.jsonl 不轮转是缺陷~~（`_observe.py:392-393` 注释明示 N9 引用保护设计，`_protected_run_segs` 读取端协同，属已知取舍）。
- 剩余真缺口（读码确认）：
  1. `tmp/skill_output`（`scripts/skill_run.py:128`）无 retention；
  2. `traces/plan_pairs.jsonl`、`traces/plan_stats.jsonl`（`plan/plan_stats.py:86,98`）与 `tmp/card_metrics.jsonl`（`qd_agent.py:490`）不在 `_sweep_once` 管辖内（sweep 只覆盖 tool_output、tool_io adhoc-*、qd_agent_runs 轮转）；
  3. code_call 等**非 observe 主路径**的 artifact 直写是否触发 sweep（`_observe.py:550` 只在 observe 调用链上）——确认项。
- 修法（v3 红线）：**不要再给 artifacts 造第二套 retention owner**——把上述三处并入既有 `_sweep_once` 的管辖与触发即可。

### D18【坐实·轻】【健壮性】_qd_plan_flags 只增不减

- [ ] 未修
- `qd_service.py:905/1563`（定义/兜底重建），:1160/:1198 读，无清理点。修法：并入 LRU 或随会话清理。

### D19【坐实·环境依赖】【Windows】GBK 控制台非 ASCII print（含中断路径）

- [x] 已修（TraeCode / 2026-12-19，证据见第十一节）
- `cli.py:406`（SIGINT handler 内 ⚠）、`:436`（KeyboardInterrupt except 内 ⚠）——中断处理本身在 GBK 控制台可 UnicodeEncodeError；另 cli.py:186,198,292,353,360、pack_lint.py:94,96,98、llm.py:414。修法：ASCII 标记，穷尽同类。

### D20【坐实·分通道】【健壮性】LLM 挂起面

- [ ] 未修
- 两条通道分开评估（v3）：① 主模型 mimo 层 `_query` 硬编码 5 次重试 × timeout（主链 timeout=120 → 最坏约 10 分钟）；② `complete_direct` 签名默认 attempts=2（llm.py:696），但唯一调用方 c3p 传 1——重试面很小。收尾轮 `_no_tool_summary_turn`（qd_agent.py:860）、grounding 重写（qd_grounding.py:391）无显式 timeout，挂在主模型通道上——这才是主要挂起面。
- 修法：收尾轮传显式短 timeout；主模型重试次数旋钮化；不动 c3p 通道（已是 1 次）。

### D21【坐实·修法修正】【降智】截断状态靠字符串指纹跨模块匹配

- [x] 按用户拍板仅补当前实产文案（TraeCode / 2026-12-19）；结构化快照通道明确不做
- `qd_grounding.py:295` 匹配 `"truncated to fit window"` vs `tools/_observe.py:224-226` 实产 `(window truncated to fit budget; full in file)` → footer 混进溯源语料。
- 修法（v3）：**不再加/改文本指纹**——根因是"截断状态靠字符串跨模块匹配"。改为消费 observe 的结构化元数据（meta 已含 preview/externalized 信息），grounding 从结构化标记取截断事实，文案变化不再复发。

### D22【坐实】【降智】market-prediction 内层故障产中性完整信封

- [ ] 未修
- `skills/market-prediction/scripts/_model.py:118-127`：except 返回 `p_up=0.5/direction=neutral` 完整形状（入口 run.py 已显式失败形态，内层漏网）。修法：内层失败返回 `{error, ok:False}`，不产伪结论。

---

## 三、P2 清单（清理 / 收口）

### D24【实证·轻】【降智】提示词口径

- [ ] 未修
- `prompts/qd_core_base.txt`"历史不会自动压缩"vs 轮界自动压缩已上线（qd_budgeting.py:36-78）——改文案；`prompts/qd_child_system.txt` 零消费——删。

### D25【坐实·降级 P2】self_check BOM

- [ ] 未清
- `cards/self_check/__init__.py` 头部 `EF BB BF`（od 实测）。清理项，非运行时问题。

### D26【实证】连体死码

- [ ] 未清
- `chain/applicability.py`（零引用）+ `chain/condition_eval.py`（唯一消费方是 applicability）+ `condition_whitelist.json`。删前确认 app/tasks DI 不注入 chain 版。

### D27【实证·撤回 3 项】零消费模块/文件

- [ ] 未清
- **撤回**（v3）：`scripts/calibration_report.py`、`failure_report.py`、`card_failure_baseline.py` 不列入死码——前两者是独立 CLI（自带头注释），输出经**文件**被卡消费（`cards/calibration/module.py:25` 读 `tmp/calibration_report.json`、`cards/failure_mining/module.py:92` 读 `tmp/failure_report.json`，脚本 `--out` 默认正落该路径，链路闭环）；card_failure_baseline 消费方未证实，处置前先查输出文件消费者。**"零 import 只能作排查线索，不能作删除证据"。**
- 保留待清：`retrieve/` 整目录（K0 原型，唯一 import 是自包导出）、`skills/base.py`（90 行 ABC 无人继承，连带 skills_adapter.py:626 兼容 import）、`prompts/qd_child_system.txt`、`scripts/_rs358_probe_20261207.py`、`constants.py`（326 行仅 2 符号被引）。

### D28【实证】重复实现收口

- [ ] 未收
- env 数值解析 6 处未迁 `utils/env_helpers`（chain/collector.py:39、chain/evaluator.py:34、cards/anti_pattern/engine.py:39、chain/skill_events.py:40、tools/finance/market_flow.py:22、screen_pool.py:31,34）；中文分词 4 处（postgres_memory.py:39 ≈ rag/postgres_fts.py:16、rag/retriever.py:32、skills_adapter._skill_tokens）；链名归一 Python/SQL 双实现（domain_registry.py:146 vs chain/store.py:540，:541 自认"近似"）；`_warn_once` 本地包装 3 处（condition_atoms.py:26、universe_stats.py:34、case_memory.py:51）。

### D29【坐实】smolagents 死依赖与过期注释

- [ ] 未清
- `requirements.txt:44`（零 import；目录外先许可）、`env.example:334/417`（目录外）、`agent.py:291-294`（"固定 CodeAgent…沙箱真 CPython 执行"与 kernel/step.py 原生 tool_calls 矛盾；目录内可改）。

### D30【坐实·人工核验】Docker 体积/隐私与文档契约矛盾

- [ ] 未修
- `.dockerignore` 无 `tmp/`、`traces/`、`data/`、`del/` → app/agent/tmp 49MB(4592 文件) + traces 24MB + data 1.2MB + backend_api_python/del 42MB 进镜像（目录外先许可）。`*.md` 排除 → app/agent 全部 .md（含 AGENTS.md）不进镜像，AGENTS.md"随镜像走"声明失实（增量勘误，署名追加）。

### D31【坐实·修法修正】杂物与运行产物

- [ ] 未清
- `tools/finance/.workbuddy/memory/2026-12-14.md、2026-12-15.md`（外部 IDE 日志住生产包）；根目录 `_backup_fund_flow_market_20261201.json`、`只谈提智.txt`、`设计临时思路.md`、`_tool_list.md`；`memory/2026-09-13.md`、`2026-09-20.md`；`scripts/bench/preds_E_*.jsonl`×6、`prompt_eval/latest.json`、tmp 验收目录。
- 修法（v3）：**不直接删除**——tmp/traces 中有验收与对账证据，确认无消费者后移 `del/` 隔离区；`.lock` 文件可能仍被活进程使用，先确认无活跃 run/进程再处理。

### D32【实证·修法修正】文档

- [ ] 未修
- `app/agent/约束.md` 与 `docs/约束.md` 漂移 1 行（对齐或移 del/）；`AGENT_EXEC_MODE_DESIGN.md` 被引用但 docs/ 下不存在（补占位或修引用）。处理方式同样"移不删"。

---

## 四、P3 清单（结构——大改先分析再问）

### D33【坐实】外部 → agent 深穿

- [ ] 未收
- 实锤：`app/routes/stock_screener_api.py:342/371/413` 直掏 `tools.finance.screener_tools`；`app/market_cn/post_pipeline.py:298` → `chain.evaluator.dispatch_eval_once`；`app/__init__.py:525` → `start_eval_worker`。文档级引导：`migrations/qd_cron_jobs.sql:28` 列注释示例指向 `chain.evaluator.auto_evaluate`（无 INSERT 行；实际部署值在运行库，按表核查）。修法：三处实锤改走 facade（facade 导出入口并声明契约）；SQL 注释改 facade 路径。对账缺口：`qd_service` 点名 facade 外部零消费，真实入口=flask_app/message_queue/audit.trace_adapter/llm/cli。

### D34【实证】agent → 外部业务（chain 层域件居住）

- [ ] 未迁
- chain 层：claims.py:145-255,525-527（T+N 档位/「涨」/Brier）、label_spec.py:61-73、calib_feed.py:76,98、resolver.py:75-98、c3p.py:170、p_final_feed.py:33、context_frame.py:19,169,237-246（涨停池）、frozen_predict/（predict.py:145 绕道 data_sources）、kline_feed.py:130、universe_stats.py:43、sampler.py:183。交易日历：chain/evaluator.py:28（顶层）+ claims.py:622,720、claim_extract_llm.py:195、context_frame.py:104、resolver.py:490、account_store.py:235、resolvers/time.py:85、qd_aftercare.py:589。迁移示范：chain/adapter.py + domain_packs/finance/。

### D35【坐实·scanner 子项撤回】框架层域硬编码

- [ ] 未收
- **撤回 scanner 子项**（v3）：`capabilities/scanner.py` 头注释明确定位——"对显式指定的目标模块做静态盘点 → 人工准入 admission.json，运行期 loader 读准入清单"（:2-17）。`SCAN_TARGETS` 是**开发期发现闸门**，不是运行期域路由；`scan()` 无运行时调用点。改为"扫描目标配置化"的复用性改进项，非现役 bug。
- 其余保留（运行期框架层域硬编码）：`capabilities/func_overlap.py:104`（行情词面）；`qd_service.py:57/1060,414-416`（六位代码正则、涨跌停/T+1 语义）；`breakers/fabricated_entity.py:17`（六位代码判据）；`plan/tool_plan.py:213-234`（finance 十维表）、`plan/domain_state.py:230-241`、`plan/tool_index.py:20`；`utils/case_memory.py:89-92`、`utils/market_rules.py`、`utils/grounding.py:97`、`utils/md_format`；`skills/_p_up_judge.py`、`cards/caliber/module.py:37`、`domain_profiles/_time_hooks.py:19-34`；`cards/anti_pattern/engine.py:28-30`+`module.py:54`（按名直读 a_stock.yaml）。

### D36【坐实】私有穿透收口

- [ ] 未收
- `_SKILL_DISPATCH_TOOL`（tools/_provider 私有常量）核心层 6 处顶层消费（qd_agent/qd_service/qd_aftercare/plan.catalog/breakers×2 + scripts）→ 升公共契约。`chain/claims.py:47-48` 掏 `domain_profiles` 含私有 `_policy`。skills→tools.finance 私有 7 处（stock-analyzer run.py:1651、common.py:548、_extra_facts.py:70/193/224；market-screener run.py:93/178）。skills 掏外部私有：`_helpers.py:1645`、`market-screener run.py:347`。`tools/finance/screen_pool.py:42` 绝对自引违反相对导入约定。

### D37【坐实】软环（核心→插件→核心）

- [ ] 未解
- `chain/claims.py:47-48`（core 顶层 import domain_profiles）→ `domain_profiles/finance.py:43`（plugin 顶层 `from ..chain import label_spec`）→ 回 core。当前靠 claims 惰性触发不炸。D34 外迁顺带解环。

### D38【坐实·雷区】LRU 淘汰 TOCTOU 打破会话串行化

- [ ] 未修
- `qd_service.py:949-967`（`lk.locked()` 判活跃）× `:1398-1406`（取锁→acquire 之间对淘汰不可见）→ 同会话两线程持两把锁并发跑同一 agent。
- 修法（v3 红线）：**不能在全局 `self._lock` 内等待会话锁**——会把所有会话串行化并引入锁序风险。正确方向：活跃预留（取锁线程先在预留表登记"即将 acquire"）+ 原子淘汰跳过预留会话；或引用计数。
- 核对：并发压测下同一会话串行保持；预留表无泄漏。

### D39【实证·雷区】锻造链 fail-open 绕锁 + 静默吞错

- [ ] 未修
- `qd_agent.py:1690-1691`（acquire 异常即无锁发布）、`:1700-1701`（整函数兜底 `return ""` 零日志）。与 D4 同批：统一 fail-open 口径；owner token 改造涉及同一张表与目录外迁移，先许可。

### D40【坐实·重述·设计待拍板】【降智】轮界压缩的证据链缩水

- [ ] 待拍板
- 事实（读码确认）：`kernel/agent.py:214-247 _do_compact` 移除原始 tool 消息，messages 变 `[system, boundary, anchor, summary]`；但 `qd_config.py:188-202 _QD_COMPACT_NOTES` 明确要求摘要保留"每个数字+来源工具名/结论+证据/已取数据清单（工具名、标的、参数、summary 字段或磁盘路径）/未完事项/注入块全文"，且有 `tests/test_v5_compaction_guard.py` 守卫（:213）。
- 因此（v3 准确表述）：~~"必然完全失明"~~ 撤回。准确问题有二：① grounding 的证据源是 `self._host.messages` 的 role=tool 语料（`qd_grounding.py:265-312 _observation_parts`）——压缩后该语料**确实消失**，grounding/证据审查只剩摘要文本，保真度取决于模型执行提示词的质量（软约束）；② 摘要漏写数字/路径时无结构化兜底。
- 修法方向（需拍板，不默认）：a) 验证压缩后 grounding 语料缩水的实测影响（拿 trace 数据说话）；b) 若需补偿，优先"压缩摘要挂 artifact 句柄/读 summary 字段"类轻量方案；ledger 切 active 会放大上下文，**不作为默认修复**。

### D41【休眠·待办】【降智】_prefetch 全局字符预算

- [ ] 待办
- `qd_service.py:1039-1384` 注入块无总量上限。方案已成文（优化方案 A2）。

---

## 五、待拍板 / 边界登记（非 bug，勿当缺陷施工）

### D7【休眠接口缺口】pre_action / post_action / plan_lint 三处 inject 丢弃

- [ ] 待拍板
- `qd_agent.py:567/571/1295`（对照已消费点 :1122/:1163/:1240、qd_budgeting.py:63）。现网无生产损失（现有卡不注册这三个 hook）。修法方向：补消费或删未实现通道并改接口文档——属接口面决策，与现役 bug 不同级。

### D17【边界登记】message_queue 已接受语义

- [x] 已登记；timeout<=0 副作用前校验已修（TraeCode / 2026-12-19）
- daemon worker 进程退出硬杀在途任务（收尾链有 atexit 兜底）、排队→登记窗口 stop 丢失（毫秒级）——按"已修项不叠加防护"原则登记不改。唯一保留小项：`submit` 对 timeout<=0 的校验（并入 P2 小改）。

### D23【策略取舍】预选 R4 保护名单

- [ ] 待拍板
- `plan/tool_plan.py:472-505` + `qd_plan.py:462-463`。模型点名但 plan 未提的按需工具被裁——是预选策略取舍，需质量/成本对照数据才能改，不能定性为 bug。

### D42【策略取舍】预选整体作废回老路

- [ ] 待拍板
- `plan/tool_plan.py:485-492`（R4b）→ `qd_plan.py:478-480`。与 D23 同批，拿 A/B 读数拍板。

---

## 六、撤回与更正记录（v1/v2 → v3，防旧稿误用）

1. **撤回**：artifacts"无 GC"（与 observe 共用 tool_output 根，`_observe._sweep_once` 管辖）；qd_agent_runs.jsonl"无轮转"（`_observe.py:391-401`）；final_answers.jsonl"不轮转是缺陷"（N9 引用保护设计，`_observe.py:392-393`）。
2. **撤回**：calibration_report.py / failure_report.py / card_failure_baseline.py 死码定性（独立 CLI + 卡片文件消费链，前两者闭环已证）。
3. **撤回**：scanner"现役换域即失灵 bug"定性（开发期发现闸门，改配置化属改进）。
4. **降级**：D6 P0→P1（C3P 旁路、attempts 实际 1）；D7→待拍板；D17→边界登记；D23/D42→策略取舍；D25→P2 清理。
5. **修法修正**：D1（公开快照口+验收三项）、D3（分层：止血锁/根因参数化）、D4（工作量与许可前置）、D5（双集合+并发）、D8（版本化/重算）、D9（covered 维度判定）、D10（同源指纹禁 q-only）、D12（三分处理、中断≠失败）、D14（只修异常路径）、D15（Composed 约束）、D16（并入既有 sweep，不造第二 owner）、D20（分通道）、D21（结构化元数据）、D31/D32（移 del/ 不直删）、D38（预留/引用计数）、D40（重述+轻量补偿优先）。
6. 复核方 7 条事实性反主张全部经回码验证成立——外部复核意见同样按"只认当前代码"处理，采纳前逐条对码。

---

## 七、验证命令区

```powershell
# 回归守卫组（系统 Python 可跑；cwd 每次调用重置，单命令内带 cd）
cd backend_api_python
python -m pytest tests/test_cr*_20261217.py tests/test_h*_20261217.py tests/test_v6_tools_wiring_20261014.py -q

# 语法（CI 同款）
python -m compileall -q app/ scripts/

# 全量（必须 .venv；系统 Python 缺 apscheduler 会 20 个收集 ERROR，勿误判全崩）
d:/QuantDinger/.venv/Scripts/python.exe -m pytest tests/ app/agent/tests -q

# 修 D1 后：评测少量有工具调用的题——验收=采集对象正确+corpus 非空+两组输入确实不同（分数允许相同）
```

---

## 八、首批低风险修复记录（TraeCode / 2026-12-19）

> 本批仅处理局部、无数据库/锁/框架结构变更的项目；真实模型未调用。

- **D6 已修**：`llm.complete_direct` 只捕获 `Exception`，`KeyboardInterrupt/SystemExit` 直接上抛；离线 mock 验证 3 次尝试配置下首次 Ctrl+C 即停止，HTTP 调用计数=1。
- **D14 已修**：技能发现异常仅本轮返回空表，不写终身缓存；合法空表仍缓存。新增恢复与空表两条回归。
- **D24 已修**：`qd_core_base.txt` 对齐轮界自动压缩与主动 compact；零消费 `qd_child_system.txt` 移至 `del/audit_small_fixes_20261219_TraeCode/`，未直接删除。
- **D25 已修**：`cards/self_check/__init__.py` UTF-8 BOM 已去除，并做原始 bytes 断言。
- **D36 子项已修**：`screen_pool.py` 的 `app.agent.utils.market_rules` 绝对自引改为包内相对导入；D36 其余私有穿透未动，不能将整项核销。
- **验证**：`tests/test_v6_llm_unified.py`、`tests/test_v6_d11_whitelist_knobs.py`、screen_pool 注册、K0/K1 守卫共 **58 passed**；另有一条目录外既有 `test_domain_profile_plug.py` 转义 SyntaxWarning，非本批引入。静态断言（BOM/文案/文件归档/相对导入）通过；`python -m compileall -q app/agent` 通过。

---

## 九、第二批 D2 / D9 / D1 修复记录（TraeCode / 2026-12-19）

- **D2 已修当前实产面**：bash 断路登记改为与产出一字一致的全角 `（bash 螺旋断路）`；补登记参数熔断、参数可修正、换参螺旋、技能偏离、可行动失败、路由、口径、续跑及内核异常等真实 user/assistant 控制前缀。反模式卡在 advise 出口统一加 `【反模式·本轮】`，不把七条 YAML 文案分别复制进登记表。
- **D2 角色边界**：`[换参回炉]`、`[方法论轮门控]` 等 tool 角色输出是本轮证据，不从历史中清除；`kernel.loop` 的可恢复/终止异常在写入 user 历史时分别加 `【内核工具调用纠正】` / `【内核工具调用终止】`，返回状态与原始异常文本不变。
- **D2 测试**：直接调用 bash/swap/format/skill/tool_fail/anti_pattern/route/caliber/actionable_error 实产函数验证登记；`_purge_transient_control` 行为测试确认只清 user/assistant 控制消息，保留正常用户正文和同文本 tool 证据；内核探针验证两类异常前缀。原测试“全量扫描”不实描述已改为实际覆盖口径。
- **D9 已修**：`single_target_default_tools` 先计算 `_covered = {out 实际覆盖的维度}`，再按显式代表表补缺；删除第二循环对残留 `_t` 的依赖。测试覆盖“文档只覆盖 quote、表补 kline”、单工具覆盖 tech+chip 不重复、无自述时原表回退不变。
- **D1 已修**：`QDAgent.observation_corpus()` 是公开只读 facade，唯一语料生产仍为 `GroundingService._observation_corpus()`；`qd_bench` 与 `qd_dispatch_ab` 均直接调用公开口，删除 `hasattr(...)->""` 静默置空。完整原文仅供 run 后评测，不重新注入模型上下文。
- **D1 离线验收**：无模型宿主验证工具正文进入 corpus、用户正文/path 不混入；两个评测内部函数使用假 service/model 实跑，均保存同一非空 corpus，且与 empty-corpus 输入确实不同。未运行真实模型或 25 题，不以离线结果宣称质量提升。
- **集成验证**：瞬态/卡片、QDAgent、预算收尾、预选、D9/D1 相关组合共 **138 passed / 2 skipped**；`python -m compileall -q app/agent` 通过；两个评测脚本旧 `_observation_corpus/hasattr` 调用 grep 为零。

---

## 十、第三批 D5 / D8 / D18 / D22 修复记录（TraeCode / 2026-12-19）

- **D5 已修**：`_TAIL_PENDING` 增加完成回调清理与 `RLock`；回调弱引用 agent，并按 future 身份核对，旧 future 完成不会误删宿主的新收尾。完成 N 轮后 pending 表归零且 agent 可 GC；atexit 路径仍进入 `Future.result` 有界等待。没有删除 `_TAIL_INFLIGHT` 或改动 C3P/落库次序。
- **D18 已修**：`_evict_sessions_locked` 在同一锁、同一 LRU 淘汰点同步清除 `_qd_plan_flags`；测试确认 `_sessions/_session_locks/_skill_seen/_qd_plan_flags` 四表保留/淘汰一致。D38 的全局锁竞争另项处理，本批未扩大锁范围。
- **D8 已修代码真源**：`resolver.py` 所有 hit/partial/miss/delisted 直接取 `schema.VERDICT_SCORE`，点位未触及改为 miss=0.0；AST 禁止数值字面量，行为测试覆盖方向 hit/partial/miss 与 level miss。**历史已落库分数未被静默重写**，后续历史校准仍需按同一口径重算或版本化，目录外迁移未动。
- **D22 已修**：内层研判失败只返回 `ok=False/error/reason`，不再伪造 neutral/p_up=0.5/confidence=0；技能入口识别失败后复用现有标准 SkillResult 异常返回，不调用健康评估或 `build_skill_report`。测试确认无 direction/score/confidence。
- **验证**：生命周期/LRU/QDAgent/预算/verdict/双窗口/resolution/calib/技能失败契约组合共 **118 passed / 1 skipped**；`python -m compileall -q app/agent` 通过。真实模型未调用。

---

## 十一、明确缺陷收口记录（TraeCode / 2026-12-19）

> 用户最新口径：防止过度修复；明确缺陷优先，结构项共同分析后全部暂缓；D21 明确选择只补当前实产文案。本记录不把暂缓项写成已修。

- **D10 已修**：route 卡改挂 `plan_lint`；qd_agent 在 refs/goal/缺口解析后派发，并将与 F 锻造侧相同的 `_dedup_q/_refs/_qd_forge_gap` 传入。`lookup_forge` 使用完整 `forge_key(query, refs, gap)`，不再 query-only。行为测试证明查询键与锻造侧一致且区别于空 refs/gap 键。
- **D12 已修**：穿透异常以 `isinstance` 与 `RunStatus` 分类；用户停止/探针为 `interrupted` 并跳过 `_record_case`，其他穿透（含 LimitsExceeded/ModelQueryError/InfraError）为 `error`。`ERROR` 进入 `_ABNORMAL_RUN_STATUS`，trace/aftercare 仍必达；没有把 INTERRUPTED 错算模型异常。
- **D13 已修**：新增内部 `_rpc_once` 统一首次/重建重试的 RPC 生命周期；池化会话在 `_SESSION_LOCK` 内独立 +1/-1，结束按 session identity 递减。真实线程测试覆盖并发 `2→1→0` 和旧会话迟到结束不误减新会话；规格与代码质量审查均 PASS。
- **D15 子项已修**：建表锁改为 `threading.Lock`，连同等待和二次检查一起放入 executor 同步临界区；不再绑定事件循环，也不采用失败后重建异步锁的竞态方案。测试证明首次 DB 故障后可在另一个 `asyncio.run` 循环重试成功。`conn._conn` 仍需 `app/utils/db_postgres.py` 公开 raw/Composed cursor，未获目录外授权，保留未修。
- **D17 小项已修**：`message_queue.submit(timeout<=0)` 在启动 worker、派生 session、入队之前抛 ValueError；daemon/stop 窗口仍按既有边界登记。
- **D19 已修**：cli 的 ⚠、pack_lint 的 ✓/✗、llm 重试日志 ⚠ 改为 ASCII 标记；相关运行期字符串做实际 GBK 编码回归，中文正文保留。
- **D21 限定修复**：grounding 增加当前实产 `window truncated to fit budget` 行过滤，回归证明 footer 的 999999 不进入 corpus；按用户拍板不新增结构化快照通道，不宣称消除未来文案漂移。
- **D11 未扩展**：中断前子代理留下的每卡预算实验代码已全部撤回，仅保留 ledger 的 `depends: []` 死依赖清理。depends/budget/layer 的完整语义不在本轮擅自改变。
- **结构项暂缓**：D3 权重快照、D38 会话活跃预留、D4/D39 owner token + fail-closed、D20 重试/超时配置、D41 上下文预算均只完成根因和最小方案评估；用户选择全部暂缓。D4/D15-cursor 等目录外需求未施工、未绕道。
- **验证**：本批聚焦组合 **24 passed**；扩展组合（含 route/cards/QDAgent/budget/grounding）**73 passed**；`python -m compileall -q app/agent` 与 CI 同款 `python -m compileall -q app/ scripts/` 均通过。首次全量为 **2549 passed / 19 skipped / 5 xfailed / 5 failed**：其中目录外 scheduler `events` 缺失为已知问题；3 个 D5 测试因 SimpleNamespace 不支持 weakref 修正为可 weakref 宿主替身，1 个 smoke 因 `_label_hold(` 换行误报修正静态断言。修正后相关套件 **53 passed**。全量复跑最终为 **2553 passed / 19 skipped / 5 xfailed / 1 failed**；唯一失败仍是目录外既有 `tests/present/test_scheduler_imports.py`：scheduler 延迟导入 `app.market_cn.auto.events`，但目标无该契约名。按用户“快速结束、以免问题扩大化”要求停止施工，未修改目录外 scheduler/market_cn，未执行任何 git 命令。
