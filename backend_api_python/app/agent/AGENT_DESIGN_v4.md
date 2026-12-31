# QuantDinger Agent 设计文档 v4 —— 执行系统 × 条件化预测引擎

> **读本文前先看这三条**
> 1. **本包就是本文描述的执行系统**，现名 `app/agent/`（`app.agent.*`）；旧 agentcore 骨架已整体退役，本文不再描述。
> 2. **本文描述现状**（代码即文档），不写改动史；历史沿革查 git 历史或各模块头注。
> 3. **工具面一级域化 + preexec 退役**（v4 现行）：域 = `tools/<目录>` 名，零词典零声明；多工具取数走主循环 bash 脚本。详见 §3.3 / 附录 B。
> 4. **全流程细节（分支/子流程/外围/错误处理）见 `docs/AGENT_FLOW_v2.md`**（2026-12-30 核对版）——本文描述"是什么"，那份描述"怎么走"。
>
> **两编分界**
> - **上编 · 执行系统** = **现状**（代码即文档，描述今天跑着的东西）
> - **下编 · 条件化预测引擎** = **目标态**（含已落地与未落地的部分，§21 逐项标注进度）
> 两编的**接口**只有一处：上编产出「一次推理的留痕」，下编把它读成「一条可校准的经验」。
>
> **数字口径**
> - 标「实测」的为可复现基线（脚本 / smoke / bench / 报告存档）
> - 标「未实测」的一律不许当承诺（典型：§11.3 的 `ρ_pair`）
> - 未标日期的为设计事实（代码即文档）
>
> **引用纪律**：*行号只作线索，函数名才是锚*。本文给出 `文件:行号` 会因后续改动漂移，施工时以函数名 / 常量名为准。
>
> **本地即运行、不做 git 入库**（裁定见附录 B.2）；过程记录查各模块头注与 `.workbuddy/memory/`。
>
> **同步记录**
> - 2026-12-17 全面同步（署名：TeleAgent）：对照 12-14~12-16 战役代码实况更新——**P4-1 断路器 interceptor 化**（`breakers/` 七模块 + `run_context.py` RunContext 容器，`_execute_action_impl` 收敛至百行内）、**pack 层六件落地**（`domain_packs/finance/`：adapter/context_blocks/prompts/backtest_bridge/extractors/vocab，`chain/adapters.py` 已删）、**P4-4 weights 表拆分**（`qd_brew_state`/`qd_run_locks` 两新表）、**P0-2 span 级溯源**（`[tool#N]`/`[算式:…]` 标注协议 + verify_spans）、**P0-3 证据审查默认开 + verdict 结构化**（`parse_evidence_verdict`）、**watchlist 解耦**（`p_base` 冻结模型平移进 `chain/frozen_predict/`，技能去 AUC 打分）、**P1-1 钩子表 run_id 化**、**RunStatus 单源**（`chain/run_status.py`）、**观测度量骨架**（`chain/metrics.py` + `scripts/metrics_readout.py`）、**能力卡系统**（`cards/`，提智 Phase A+B 落地，详见 §3.16）。冲突处以代码为准。
> - 2026-12-18 同步（署名：TeleAgent）：对照 12-17 两份审计报告 + 12-18 优化方案（v3 代码核对版）更新——**四项 Critical 全修复**：CR-1 `store.upsert_weight` 签名统一（7 处调用补 `cur`，四层权重回写链复活）、CR-2 `run_agent` 直调路径登记 `_active` + `request_stop_run(run_id)` 精确自停（agent.py:377-392）、CR-3 `inject_context` 消费落地（pre_plan/pre_deliver 两口注入，qd_agent.py:1087-1094/1164-1174）、CR-4 anti_pattern 阶梯 level 决策（4 连 advise / 7 block / 10 disable，module.py:81-91）+ **H10 预算口径**（成本计数器按请求归零，回炉轮不放大 3 倍）；**证据审查 hold 改纯标注**（2026-12-18 用户裁定移除重写链，成功率 24% 的旧链已删）；**域门两路信号**（`_evidence_review_applies`：域词面 ∪ 工具域）；**技能检索别名+BM25 已落地**（skills_adapter.py:911，P1-4b 修别名硬编码）；**preselect/ 目录已并 plan/**（空域观测在 `plan/plan_stats.py`）；**QD_TOOL_CONNECT 四态单位**（tool/group/skill/capability，`plan/tool_groups.py`）。后续排期锚点见 `app_agent优化方案_20261218.md`（A1 快照/M7 轨迹库/G1 域包合同化优先）。冲突处以代码为准。
> - 2026-12-19 同步（署名：TeleAgent）：**K1 内核压平**——mimoagent 从 pip 依赖变为仓内 `app/agent/kernel/`（vendor @ `467f0a19`，MIT，`UPSTREAM_COMMIT` 随仓；上游 23.1k 行裁至约 3.2k 行；`requirements.txt` 去依赖、`pip uninstall` 后照常启动）。**QDAgent 只继承 `MimocodeAgent`**，六能力改 `Service(host)` 显式组合（`_tool_face`/`_plan`/`_guards`/`_qd_budget`/`_aftercare`/`_grounding`），`_CAPABILITY_MIXINS` metaclass 拼接删除；通知型事件与卡片共用 `kernel.hook.HookRegistry`（after_step 预算熔断先于卡片）。`upstream_compat.py` 删除、`mimo_boot.py` 改导入即引导；code 域归域（`domain_profiles/code.py`，coding 特判删除，工具按 `domain` 属性归组）。方案与实施状态见 `去mimoagent_内核自持方案_20261218_TraeCode.md`。同日 **K1 全量对账**（只修 test* 文件）：40 failed 逐条裁决——39 项测试过期/隔离已修（工具迁 kline_tools、模块退役守卫改写、ToolResult 形态归一、私有属性/卡系统隔离、口径迁移），5 项 P1-e 正样本标 xfail（grounding.py `_verify_formula` 被 12-18 覆盖回退，功能待恢复），**1 项真 bug 保留红**（`present/test_scheduler_imports.py`：scheduler 延迟 import 的 `app.market_cn.auto` 缺 `events` 契约名，修法在生产代码待用户裁定）。对账后全量 **2456 passed / 1 failed / 5 xfailed / 19 skipped**。冲突处以代码为准。
> - 2026-12-19 晚同步（署名：TeleAgent）：**K2 内核瘦身 + K3 混合动作/上下文外置已落地**（总纲 `内核重构_总纲_20261218_TraeCode.md`，K0~K3 批次）——① **K2**：内核行数硬门（≤1.5k）取消（实测保留循环/上下文/子代理边界语义需 3723 行，强压会变重写），改以「内核不反向依赖上层 + 无领域默认规则 + B0 边界行为回归」验收；`AntiHackGuard` 通用规则留 `kernel/antihack.py`，SWE/git/eval 规则迁 `runtime/antihack.py` 由 QDAgentConfig 显式注入；`AftercareService._finish_collector` 退役、`_spawn_tail` 唯一收尾 owner（异步收尾跨轮快照 `_snap` 修复竞态）；② **K3**：`runtime/artifacts.py` artifact 根（原子写+受限读取唯一原语，`read_artifact` 行游标/UTF-8 边界、拒二进制）；`code_call` 混合动作（`tools/code/code_call.py`，domain=common 常驻，子进程 `job_runner`+`_code_call_runner.py` 注入 `call_tool`，只走 ToolProvider 函数面、不开放 write/edit/bash）；预算/步数耗尽共用一次性无工具合成，新增终态 `step_wrapped`（RunStatus 9 终态）；③ 全量 **2491 passed + 1 目录外既有 scheduler 失败**，smoke 359/361；25 题非严格参照 67.1（历史 75.5），code_call 63/65 成功、nested=0。**B4 严格质量门禁状态 needs-verification**（缺 pre-B4 可执行快照与同模型受控 A/B，不得以 +3.7 或局部测试通过替代）。packs/stores（K4/K5）未落地。冲突处以代码为准。

> - 2026-12-20 同步（署名：TeleAgent）：**域路由层**（`domain_router.py`，路由/答复分离）+ **skill_state 中性层**（skill_registry/skill_events 自 chain/ 迁出，plan↔chain 隐藏反向依赖收口）+ **片段补丁**（`fragment_patch.py`，A1 用法微调经验挂片段，源文哈希失效）+ **skills 三技能删除**（strategy-debug/auto-backtest/stock-analyzer，仅余 market-screener/market-prediction/auto-agent）。v3（docs/）目录树同步。冲突处以代码为准。

> - 2026-12-23 同步（署名：TeleAgent）：**web_ref 卡（回炉外部方法参考，active）**——被打回时先上网搜一次方法参考喂给下一轮规划，薄壳 + `retrieve/web_ref.py` 唯一实现三路共用（路由降级预检索 / plan 判坏重规划 / 执行层回炉），`QD_WEB_REF` 一处管三路、参考≠证据不进溯源；**regime_winrate 卡（shadow，finance 专属）**——市况格子历史命中率规划前注入；**回评链路四步法**——`auto_evaluate` 新增 `chain/judgment.extract_pending`（LLM 抽 code/verdict/expect，宽松契约），判对错改 pnl 算术（无 LLM），样本入库技能逐票/对话批量双来源互斥；卡片 14→16。冲突处以代码为准。

> - 2026-12-27 同步（署名：TeleAgent）：**预选整体退役落地**（"del preplan" 提交）——`plan_prerun` 只剩 reset+域路由+续问内联，report selected/skill/plan_text/plan_mode 全空，工具交模型自选（Layer 1 目录 + search_resources/activate_tools）；§3.3 整节改写。**plan/ 瘦身 10→4 py**（tool_plan/plan_io/plan_cooc/plan_stats/tool_index/candidate_index 删除；prompts task_plan.yaml/tool_preselect.yaml 删除、wrapup.yaml 新增）。**maintenance JOBS**：plan_cooc 周级下线（共现权重失去调度触发），新增 **policy_brew**（卡片策略 LLM 迭代 overlay）+ **card_judge**（卡片裁判 correct 率定性）两个 daily job。**qd_deliver_repair**（12-26）：num_linter 命中后 validate→repair→revalidate 定向修复（QD_DELIVER_REPAIR，1 次 LLM，fail-open）。**kernel W-05**（12-26）：压缩后保留最近工具观测原文（单条 user 只读块，剥 context_usage 页脚）。**grounding**（12-24/26）：证据域只认子目录域、溯源门只在显式声明域生效、verdict 否定式/回声式「暂不判断」不再误判 hold。**权重 layer='tool'**（12-24 用户裁定）整体退役（五层现存：skill/factor/chain/domain/domain_calib）。**events.py** 成死代码（plan_cooc 退役后无调用方）。**交付核对恢复**（12-24 提智）：`task_spec` 恒空后以**问句确定性抽取**双源恢复「Idle 未覆盖 ⇒ 回炉」护栏（`domain_packs.wiring.deliverables` + 域门控，零 LLM；B1 12-26 改走组合根）。**no_progress 断路器**（12-26/27）：compact 豁免 + 短路时摘除工具面。**预算 AUTO 模式**（12-27 用户裁定）。**grounding span 千分位**（12-26）。**cards/registry switch.default 归一**（12-26）。**新工具**：ast_grep（code）、market_breadth（finance 盘中实时宽度）。route 卡重挂 pre_plan。冲突处以代码为准。
> - 2026-12-30 同步（署名：TeleAgent）：**对照 12-28~30 三提交（190 文件 +44k/-10k）全量同步**——① **plan report 预选时代字段整字段删除**（12-28 P1-1：selected/skill/plan_text/plan_mode/reference_skills/parsed/llm_selected 不再"恒空桩"，守卫测试锁"不得复活"；`_qd_task_spec`/`_qd_plan_flags`/`_qd_forged_name` 一并删，g 门删后修复 BM25 auto 段永不注入的行为缺陷，技能注入三路→两路）；② **events.py、chain/skill_forge.py、cards/route 整模块删除**（12-28 清死代码；skill_brew 发布改走 skill_registry.publish_skill_doc）；③ **代码通道**（12-28 裁定「取数一律写成代码」，12-29 落地，12-30 常开）：finance/sysctl/code 域 `TOOLS_VIA_CODE=True` → code_only 层，直调 `_code_channel_block` 拦截改道（无开关）；④ **Idle 即成功**（12-30 Codex 风格）：Idle+未覆盖不回炉，纠偏回归循环内建 observe→repair；update_plan 对齐 Codex（进度展示、不触发纠偏）；⑤ **预测契约链**（P0-5）：predict_* 五工具进 finance 面、prediction 卡五件套 pre_deliver+定向修复、交付时零 LLM claim 登记、概率对账（check_probability_grounding）与预测句豁免 hold；⑥ P0/P1 修复批：run_coro_blocking 专用线程 loop+停止位（P0-1）、plan_prerun 失败降级重建（P0-6）、实体解析降级转 clarify（P0-4）、RunState/TailSnapshot 收口（P1-3）、会话锁 inflight（P1-2）、warn-once+degraded 计数落 tmp/health.json（P1-5）、回评只认 factors.expect + qd_skill_feedback 影子链下线（P0-2）；⑦ snippet_batch/helper_guard 断路器 12-29 落地→12-30 随 Codex 风格裁定退役未接线；⑧ tools/knowledge 目录删除（顶层 15 py，递归 60）；snippet_batch/helper_guard 文件在 breakers/。tool_fail 保留 code_call 1 次修码重跑；runtime/workspace.py（Codex 风 run 级工作区）。**流程细节同步见 docs/AGENT_FLOW_v2.md（2026-12-30 核对版）**。冲突处以代码为准。

---

## 第 0 章 本文主张（记住这五句，可以不要本文其他部分）

1. **LLM 做理解和提取，量化模型做预测和排序** —— 这条从 v2 立到现在没有变过，v3 只是把它做实。
2. **不许 LLM 报概率** —— LLM 只产出结构化的**条件证据向量**；概率由「冻结基线 + 经验校准项」的定量聚合层给（红线 R1）。
3. **换 estimand，不换数据源** —— 别问「命中率高不高」，问「经验让概率动了多少、方向对不对」（Δp 配对符号检验）。
4. **对照臂不要花钱买，顺手拿** —— `p_base` 是冻结模型，对每一个被分析的标的本来就能算，Δp 零额外成本。
5. **先让闭环说真话** —— 标签脏（判定取价不落地、退市不单列）的时候，后面全是在脏标签上做精密统计。

---

# 上编 · 执行系统（现状）

## 1 设计思路

### 1.1 要解决的问题

Agent 模块是 QuantDinger 的智能决策核心：接收自然语言输入（个股分析、全市场筛选、策略诊断、交易确认、通用问答），在 **96 个工具**的面上收敛出当轮最小可用工具集，跑 ReAct 闭环，输出结论，并把可证伪的断言留档、T+N 用真实行情判定。

三个硬约束决定了后面所有的架构选择：

> 📌 **口径（v4 现行）**：QD 自建工具面（窄口径 = 工具 + 能力层）——注册表约 **90** 个，
> 必注入层 **8**（`CORE_TOOL_DOMAINS=("common","meta")`）/ 按需层其余；全量 schema 约 5 万字符量级。
> 数字随工具增删波动，**以启动实测为准，不以本文数字为准**（探针 `tmp/probe_design_drift_*.py`）。
> 结论方向不变：全量下发不可行 ⇒ 分级 + 工具目录（Layer 1）+ 多工具取数走脚本，是架构必然。| 约束 | 后果 |
|---|---|
| 工具面 **93** 个、全量 schema **55,366 字符**（窄口径含能力层实测；宽口径 10-17 快照 101 / 75,299） | 全量下发不可行 ⇒ 必须分级，且必须每轮现算 |
| 结论里的数字必须可溯源 | 需要 grounding gate（数字溯源拦截） |
| 用户会问"你上次说的对不对" | 需要追责四表 + T+N 真值判定 + 反哺行为 |

### 1.2 设计原则

| 原则 | 落地形态 |
|---|---|
| **最小工具面** | 分级下发 + Layer 1 目录 + 模型自选；必注入层 **8** 个 / 全量 **93** 个（窄口径，见 §1.1） |
| **fail-open 优先** | 空域有 core 工具链兜底、未激活直调就地激活、能力层补位；宁多不可断 |
| **可追责** | `decisions/claims/resolutions` 三表 + T+N 判定 + 权重反哺 |
| **只提示、不过滤** | 权重/历史表现只做 hint，不做硬过滤（硬过滤与 fail-open 冲突） |
| **澄清优先** | `resolvers/` 挂在取数之前，歧义先反问，不猜默认值 |
| **领域中立** | 域走配置表 `qd_domain_resolvers`，代码里没有 `if domain == 'finance'` |
| **先量化再决定** | 拿不准的先装观测计数器，不写自动调参逻辑 |
| **规则不在代码里** | 决策规则外置（yaml / 参考文档），代码只做客观计算 |
| **标准兼容** | Tool 完全兼容 **OpenAI Function Calling** 标准（JSON Schema 入参）；Skill 完全兼容 **Anthropic SKILL** 标准（`<目录>/SKILL.md` + frontmatter：**仅 `name`/`description` 置顶**，`version`/`tags`/`tools` 收进 `metadata`）。兼容性契约真源见 `skills/__init__.py`（2026-10-14 与 S3 对齐，旧文写 `name/version/description/tags/tools` 平铺为历史口径） |

### 1.3 四条关键取舍

1. **删掉自研编排**：旧版 StateGraph + 4 节点 + phase acceptance 全部删除，只保留 mimo 单 ReAct 循环 + 一个 `update_plan` 清单工具。
   ⚠️ 「单循环」≠「裸循环」：执行核实为 `QDAgent(MimocodeAgent)`，而 mimo 的 `MimocodeAgent` 本就自带 **`task` 子代理 / `actor` 并行子代理 / `compact` 模型触发压缩 + `<context_usage>` 预算感知 / AntiHack 拦截器 / 入参 schema 硬校验 / stray `<tool_call>` 恢复**。本项目的「自研」只加在：金融域工具面（**93**，窄口径见 §1.1；⚠️ 早期写 102、其后写 92/101 均为历史时点或宽口径数）、工具分级与预选、金融 prompt 层、`update_plan` 补挂、追责闭环三件、grounding 门；循环与上述原语全部沿用上游。
2. **分级是架构不是配置**：框架只在 init 算一次工具定义，我们 override `get_model_query_kwargs` 改成**每轮现算**，否则 `activate_tools` 激活了也不生效 —— 这是整套分层的前提。
3. **权重只提示不过滤**：硬过滤会让模型在真需要某工具时拿不到它。粒度也只到 domain —— resolutions 不带 tool/skill 归因，硬按 `user_query` 反推"当时用了哪几个工具"是伪精确。
4. **接入组件前先问"它要几次 LLM 往返"**：本地计算（权重提示 0ms / 实体解析 95ms）与一整轮 LLM 生成（结论格式化 11.7s）是两类东西，评审阶段就要区分，不能等用户说"变慢了"再归因。

---

## 2 拓扑

### 2.1 架构图

```
┌──────────────────────────────────────────────────────────────────────────┐
│                                用户层                                     │
│   Web UI(SSE)   │   CLI   │   Cron   │   message_queue                   │
└────────────────────────────┬─────────────────────────────────────────────┘
                             ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                            接入层                                         │
│  flask_app.py(SSE) ←→ message_queue.py(线程池) ←→ agent.py(run_agent 同步入口) │
│  agent.py 装配期 warmup_tool_face():把冷启动挪出消息路径                 │
│  cron 定时任务已迁出 agent：归 app/market_cn/scheduler.py（Task 注册表）   │
│  eval worker start_eval_worker():双调用点,模块单例+is_alive 防重入      │
└────────────────────────────┬─────────────────────────────────────────────┘
                             ▼
┌──────────────────────────────────────────────────────────────────────────┐
│              会话层:QDAgentService(有状态,按 session_id 复用)         │
│   resolvers/bridge.resolve()(在 _run_sync 内,歧义→短路反问) → _prefetch() │
└────────────────────────────┬─────────────────────────────────────────────┘
                             ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                   执行层:QDAgent(继承 MimocodeAgent)                   │
│  _run_inner 单循环:                                                      │
│   0 _steps_taken=0 / current_plan=None  ← 预算与计划都是 per-run         │
│   1 域路由 route_domains  ← reset + 路由 + 续问内联（预选已退役，工具交模型自选）  │
│   2 注入 now / tool_map / tool_availability 到 system_template           │
│   3 super().run()  → ReAct(每轮现算工具面 + 分层 fail-open)            │
│   4 空结果兜底(LimitsExceeded / Empty 分别处理)                        │
│   5 grounding_gate:数字溯源拦截 + 独立预算重试                          │
│   6 _plan_lint() 计划收尾轻校验(只告警)                                │
│   7 _spawn_tail(后台收尾):flush→intake 追责→C3P→案例留痕              │
└────────────────────────────┬─────────────────────────────────────────────┘
                             ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                            能力层                                         │
│  三级工具分级 │ 执行型技能子进程 │ RAG │ Skills │ Memory │ LLM │ Cron    │
└────────────────────────────┬─────────────────────────────────────────────┘
                             ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                            存储层                                         │
│  decisions/claims/resolutions(追责) │ qd_agent_weights(权重)             │
│  qd_agent_cases(案例记忆 + EV-1 载荷) │ pgvector(RAG) │ Redis │ JSONL     │
│  qd_agent_traces(执行追踪树;旧评估写路径已退役 O-2)                   │
└──────────────────────────────────────────────────────────────────────────┘
```

### 2.2 目录结构（实测）

```
backend_api_python/app/agent/
├── agent.py              # 统一入口 Facade(run_agent 同步入口 + 装配期 warmup + 触发 eval worker)
├── qd_agent.py           # ★ QDAgent:mimo 子类,全系统核心
├── qd_service.py         # 有状态会话服务(prefetch / 技能渐进式注入 / 会话去重)
├── flask_app.py          # Flask Blueprint(SSE)
├── cli.py                # CLI 入口
├── message_queue.py      # 统一消息队列(Flask/Cron 共用)
├── trace_collector.py    # TraceCollector → qd_agent_traces(root/skill/tool 三层)
├── mimo_boot.py          # ★ K1 压平后：导入即完成引导（日志收口 stderr + register_kernel_prompts），
│                         #   无 ensure_mimoagent() 可调——旧 pip 安装解析链已随压平消失
├── constants.py          # 全局常量单一事实源(AGENT_MAX_STEPS 等)
├── domain_registry.py    # 跨层分类学注册表（2026-10-14 精简：只留有消费方的 4 字段/4 API；
│                         #   数据域词典**单源**在 plan/domain_state.py::DATA_DOMAINS
├── log.py
├── domain_router.py    # ★ 域路由层(2026-12-19)：只做路由不答复；空域/闲聊主链无工具对话答
├── fragment_patch.py   # ★ 片段补丁(2026-12-19 A1)：片段用法微调经验，state/fragment_patch/*.jsonl
├── skill_state/        # ★ 技能治理中性层(2026-12-19)：skill_registry + skill_events（自 chain/ 迁出）
├── paths.py            # agent 子项目路径锚点（可迁移子项目：AGENT_ROOT / backend_root）
│
│   ── 能力服务文件（P3 拆分 + K2 显式服务组合，qd_agent.py 只留 run 主干）──
├── qd_config.py / qd_hooks.py        # QDAgentConfig（窗口/压缩口径）/ 会话钩子表
├── agent_config.py       # ★ 配置分组读口(12-28)：RouteConfig/ObserveConfig 等 from_env 单源，工具连接分组表（budget/observe…）
├── qd_guards.py / qd_budgeting.py    # 交易确认闸(action interceptor) / 成本记账+硬熔断
├── qd_plan.py / qd_tool_face.py       # 域路由+reset+续问内联（预选已退役）/ 工具注册·分层·激活
├── qd_aftercare.py / qd_grounding.py  # 收尾旁路（轨迹/追责/C3P/案例）/ 数字溯源门
├── qd_deliver_repair.py  # ★ 交付定向修复（12-26）：validate → repair → revalidate（num_linter 命中后）
├── ~~events.py~~           # ✗ 整模块删除（12-28：原 chain→plan 的 plan_cooc 重建通知，零生产者零订阅者；守卫测试断言不存在）
├── routing.py          # ★ 词面域路由中性层(2026-12-19)：自 chain/claims 下沉，plan/chain 共用
├── run_context.py      # ★ RunContext run 级状态容器(P4-1)：轮内态随容器走，回炉重置=新实例
├── qd_run_state.py     # ★ RunState 请求级运行态单一容器(P1-3，12-28)：唯一 RLock +
  │                         #   reset_for_run/reset_for_round 两入口 + TailSnapshot(frozen)
  │                         #   ——tail 收尾只读不可变快照，后台写 _qd_* 直接抛错（纪律强制化）
├── skills_adapter.py   # QDSkillAdapter：技能装载/渐进式注入/热刷新（agent.skills 单例）
├── models/             # K2 模型适配器（anthropic / openai_chat / openai_responses）
│
├── kernel/        [实测 3723 行] ★ K1 压平 + K2 瘦身的内核（2026-12-18/19）：vendor 自 XiaomiMiMo/mimoagent
│                         #   @ 467f0a19（MIT，UPSTREAM_COMMIT + LICENSE 随仓）；循环/step/工具基座/
│                         #   上下文压缩/模型/执行环境/子代理/计划工具等通用机制，零领域词；
│                         #   kernel 不 import 任何 pack/域代码；上游 23.1k 行裁切而来（方案
│                         #   去mimoagent_内核自持方案_20261218_TraeCode.md）
│   ├── agent.py / loop.py / step.py   # MimocodeAgent + step 循环（stray tool_call → FormatError）
│   ├── tool.py / errors.py            # BaseTool/ToolOutput/ToolException；FormatError/LimitsExceeded
│   ├── hook.py                        # HookRegistry——通知型事件总线（与卡片共用）
│   ├── model.py / env.py / antihack.py / content.py / context.py / protocols.py / log.py
│   ├── tools/                         # MimocodeToolRegistry + paths/prompts/read
│   └── caps/                          # compact / task / actor / plan_tool(UpdatePlanTool) / subagent / state
│
├── tools/        [60 py 递归]  工具层:顶层 15 + finance 31 + code 12 + sysctl 2（knowledge/ 目录已删）
│   ├── tool_discovery.py     # search_tools / list_tools / activate_tools(两级装载)
│   ├── skill_tools.py        # list_skills / read_skill / run_skill
│   ├── capability_tools.py   # search_capabilities / call_capability / list_capabilities
│   ├── memory_tools.py       # remember / recall
│   ├── format_utils.py       # 元工具 format_result(_MUST_HAVE,不进注册表)
│   ├── web_search_tools.py   # 元工具 web_search(AnySearch/DeepSeek 串行主力 + 博查/SearXNG 并行兜底)
│   ├── _base.py              # Tool ABC + ToolResult(含 metadata 槽,F16) + re-export(下划线=非工具)
│   ├── _provider.py          # ToolProvider 注册表(扫描/注册/查询；_domains 由目录派生)
│   ├── _schema_gen.py        # OpenAI schema + 「什么是工具函数」判据
│   ├── _serialize.py         # 结果序列化(TSV/紧凑 JSON/空值剥离)
│   ├── _fn_adapter.py        # FnToolAdapter:裸函数工具零改动适配 mimo BaseTool(F16:from_raw+metadata 合并)
│   ├── _observe.py           # 观测层:全系统唯一裁切点+唯一落盘点(落盘 tmp/tool_output、开窗、footer、台账 traces/tool_io)
│   ├── _availability.py      # 启动期工具可用性探测(进系统提示工具地图)
│   ├── finance/(31) code/(12) sysctl/(2)   # knowledge/ 已删（2026-12-28）
  │     ※ **tools/finance/ 新增 predict_tools**（12-28 P0-5 阶段 0：predict_tail_prob /
  │       select_tail_topk / predict_direction_prob / market_context_frame /
  │       domain_calibration / stat_mining_slices——预测概率从工具观测来，天然可溯源）
│     ※ **tools/code/（K3）**：code_call（混合动作，§3.17）+ bash/edit/glob/grep/write/code_tools
│       + **ast_grep**（12-27 AST 结构代码搜索，与 grep 双轨：文本/日志→grep，代码结构→ast_grep）
│     ※ **tools/finance/ 新增 market_breadth**（12-27 盘中实时宽度：大盘五档+大小盘分化+板块截面）
│     ※ **扫描规则(2026-10-13 P10)**:文件名以 `_` 开头 = 非工具模块,
│       扫描器天然跳过。取代已删除的 `_SKIP_FILES` 名单(曾有两份且实测漂移:
│       mcp 侧漏登记 availability ⇒ 自检函数被暴露成 MCP 工具)。
│       finance/ 下同样适用:_em_utils / _screener_config / _analysis_utils。
│     ※ **非工具模块已于 P10 改 `_` 前缀**(base→_base、availability→_availability);
│       本清单早期版本把新旧两个名字并列(base.py 与 _base.py)且 tool_discovery
│       重复列两次,是文档笔误,现已按实际目录订正为 14 个(含 __init__.py);
│       2026-10-14 归档 _pagination.py 后为 **13 个**。
│     ※ 预选管线已于 P9 迁出 tools/、2026-12-18 并入 app/agent/plan/，2026-12-24
│       随预选 LLM 整体退役（plan_prerun 只剩 reset+路由；plan/ 内 tool_preselect 等
│       旧模块保留为兼容面，不再有调用方）——它们不是工具，不该住在自发现目录里。
│     ※ mcp_bridge.py 于 P10 删除(从未接线:requirements 未声明 mcp、零启动入口)
│     ※ filesystem_tools.py 已退役;mimo 原生 lowercase 目录由基类注册
│     ※ **_pagination.py(444 行)于 2026-10-14 归档 del/deadcode_20261014/**
│        —— AST 复核(三形式 import + 全仓扫描 + 同名异物判定)确认全仓零引用。
│        目录树顶层随之 14 → 13。
│     ※ **finance/ 21 → 19（2026-10-16~18）**：`indicator_tools` 模块整体下线
│       （并入 `technical_analysis`，见 `_provider.py` 注释）、`backtest_tools`
│       两工具（run_backtest / get_backtest_history）被 `agent_*` 系列替代；
│       `auto_bt_tools` 同批新增（§5.3）⇒ 净 -4 工具、-2 文件。
│     ※ **finance/ 21 → 30（2026-12-08~20 新增 9 个）**：market_flow / screen_pool /
│       fund_flow_tools / chip_distribution / multiframe_tools / stock_rank_tools /
│       sector_analysis_tools / daily_analysis / eltdx_auction_tools（选股与资金面
│       工具面扩容；历史 21→19→21 的退役/恢复记录见上文，均为 10 月时点）
│       被**无记录恢复**（旧版原样回填，+6 工具）——证据见**附录 AN**；用户已裁定
│       **保留恢复、正式登记**（2026-10-19），目录树数字按现状同步，
│       `_provider.py` 相关注释已改为正式状态说明（预选退役后 tool_preselect 不再有调用方）。
│
├── capabilities/  ✗ 已整体移除（2026-12）：admission.json / loader / scanner 全删，
│                         #   工具注册改为纯目录扫描（_provider.scan_subdirectories：子目录名即 domain），
│                         #   「工具集域」与「工具来源层」不再混淆（get_domains 只认目录）
│
├── chain/        [43 py] ★ 追责 + 评估 + 权重闭环 + 条件化预测引擎(下编)
│   ├── claims.py             # 域判定 / 入库闸门 / Claim 提取(纯函数,零 LLM)
│   ├── intake.py             # record_decision 唯一入口
│   ├── account_store.py      # decisions/claims/resolutions 持久化
│   ├── resolver.py           # 阶段A 算数判定(含 delisted 单列)+ 阶段B LLM judge(默认关)
│   ├── weight_feed.py        # resolutions → qd_agent_weights(EMA 慢调,domain 粒度)
│   ├── weight_hints.py       # 权重**唯一消费口**(TTL 快照)
│   ├── evaluator.py          # 盘后 worker(旧评估 + 追责判定 + weight_feed + 日采集)
│   ├── label_spec.py         # ★ 持有期/bar_freq 口径单一真源(SCHEMA_VER=ls2)
│   ├── context_frame.py      # ★ C 类情境档案每日一帧(as_of/regime/vol_bucket/theme_heat)
│   │                         #   （2026-11-30 起生产源按名经 ToolProvider 取工具，不绑模块路径）
│   ├── sampler.py            # ★ 分层配额选股 pick_daily_universe(活跃60/中热25/低热+随机15)
│   │                         #   （2026-11-30 起同上；源缺失仍走既有 missing 通道，不炸链）
│   ├── collector.py          # ★ 日采集编排 run_daily_collection
│   ├── evidence.py           # ★ EV-1 证据向量构建 + 条件键 + R1 拦截
│   ├── aggregator.py         # ★ 定量聚合器 aggregate() + record_pair()(无 LLM)
│   ├── calibration.py        # ★ 条件校准与层级部分池化 fit_with_pooling / coef_usable（纯算法）
│   ├── calib_feed.py         # ★ P3 接线(2026-10-14)：pairs × resolutions → cells → β₀ → coefs
│   │     消费方 1：chain/c3p.py::_c3p_pipeline（aggregate 的 coefs 实参）
│   ├── frozen_predict/       # ★ 冻结基线模型（watchlist 解耦阶段 A，2026-12-16）：
│   │                         #   predict.py / model.py / pred_weights.json 自包含平移，
│   │                         #   c3p.p_base_of 走它（红线 R2：零经验信号 import）
│   ├── run_status.py         # ★ RunStatus 枚举单源（9 终态，K3 增 step_wrapped，qd_agent 主判定点收敛）
│   ├── metrics.py            # ★ 日更度量骨架 JSONL（aftercare 两采集点 fail-open 接线）
│   ├── adapter.py            # DomainAdapter 协议（get_daily_bars / kline_1d_tables 最小接口）
│   ├── domain_adapter.py     # 域 adapter 解析（pack 声明 + 默认回退）
│   ├── run_status.py / store.py / judge_stats.py / skill_brewer.py
│   └── （skill_registry / skill_events 已迁 skill_state/，2026-12-19 P3 中性层：plan 与 chain 共用、互不反向 import）
│   ├── stat_mining.py        # ★ ②统计层切片挖掘(2026-12-06,只读)：三元组切片 hit/lift/CI,数据不足自报
│   ├── maintenance.py        # ★ 盘后维护 runner(2026-12-06)：JOBS 登记+门控,EvalWorker 每轮调一次
│   ├── policy_brew.py        # ★ 卡片策略 LLM 迭代(12-21)：写 overlay 不改源码，删文件即回滚
│   ├── card_judge.py         # ★ 卡片裁判(12-21)：有注入 vs 无注入 correct 率定性，只降不升
│   └── ~~skill_forge.py~~     # ✗ 整模块删除（12-28：F 锻造发布链随预选退役后无人消费，route 卡亦删）
│   └── experiment_config.json # ★ ②统计层预注册配置(approved+wired 才生效)
│
├── runtime/       ★ K2/K3 运行支撑（packs → runtime → kernel 依赖方向的中间层）
│   ├── artifacts.py    # ★ K3：artifact 根——原子写 + 受限读取唯一原语（read_artifact
│   │                  #   行游标/UTF-8 边界字节游标，拒二进制；QD_OBS_SUMMARY_* 预算）
│   ├── antihack.py    # ★ K2：SWE/git/eval 域规则（通用 AntiHackGuard 在 kernel/antihack.py，
│   │                  #   由 QDAgentConfig 显式注入）
│   ├── env.py / model.py   # K2：执行环境/模型支撑上移
  │   ├── workspace.py       # ★ run 级工作区(12-29/30 Codex 风)：run_<id>/workspace/{data,scripts,out}，code_call cwd
  │   ├── artifact_view.py   # ★ read_artifact 窗口读取组件(12-29 自 tools/artifact_tools.py 下沉)：窗口/json_paths/同参重复熔断
│
├── retrieve/      ★ K2：工具+技能统一索引（两段式检索：域先验→域内 top-k→全局合并）
│   ├── index.py      #   名/别名/关键词(BM25)/历史成功率；常驻核心集不参与检索
│   └── web_ref.py    # ★ 外部方法参考唯一实现(2026-12-22)：仅剩执行层回炉一路（默认 off，12-24 用户裁定）
  │   └── web_search.py # ★ 联网搜索两段式引擎层(12-29)：AnySearch/DeepSeek 串行主力 + 博查/SearXNG 并行兜底，tools/web_search_tools.py 是模型可见工具壳
│
├── breakers/      [13 py] ★ P4-1 断路器 interceptor 化(2026-12-15)：`_execute_action_impl`
  │                           #   的判据抽成独立模块，调度体收敛至百行内
  │   ├── no_progress.py        # ② 无进展断路（同参指纹连续 N 次短路）
  │   ├── tool_fail.py          # ③⑥ 工具失败熔断两半归一（code_call 保留 1 次修码重跑，12-29）
  │   ├── bash_spiral.py        # ④ bash 螺旋三阈值阶梯（advise→block→disable）
  │   ├── swap_spiral.py        # ⑤ 换参螺旋（advise-only，code_call 话术指向胖调用）
  │   ├── spiral_replan.py      # run_skill 换参回炉闸（判死禁用 + 置回炉理由）
  │   ├── fabricated_entity.py  # ① 假造实体断路（run_skill 嵌 6 位码整会话未出现）
  │   ├── format_error.py       # ⑦ 参数级熔断（首败给 schema、二偏熔断）
  │   ├── methodology_gate.py   # 方法论轮门控（任务类型=方法论时拦域内数据工具）
  │   ├── skill_deviation.py    # 技能调用语句逐字偏离检测（首偏纠正、二偏熔断）
  │   ├── snippet_batch.py      # ✗ 12-29 落地→12-30 随 Codex 风格裁定退役未接线（文件保留）
  │   ├── helper_guard.py       # ✗ 同上（code_call helper 误用护栏）
  │   └── _env.py               # 阈值 env 读取单源
│
├── domain_packs/  ★ 域 pack 层（finance 六件，2026-12-15 落地）：pack.py 声明 +
│   │                         #   adapter/context_blocks/prompts/backtest_bridge/extractors/vocab；
│   │                         #   框架 prompts/ 无金融内容，金融居住点在 pack
│   ├── finance/              #   adapter.py(FinanceAdapter) / context_blocks.py(五注入块)
│   │                         #   / prompts/(market_rules.md+finance_discipline.md)
│   │                         #   / backtest_bridge.py(954 行桥) / extractors.py(A 股词表)
│   │                         #   / vocab.py(lhb 域词声明) / capability_scan.json
│   ├── pack_lint.py          # ★ 体检三面：契约(声明指向真实) / 依赖(不 import 框架私有)
│   │                         #   / manifest(pack.py 机器可读)
│   └── wiring.py             # ★ 组合根：PACK_BINDINGS 显式函数表（换 pack=改表一处）
│                             #   对外 blocks/resolve/require/scan_targets 四函数；
│                             #   域缺席 = resolve 返回 None → 调用方降级，不是 ImportError
│
├── cards/         [15 卡] ★ 提智能力卡（宿主钩子总线，详见 §3.16）
  │                           #   runtime.py(钩子总线) / registry.py(manifest 动态装载)
  │                           #   ledger / anti_pattern / num_linter / self_check /
  │                           #   memory_loop / failure_mining / fewshot / calibration /
  │                           #   eval_trio / prediction / termination /
  │                           #   actionable_error / caliber
  │                           #   + web_ref(回炉外部方法参考,默认 off) / regime_winrate(市况胜率,shadow)
  │                           #   ※ route 卡已整卡删除（12-28）；prediction 卡升级 v2：hooks []→[pre_deliver]
  │                           #     五件套齐备性拦截+定向修复（P0-5，active，finance）
│
├── skills/       [3 目录]  market-screener / market-prediction / auto-agent
│                           （2026-12-19~20 删除 strategy-debug / auto-backtest / stock-analyzer
│                             / auto-finance-query-stock；执行型技能仅余 market-screener）
├── exec/        [2 py]  ★ 子进程作业执行器（F26-D1，2026-10-18）：job_runner
│                         #   kill_tree(杀进程树)/run_job(墙钟+停滞看门狗)/touch_progress；
│                         #   bridge _kill_tree 已移交（留委托 seam），skill_run 经此出口
├── rag/          [7 py, 1314 行]  检索:BGE reranker + pgvector(PgVectorStore) + PG FTS + 聊天历史/关键词
│     消费方 3:agent.py(_build_retriever 四路线 / _build_reranker)、utils/case_memory.py、
  │     rag.knowledge.search_knowledge（12-28 起 knowledge 工具模块删除，检索改为可复用组件，
  │     经 code_call 按需 `from app.agent.rag.knowledge import search_knowledge` 调用）
│     ⚠️ 消费方**全用相对 import**(`.rag.X`) —— 只扫绝对形式会漏成"零引用"
│       (2026-10-13 差点据此把它误判死代码归档,见 §7.1 三形式判据)
├── memory/       [5 py,  672 行]  跨会话记忆 remember/recall;base + local/postgres/redis 三后端
│     消费方 4:agent.py:15、scripts/qd_bench.py、scripts/qd_dispatch_ab.py、scripts/qd_prompt_eval.py
│     ※ **redis_memory.py 曾被误判为死代码(2026-10-14 纠正)**:复核探针的**相对 import
│       解析在 `__init__.py` 上少剥一层** ⇒ 漏掉 `memory/__init__.py:8` 的
│       `from .redis_memory import RedisMemory` ⇒ 判成"零引用"并归档,结果
│       `import app.agent.memory` 直接 ModuleNotFoundError。**已回滚**。
│       事实:`RedisMemory` 在 `__init__.py` 的 `__all__` 里 —— 是包的**公开导出**,
│       不算死代码(工厂虽从不创建它,但导出契约存在)。要删须先改 `__init__` 并确认
│       仓外无人 import,属"降能力"操作,不在死代码清理范围。
├── utils/        [17 py] 共用件:budget / calibration / case_memory / grounding / grounding_anchor /
│                                 json_parser / jsonl_io / logger / mask / md_format / market_rules /
│                                 output_contract / delivery_coverage / env_helpers / prescan / text_match
│     ※ text_match.py（28 行，2026-11-28 R3 清账）：names_in_text 统一单源
│       （词边界判据，plan 两侧 re-export 原名）
│     消费方 28(**全包最大枢纽**):chain×4、qd_*×4、scripts×3、tools/finance×11、
  │                                 trace_collector、tests×3（tools/knowledge 已删，12-28）
├── resolvers/    [7 py] 实体/时间/复合解析 + 澄清优先(bridge 挂取数前,clarify 非空短路反问)
│     + domain_resolvers/stock.py（域 resolver，三处同名对齐单位 = 域名）
│     消费方 2:qd_service.py(296/451/454/467)、scripts/qd_smoke.py
├── audit/        [2 py] TraceAdapter 执行留痕(root/skill/tool 三层)
│     消费方 1:qd_agent.py 顶层导入，按 `trace_enabled` 实例化
├── plan/         [4 py] ★ 规划层（2026-12-24 预选退役后瘦身：tool_plan/plan_io/plan_cooc/
│   │                        plan_stats/tool_index/candidate_index 已删，只余域装配三件）：
│   ├── domain_state.py   # 域三表/装配/锚点/闸门（域从注册表派生）
│   ├── catalog.py        # 目录呈现/缩目录/技能目录/分级
│   ├── tool_groups.py    # T7 组注册表（QD_TOOL_CONNECT 四态单位）
│   └── __init__.py       # 装配单点 _assemble_domain_tables
├── scripts/      [16 py]  qd_smoke.py(回归) / qd_bench.py(五维跑分) / qd_prompt_eval.py /
│                         exp_grind.py(T+N 驱动器) / skill_run.py(执行型技能子进程) / metrics_readout.py 等
├── cron/         ✗ 已整体迁出（2026-12 前后）：定时任务归 `app/market_cn/scheduler.py`
│                         #   （Task("realtime_snapshot"/"dragon_pools"/"fast"/"slow"…)），agent 侧零 cron 代码
         消费方:qd_plan.py、qd_tool_face.py、qd_aftercare.py、scripts/qd_smoke.py、tests/*。
├── **qd_agent.py 的 P6 拆分产物**(执行核按职责拆开,不是散落的杂物):
│   ├── qd_tool_face.py       # 工具面 get_model_query_kwargs(每轮现算)/ 启动期预加载
│   ├── qd_plan.py          # 域路由+reset+续问内联（预选已退役）+ F25 阶段机
│   ├── qd_aftercare.py       # _spawn_tail(后台收尾)/ _intake_accountability / _record_case
│   ├── qd_budgeting.py       # _account_budget 成本记账
│   ├── qd_grounding.py       # grounding gate 数字溯源 + 证据审查 verdict
│   ├── qd_guards.py          # 观测型守卫
│   ├── qd_hooks.py           # 生命周期钩子（**run_id 主键** + session 回退；中断探针/_UserInterruptError 模块级）
│   ├── qd_config.py          # 配置与常量(CORE_TOOL_DOMAINS / _context_window)
│   ├── run_context.py        # ★ RunContext 容器（P4-1 步 0：run 级断路器状态收容器，跨轮污染根治）
│   └── skills_adapter.py     # 技能加载适配
│   ※ ⚠️ §2.3/§4.1 早期版本把这些方法一律记在 `qd_agent.py` 名下 —— 那是**拆分前**
│     的写法。以函数名为锚、以本清单为落点;`qd_agent.py` 现只保留 `execute_action`
│     (分层 fail-open)与 run 主干。
│   ※ **LLM 出口的位置变迁**：P2 删掉旧自建 `llm/` 包（原 7 个文件）→ 出口唯一化到
│     `app.agentcore.llm` → **2026-10-13 P15 迁回本包**，现为 `app/agent/llm.py`
│     （301 行，详见 §3.10 订正）。
│     ⚠️ 注意区分两个不同东西：被删的是**旧自建 `llm/` 子包**（`LLMFactory` /
│     `QDSkillAdapter` 那套）；现在的是**单文件 `llm.py`**（mimo models 驱动的
│     `complete`/`acomplete`/`resolve_provider`/`LLMResponse`）。同名不同物。
├── prompts/      提示词外置（2026-10-14 全量收口；loader=prompts/__init__.py）
│                 qd_core_base.txt / qd_system.txt / skill_brew.txt
│                 skill_revise.md / wrapup.yaml（12-24 新增，收尾合成提示词）
│                 evidence_extract.md / verdict_judge.md / skill_engineer.yaml
│                 （task_plan.yaml / tool_preselect.yaml 随预选退役删除）
├── scripts/      [6 py + 2 yaml]  qd_smoke.py(回归 259 项,2026-10-22 实测 40 passed/2 skipped;旧记 258/257/256)/ qd_prompt_eval.py + yaml(10 任务/35 断言)/
│                                  qd_bench.py + yaml(25 题;F19 加 selftest/--num-rollouts)/ qd_dispatch_ab.py / skill_run.py / weekly_panel.py
└── traces/, data/, tmp/   辅助目录
```

> **存活判定方法**：`grep -rnE "^\s*(from|import)\s+app\.agent\.<pkg>\b"` 排除包内自引用。
> ⚠️ **必须同时覆盖三种 import 形式**（2026-10-13 P17-b 踩坑实录）：
> ① `app.agent.x` 点号连写；② `from app.agent.x import y`；③ **相对 import**
> `from .rag.retriever import X`（要按文件所在包解析成绝对模块名）。
> 只扫 ①② 会把包内相对引用漏成「零引用」——`app/agent/rag/`（6 个文件引用）与
> `app/agent/audit/`（1 个）曾因此被误判为死代码、差点归档进 `del/`。
> 旧版此处写「本包统一用**裸名** import（`from chain.store import ...`）」——
> 那是 **P5 之前**的写法，现活代码 0 处，判据已随 P5 改为 `app.agent.*`。

### 2.3 核心文件职责速查

| 文件 | 职责 | 关键点 |
|---|---|---|
| `qd_agent.py` | 执行核（**K1 后：只继承 `MimocodeAgent`**，六能力 Service 显式组合） | `execute_action` 分层 fail-open 留在本文件；**P4-1 后 `_execute_action_impl` 只剩拦截器调度**（pre-gates 有序 → super 执行 → post-observers 有序，判据全在 `breakers/`，93 行内）；`get_model_query_kwargs` 拆到 `qd_tool_face.py`、`_maybe_preselect_tools` 拆到 `qd_preselect.py`、收尾三件拆到 `qd_aftercare.py`（落点见 §2.2）；**`_CAPABILITY_MIXINS` metaclass 拼接已删**（六 mixin → 六 Service，通知走 `kernel.hook.HookRegistry` 与卡片同表） |
| `kernel/` | 压平+瘦身的内核（K1+K2，2026-12-18/19） | vendor 自 mimoagent @ 467f0a19（MIT）：循环/step/工具基座/压缩/模型/环境/子代理/计划工具；零领域词、不 import pack/上层；**行数硬门（≤1.5k）已取消**——实测保留边界语义需 3723 行，验收改「依赖方向 + 无领域默认规则 + B0 行为回归」；`UPSTREAM_COMMIT` 随仓，上游跟进走三方 diff（方案 B5） |
| `runtime/` | 运行支撑（K2/K3） | `artifacts.py`（artifact 根：原子写+受限读取唯一原语，`read_artifact` 行游标/UTF-8 边界、拒二进制）；`antihack.py`（SWE/git/eval 域规则，通用 guard 在 kernel/ 由 config 注入）；`env.py`/`model.py` 支撑上移 |
| `retrieve/` | 工具+技能统一索引（K2） | `index.py`：名/别名/BM25/历史成功率；两段式检索（域先验→域内 top-k→全局合并），常驻核心集不参与检索；检索 fail-open（不确定→扩候选集） |
| `tools/code/code_call.py` | 混合动作（K3） | `code_call`（domain=common 常驻）：组合计算/批处理走代码段；子进程 `job_runner`+`_code_call_runner.py` 注入 `call_tool`，只走 ToolProvider 函数面（不开放 write/edit/bash）；产物全落 artifact |
| `breakers/` | 断路器模块组（P4-1，七段判据） | 每 breaker 独立单测（构造 action 直测）；文案常量逐字锁；短路序有源码序守卫测试；`RunContext` 容器收 run 级状态 |
| `domain_packs/finance/` | 金融 pack 六件 | adapter（取数）/ context_blocks（注入块）/ prompts（域规则 md）/ backtest_bridge（回测桥）/ extractors（A 股词表）/ vocab（域词）；`pack_lint` 体检 + `wiring` 组合根 |
| `cards/` | 提智能力卡（§3.16） | manifest 动态装载 + CardRuntime 钩子总线；shadow 观测/active 应用二分；单测 `pytest app/agent/cards -q` |
| `qd_tool_face.py` | 工具面 | ★ override `get_model_query_kwargs` **每轮现算**工具面 —— 整套分层的前提；工具面启动期预加载 |
| `qd_aftercare.py` | 收尾三件 | `_spawn_tail`（后台收尾总入口，QD_TAIL_ASYNC 异步）→ `_intake_accountability`（追责入库）→ `_c3p_pipeline` → `_record_case`（经验留痕） |
| `tools/_provider.py` | 工具注册与扫描 | 扫描判据：文件名以 `_` 开头即跳过、`pubfunc + docstring` = 工具；`_domains`（工具→域）由目录扫描派生，是预选域表的唯一输入 |
| `plan/domain_state.py` | 域装配 | `init_domain_tables`：按注册表目录分组派生域→候选表；`detect_domains` 恒返回 `[]`——词面路由退役，域判定唯一事实源 = 路由 LLM（`domain_router`） |
| `plan/tool_groups.py` | T7 组注册表 | ★ 2026-10-17 新增：data 组成员**从 `DATA_DOMAIN_TOOLS` 派生**（单一事实源）；展开规则 = 单项优先、组间冲突 `disabled` 最严格胜出；**coding 特判已删**（工具 domain 属性统一归组，kernel 工具 domain="" ⇒ "kernel"） |
| `tools/skill_tools.py` | 技能读写 + 执行分发 | `read_skill` 读方法论；`run_skill` 跑流水线（子进程） |
| `scripts/skill_run.py` | 执行型技能子进程入口 | 白名单注册表 + fn 白名单 + 参数校验 + 超时击杀 + 产物落盘 |
| `chain/claims.py` | 追责抽取 | 纯函数；闸门判不出来就拦（宁漏不脏） |
| `chain/label_spec.py` | 口径真源 | 持有期单位恒为**交易日**；`hold_days` 严格 / `resolve_hold_days` 宽松（全项目唯一兜底处） |
| `chain/weight_hints.py` | 权重消费 | TTL 600s 快照；**务必经此入口读权重** |
| `resolvers/bridge.py` | 澄清 / 实体解析 | 挂在取数**之前**；clarify 非空即短路反问 |
| `qd_service.py` | 会话与预取 | 技能渐进式注入 + 会话级去重 + 执行型技能分发卡片 |
| `utils/case_memory.py` | 案例记忆（CBR） | `record_case` 写入 / `retrieve_cases` 检索 / `backfill_by_root` 延迟回填；`incorrect` 硬排除、pending 降权 |
| `plan/preselect_cooc.py` | 预选共现权重（K） | 缺数据/样本<50/异常一律退回原序（冷启动与纯启发式 bit 级一致）（P9 已从 `tools/` 迁出） |
| `scripts/qd_bench.py` | 能力级跑分（C） | coverage/grounding/claims/structure/human 五维确定性打分 |

---

## 3 逻辑结构

### 3.1 执行核：mimoagent（已 vendor 进 `kernel/`）

> **2026-12-18 K1 压平 + 12-19 K2 瘦身**：上游 `mimoagent`（XiaomiMiMo/mimoagent @ `467f0a19`，MIT）已从 pip 依赖
> **压平进仓**为 `app/agent/kernel/`——vendor + 按域裁切 + 分层装配去 mixin（方案：
> `去mimoagent_内核自持方案_20261218_TraeCode.md`；总纲 `内核重构_总纲_20261218_TraeCode.md`）。
> 上游 23.1k 行裁到 **实测 3723 行**（K2 修订：原 ≤1.5k 硬门取消——保留循环/上下文/子代理
> 边界语义需 3723 行，强压会变重写；验收改「依赖方向 + 无领域默认规则 + B0 行为回归」）；
> `requirements.txt` 不再含 mimoagent，`pip uninstall mimoagent` 后照常启动。
> 循环边界行为（FormatError 恢复 / stray tool_call / compact 时机 / limits）**全部沿用上游原实现**——
> 只裁不重写；`UPSTREAM_COMMIT` + LICENSE 原文随仓，上游跟进走三方 diff（方案 B5），禁止整包覆盖。
> **K2 antihack 分离**：通用 `AntiHackGuard` 留 `kernel/antihack.py`，SWE/git/eval 域规则迁
> `runtime/antihack.py`，由 `QDAgentConfig` 显式注入（默认/dict/基类实例/显式空规则均有边界测试）。

**事实（读 kernel 源码得出）**：

| 位置 | 行为 |
|---|---|
| `kernel/agent.py` | `MimocodeAgent`——QDAgent 唯一基类；循环骨架 `run() → (status, message)` |
| `kernel/loop.py` / `kernel/step.py` | step 循环 + stray `<tool_call>` → `FormatError` 续跑 |
| `kernel/tool.py` | `BaseTool` / `ToolOutput` / `ToolException` 工具基座 |
| `kernel/errors.py` | `FormatError` / `LimitsExceeded` / `TerminatingException` 异常语义 |
| `kernel/hook.py` | `HookRegistry`——通知型事件总线（与卡片共用，`CardRuntime` 持有） |
| `kernel/model.py` | `get_model` / `TokenStats` / `OpenAIChatModel` |
| `kernel/env.py` | `get_environment` 执行环境 |
| `kernel/caps/` | `compact`（模型自触发压缩）/ `task`（子代理）/ `actor`（并行子代理）/ `plan_tool`（`UpdatePlanTool`）/ `subagent` / `state` |
| `kernel/tools/` | `MimocodeToolRegistry` + paths/prompts/read |

- **框架不做任何工具筛选/预选/检索**，选谁完全交给模型。
- 包内无 tool search / 按需激活 / 延迟加载（我们自己在 `tools/tool_discovery.py` 补的）。
- **我们能做分层的关键**：override `get_model_query_kwargs` 改成每轮现算。

**继承链（实测，仓内 kernel）**：`BaseAgent → DefaultAgent → MimocodeAgent → QDAgent`——
**QDAgent 只继承 `MimocodeAgent`**，六个能力以 `Service(host)` 显式组合
（`qd_agent.py:215-220`：`_tool_face`/`_plan`/`_guards`/`_qd_budget`/`_aftercare`/`_grounding`），
**`_CapabilityMeta` / `_CAPABILITY_MIXINS` metaclass 拼接已删除**；服务只持宿主引用，
不留空 mixin 壳或 `__getattr__` 动态转发。构造/同步决策不依赖 MRO：
`super()._build_tool_registry` 注入 ToolFace、`super().run` 注入 Grounding 重写轮。

- `BaseAgent`：循环骨架；`run() → (status, message)`；状态 `Idle / LimitsExceeded / ModelQueryError / InfraError`；**空回复也抛 `LimitsExceeded("Empty assistant response")`**；`self.messages` 跨 `run()` 复用（多轮）。
- `DefaultAgent`：**并行工具调用**（`tool_parallel_workers=8`）；**observation 中截断**（`max_observation_length`，`truncate_middle`）；`wrap_up_hint`（上下文预算催收）；`ActionInterceptor` 预派发钩子；**异常 outcome 追加恢复纪律**（`tool_error_discipline`，2026-12-19 P2-b：仅 `NonTerminatingException` 非 `FormatError`、每步至多一次；`success=False` 的 dict 仍归 breakers/tool_fail）。
- `MimocodeAgent`（**本项目实际基类**）：MiMo-Code lowercase 目录（`bash/read/write/edit/grep/glob/task` + 可选 `actor`/`compact`）；`task` = 子代理（`step_limit=500`，登记进父 agent 的 `subagents`）；`actor` = 并行子代理；`compact` = **模型自触发压缩** + `<context_usage>` 页脚（上游默认窗口 **1,000,000**）；`AntiHackGuard` 以 interceptor 形态挂载（上游默认关）；`_parse_tool_call` 做**入参 schema 硬校验**；`step()` 检测 **stray `<tool_call>`** 转 `FormatError` 续跑。
- **裁掉未搬**：CLI/TUI 入口、docker/e2b/远端环境、多 provider 模型、codeagent/codex、dataset/grader/rollout（评测走自建 `scripts/qd_bench.py` 三尺）。

**框架给了、本项目用没用/改没改口径的原语**：

| 框架原语 | 本项目处置 | 依据 |
|---|---|---|
| `task` 子代理 / `actor` 并行子代理 | `task` 进必注入；`actor` 默认降级为按需 | `qd_agent.py` |
| **2026-12-19 对账补充** | `task` 实为任务账本，不是子代理；唯一同进程子代理是 `actor`。其通用角色资产已收归 `kernel/caps/prompts/`，`operation.tools` 支持父代理可用工具白名单，explore 仍只能收缩只读面。 | `kernel/caps/actor.py` / `subagent.py` |
| `compact` + `<context_usage>` | 沿用；并把窗口从上游默认 **1M** 改回**真实窗口** | `qd_agent.py` |
| `wrap_up_hint` | **关**（避免与 `<context_usage>` 双重催收） | `qd_agent.py` |
| `AntiHackGuard` | **显式开启**（上游默认关） | `qd_agent.py` |
| `compaction_summary_prompt` | 换成金融域压缩纪律 `_QD_COMPACT_NOTES` | `qd_agent.py` |
| `max_observation_length` | 继承 Mimocode 的 `0`；项目另建 `tools/pagination.py` + `QD_MAX_OBSERVATION_CHARS` | `MimocodeAgentConfig` |
| `execute_action` | 项目**覆写**（探针 + 分层 fail-open） | `qd_agent.py` |
| dataset / grader / rollout | **未用**；评测走自建 `scripts/qd_bench.py` 三尺 | §3.13 |

⚠️ 因此旧口径「只保留 mimo 单 ReAct 循环 + 一个 `update_plan`」**低估了框架**：子代理 / 压缩 / 预算感知 / 反作弊 / schema 校验都是**上游原语**，本项目是「继承 + 域增强」而非"从零搭循环"。不写清会被后人当成自研件重复造。

**`execute_action` 内部结构（P4-1 interceptor 化后）**：`_execute_action_impl` 只做调度——

```
中断探针（probes，_UserInterruptError isinstance 契约）
→ pre-gates（有序短路）: ①假造实体 → 方法论门控 → 技能偏离 → ②无进展 → ③工具失败熔断预检
→ super() 执行（分层 fail-open：未激活直调就地激活）
→ post-observers（有序）: ⑥失败登记/禁令 → ④bash 螺旋 → ⑤换参螺旋 → run_skill 换参回炉闸
```

- 七段判据全在 `breakers/` 独立模块（no_progress / tool_fail / bash_spiral / swap_spiral / spiral_replan /
  fabricated_entity / format_error / methodology_gate / skill_deviation），状态收 `RunContext` 容器（`run_context.py`，
  run 级构造、轮末销毁——顺带根治跨轮污染）；`banned_tools` 属 run 级生命周期留 agent 属性。
- 短路序有源码序守卫测试（`tests/test_p4_1_breaker_order_20261215.py`）；每条 breaker 文案常量逐字单测。
- 换参回炉（2026-12-17）：`run_skill` 同名换参连续 K 次 ⇒ 判死禁用该技能 + 置 `_qd_force_replan` 回炉理由，
  已禁用技能直接拒；bash 末级 disable 同样补置回炉理由（`_note_bash_kill_replan`）——断路不止于拦，还驱动重规划。

### 3.2 工具面：三级分级 + 分层下发 + 按需降级

> ✅ **2026-10-17 对齐代码**（本节数字按当日实测重写；历史快照见附录 Z）。
> 改动实质：分层不再裸读 `QD_ON_DEMAND_TOOLS`，改由 **T7 四态推导链**产出（见本节末）。
> ⚠️ **2026-10-18 口径分流**：10-17 的 **101 / 15 / 86** 是**宽口径**
> （`connect_state_counts`，含 mimo 原生工具）；本节计数 10-18 起改以**窄口径**
> （QD 自建工具面，探针 `probe_design_drift` 可复现）为准：**95 / 11 / 84**。
> 宽口径数仅作 10-17 留档、不参与判定（§1.1 口径注、附录 Z 2026-10-18 更新）。

| 级 | 定义 | 实测（窄口径，2026-10-22） |
|---|---|---|
| **一级 必注入** | `tools/` 顶层中 `common`+`meta` 域（宽口径另计元工具/`update_plan`/mimo 原生） | **8** |
| **二级 域内** | `tools/finance`（+ `tools/code` / `tools/sysctl`；knowledge 域已删，12-28） | 域内优先 |
| ~~三级 能力层~~ | ✗ `capabilities/` 已整体移除（2026-12）：准入制退役，注册纯目录扫描 | |

- 注册表总量 **93**（必注入 **8** / 按需 **85**，窄口径）；宽口径（叠加 mimo 原生）10-17 快照为 **101**（必注入 15 / 按需 86）。与附录 Z 早期快照（92 / 21 / 71）的差异见该表。10-19 的 89 → 95 为附录 AN 无记录恢复事件（2026-10-19 用户裁定：保留恢复、正式登记）；**10-21 的 95 → 96 为附录 AO 的用户补丁（新增 `get_price_stats`，有记录）；10-22 的 96 → 98 为 v52 统一发现口新增两个 common 工具（附录 AP2）；10-22 的 98 → 93 为旧 5 发现动词从 LLM 工具面摘除（附录 AP.5，实现保留为内部 API）**。
- **T2 起的默认降级**：`QD_ON_DEMAND_TOOLS` 默认 **8 个**（`actor,run_skill,task,edit,read,write,glob,grep`）——
  mimo 原生编码家族实测 30 次工具调用里 0 次被业务用到，白付 9,673 tok/轮（占必注入体积 77.5%）。
- **"域内优先"的三处落实**：① `build_catalog_grouped` 目录分两段、能力层垫底；
  ② lint **R0 能力层让位**；③ `apply_lint(capability_names=)` 排序垫底。

> ✅ **① 已于 2026-10-13（P14）修回**。此前它是**代码缺陷**（非设计问题）：
> `qd_plan.py` 调 `build_catalog_grouped(defs, dom_names, [])` **第三参传空**，
> ⇒ 能力层不进预选目录，只在末尾拼一行"另有 N 个"的计数指针。
> 这是 2026-10-11「目录瘦身」时改的，未同步本文。
>
> **为什么必须修回（不只是"优先级退化"，是功能性断裂）**：`PRESELECT_SYSTEM`
> 明写「某条交付信息在候选目录里找不到对应工具，就在 deliverables 里删掉它」。
> 能力层是**域内无覆盖时的唯一兜底**，指针行只报数量、不列名字 ⇒ 模型既无法按名
> 调用，也会把只能由能力层支撑的交付要素整条删掉。**不可见即不可用。**
>
> ②③ 在缺陷期间仍生效，故线上表现为"能力层几乎选不中"而非"完全不可用"。

> ⚠️ **能力层目录已做「组面折叠」（2026-10-17，O2 残留）**：40 行全列 ⇒
> 「capability（N 个）…例：代表 6 个 + `list_tools(domain='capability')` 检索指针」。
> P14 的不变量（代表名可见 + 兜底可达）因此保住，同时目录不再随能力层 O(N) 增长。
> `QD_PRESELECT_CAP_FOLD=0` 回退全列。

**T7 分层推导链（2026-10-17 接线；此前 `QD_TOOL_CONNECT` 是零消费方哑炮）**：

```
config 基座     on_demand_tools ∈ 名单 ⇒ deferred，否则 resident
QD_TOOL_CONNECT 覆盖（组级条目先经 plan/tool_groups.expand_overrides 展开）
能力层总闸       QD_CAPABILITIES=0 ⇒ 整个 capability 域 disabled
resident 既有规则 extra_core / 非 FnToolAdapter / CORE_TOOL_DOMAINS ⇒ core
```

- **四态**：`resident`（常驻）/ `deferred`（注册但延迟暴露）/ `disabled`（不注册、
  **直调回退仍放行**，见 `execute_action` fail-open）/ `capability`（第四态，专指能力层）。
- **组注册表单一事实源**：`plan/tool_groups.py` 的 data 组成员**从
  `DATA_DOMAIN_TOOLS` 派生**（不另维护名单）；展开规则 = 单项优先、组间冲突
  `disabled` 最严格胜出。
- **fail-loud**：非法 state 值 → ERROR 日志 + 登记 `tool_connect_invalid()` + 忽略该条
  （**不 raise**：这是请求级运行时读取；也**不许静默兜底**成 resident）。
- **热生效载体**：`_apply_tool_connect()` 挂在 `reset_run_activation()`（每 run 调用）⇒
  改 `QD_TOOL_CONNECT` 后**下一 run 即生效，无需重启进程**。
- **口径唯一**：`trace_collector.tool_face_snapshot` 带 `connect_state_counts`
  （四键）/ `disabled_count` / `deferred_count` / `connect_invalid`。
  ⚠️ **状态计数 ≠ 层计数**：`connect_state_counts` 是声明视角；`deferred_count` 是
  面视角（resident 态但按 `CORE_TOOL_DOMAINS` 规则落入按需层的子域工具也算）。

**按需降级旋钮**：`QD_ON_DEMAND_TOOLS`（默认 8 个，见上）可把必注入工具降级为按需。
`QD_TOOL_CONNECT` 可按单个工具/按组覆盖（更细，见上）。降级后仍拿得到，三条兜底：

1. **分层 fail-open**（`qd_agent.py::execute_action`）：已注册但未激活的工具被直调时**就地激活放行**，不会 `Unknown tool`；
2. **工具预选目录由 `_on_demand_names` 构建** ⇒ 相关任务首轮就能被点名激活，不产生"search→list→activate"三轮发现；
3. **`qd_system.txt` 的"重活分发"小节直接点名 `run_skill`** ⇒ 模型知道名字。

> ⚠️ 因此 `qd_system.txt` 里**不能**写"未激活直接调用会失败" —— 那是旧文案，与 fail-open 相反，会让模型绕回三轮发现。

### 3.3 外部 plan（规划层）：域路由 + 工具自选（预选已退役）

> **v4 现行（2026-12-24 预选整体退役，"del preplan" 提交后）**：
> ① **预选 LLM（点名工具 → 确定性 lint → 直接激活）已退役**：`qd_plan.py` 头注明写「工具面归模型自选」——`plan_prerun` 只剩 **reset + 域路由（`route_domains`）+ 续问内联**；报告里的预选时代字段 `selected`/`skill`/`plan_text`/`plan_mode`/`reference_skills`/`parsed`/`llm_selected` **已整体删除**（2026-12-28 P1-1：删字段而非留恒空桩），reason="模型自选工具"。`QD_PLAN_TOOLPRESELECT` 开关与 `_run_external_plan` 一并删除。
> ② **工具面归模型自选**：Layer 1 目录（`qd_tool_face.tool_directory_summary`，必注入 common + 按需域「名称 + 一句话描述」，`QD_TOOL_DIRECTORY`/`_MAX`(80)/`_DESC`(60)）+ `search_resources` / `activate_tools` 由模型自行激活；未激活直调 fail-open 就地激活。
> ③ **域 = `tools/<目录>` 名，一级**（finance/knowledge/schedule），注册表扫描即得——零词典、零工具级声明；新增领域 = 新建目录放工具文件，框架代码零改动。**域判定的唯一事实源 = 路由 LLM（`domain_router.route_domains`）**，`detect_domains` 恒 `[]`；域三表由注册表派生（`domain_state.init_domain_tables`，fail-open）。
> ④ **技能依赖合同保留**：SKILL.md frontmatter `tools:` 加载期对注册表强校验（§3.4）；技能注入为 `_rank_skills` **两路**汇总裁定（① 显式点名扫描（词边界整词、绕过金融闸门）② BM25 auto 段，相关性达标即注入正文）——hint 恒空入参与恒真 g 门已删（12-28，删门同时修复 BM25 auto 永不注入的行为缺陷）；**`[技能目录]` 无条件常驻**（12-24 可见性修复：BM25/闸门只决定正文是否自动注入，不决定是否可知）。
> ⑤ **PRESELECT_META / domain_builder / domain_lexicon / 指数治理表 / preexec 代跑全部退役**（宣言：**任何"工具名→属性"手维护名单都会静默腐烂**，派生表结构免疫）。

**随预选下线的机制（12-28 起连字段一并删清）**：
- **plan 三态 S/F/G**（task_plan.yaml 规划 LLM）→ **字段已删**；**F 锻造轮**（触发链 12-24 删清，skill_forge.py 发布器 12-28 整模块删除）；**G 动态 skill 正文**（plan_text 注入）→ **字段已删**。
- **web_ref 路由降级预检索 / plan 判坏重规划** → 移除，只剩执行层回炉一路（cards/web_ref `on_replan`，**默认 off**，12-24 用户裁定关停）。
- **交付核对回炉**（Idle 未覆盖 ⇒ 回炉）→ 12-24 以问句确定性抽取恢复、12-28 扩到六类问句，**12-30 再次收敛**：Idle 即成功，未覆盖不再整轮回炉（纠偏回归循环内建 observe→repair）；交付齐备性由 pre_deliver 卡（num_linter/prediction 五件套 + 定向修复）在交付前拦截。
- **自适应步数放大**（按规划步数 3×step+2）→ 链路随字段删除不存在（仅显式 `QD_STEP_LIMIT` 生效）。

**run 前时序（qd_service._run_sync → qd_plan.plan_prerun）**：
```
reset_run_activation()                        # 清上轮按需层激活（必须先于路由）
route_domains(_q, history=_recent_history())   # 路由 LLM：pattern 单域先行 / llm / keyword 兜底 / off
  ├── 空域 → report{enabled:True, reason:"general_tools", domains:[]}  # 走 core 工具链，QD_DOMAIN_ROUTE_CHAT=0 可关
  ├── 非空域 + 短追问 → 内联上一轮目标 + 置证据继承（12-29 起 recall 已退役不再禁）
  └── degraded（路由 LLM 尝试过但不可用）→ 直接当普通非空域走（不再预检索）
report = {enabled:False, reason:"模型自选工具", task_mode:"数据", domains,
          route_signal, route_ms, catalog_size, query, raw:"", unknown:[], plan_ms:0}
  # 预选时代字段 selected/skill/plan_text/plan_mode/reference_skills/parsed/llm_selected 已删（12-28）
```
F25 阶段机：`idle → primed（service 预跑成功）→ running（_run_inner 已消费）→ idle（收尾/兜底）`，真源 `_qd_run_phase_value`，`_plan_prerun` 派生只读视图。

> **历史口径（预选时代，勿再按此写新内容）**：预选 LLM 一次调用同时产出「技能 + 工具」，技能段由 `build_skill_catalog` 派生、声明工具加法补位（`QD_PRESELECT_SKILL_TOOLS_MAX=4`）、lint R0/R1/R4 确定性校正、实测重任务 -65%~-72% token。演进过程见 git 历史与 `AGENT_FLOW_v1.md`。

### 3.4 技能系统

> 📌 **兼容性契约（对外承诺，变更需评审）**：**Tool 完全兼容 OpenAI Function Calling 标准**（JSON Schema 参数描述）；**Skill 完全兼容 Anthropic SKILL 标准**（`<目录>/SKILL.md` + frontmatter：仅 `name`/`description` 置顶，`version`/`tags`/`tools` 收进 `metadata`）。真源：`app/agent/skills/__init__.py` 头注；酿造提示词 `prompts/skill_brew.txt` + 修订模板 `chain/skill_brewer._REVISE_TEMPLATE`（须与 `skills_adapter._validate_frontmatter` 同口径）。

> ✅ **依赖合同已合同化（P6，2026-11-28）**：frontmatter `tools:` **加载期**逐名对 `ToolProvider` 注册表校验（懒 import，校验本身 fail-open）——幽灵名 ⇒ 技能 `available=False` + `unavailable_reason` + 启动期 ERROR（fail-loud），**unavailable 技能不进模型目录**（等价降级：预选/酿造/评估零回归，`list_skills` 透出 available 供盘点）。另有 `lint_body_tool_refs` 对正文↔声明双向告警（只对注册表在册名报）。存量修复：auto-agent 的 `daily_live`/`get_dividend` 幽灵名已除名。**判死名不再靠人工纪律**（旧坑见 §7.2「声明 ≠ 存在」）。

| 环节 | 机制 |
|---|---|
| **选技能**（预选退役后） | 2026-12-28 清理：`skill_hint` 入参与 G/F 门（`_qd_plan_flags`、`forge_refs`）已删——它们读的 `report["skill"/"plan_mode"/"reference_skills"]` 恒空 ⇒ G 门恒关曾使 **BM25 auto 段永不注入正文**。现 `_rank_skills` **两路候选汇总裁定**：① 显式点名扫描（消息文本出现技能目录完整名，词边界整词，**绕过金融闸门**）② BM25 auto 段（金融闸门内，相关性达标即注入）。非法/幻觉名 ⇒ 丢弃回落关键词（fail-open，不猜不静默）。`_rank_skills`（词典分 + 范围信号 + 意图信号 + `_FINANCE_GATE`）保留 |
| **注入** | 渐进式（2026-10-20 起）：`_skill_block` = **使用场景（首个 `##` 段）** + `[技能大纲]`（小节清单）+ `[按需读取]` 路标；**不再盲截正文**。小技能（≤2200）仍全文。**执行型技能不注正文**：命中 `EXECUTABLE_SKILLS` 时改注**分发卡片** `_dispatch_card()`（≤600 字符门禁） |
| **可见性**（2026-12-24，学 Claude Code 渐进披露） | `[技能目录]` **无条件常驻**本轮 task：所有「未注入正文」的技能逐行给「名字：一句话适用场景（≤60 字）」，并说明命中适用场景时先 `read_skill(name=…)` 取正文。此前可见性 = BM25 命中 ∧ 金融闸门 ∧ 非 G 模式，三者任一不成立模型就看不到任何技能名（实测「帮我看看贵州茅台明天走势」BM25 全 drop ⇒ 连 auto-agent 存在都不知道）。目录只给能力清单、不给推理脚手架；正文注入的 auto/rank 判定与预算（`QD_SKILL_MAX_AUTOLOAD`）不变 |
| **去重** | `_skill_seen`（per session，LRU 有容量上限）：二次命中只给一行指针，正文不再重复注入 |
| **读** | `read_skill(name)` 全文 / `read_skill(name, heading=)` 小节 / `read_skill(name, resource=)` 资源 |
| **执行** | `run_skill(name, arguments)` → 子进程 `scripts/skill_run.py`（仅执行型技能） |

> 📌 **技能 frontmatter `tools:` 声明的是「agent 工具」，不是技能内部函数**
> （2026-10-17 实锤）：`strategy-debug` 原声明 `why_strategy`/`debug_strategy`/
> `doctor_auto`——这三个是它 `run.py` 的**子进程导出函数**（`EXECUTABLE_SKILLS`
> 的 exports 元组），**注册表里没有**。声明它们 = 让预选目录教模型直调不存在的工具
> （幻觉）。执行型技能的 agent 侧入口只有 `run_skill`。
> 守卫：`tests/test_v17k_contract_fixes_20261017.py`（声明 ⊆ 注册表∪provider∪准入口）。

**执行型技能分发**（`market-screener` / `strategy-debug` / `auto-backtest`，2026-10-18 起三个）：

```
主 agent
  └─ run_skill(name, arguments)  ──► 子进程 scripts/skill_run.py
        1 技能名白名单(EXECUTABLE_SKILLS)  2 fn 白名单
        3 inspect.signature 未知参数拦截(不执行就退出)
        4 执行 → 产物落 <backend_api_python>/tmp/skill_output/*.json
                  （2026-10-14 迁址：原 app/agent/tmp/skill_output/，随 agent/tmp 移除）
        5 回传 {ok, result(预览≤20k字符), full_path, elapsed_s}
        6 空结果 ⇒ 按「空结果纪律」收尾交付,不得回退主对话逐个取数重跑
```

三重收益：**超时可击杀**（600s）、**崩溃隔离**（不污染主进程）、**主上下文只拿摘要**（O(摘要) 而非 O(全量)）。

> ⚠️ **技能名两个拼写，必须归一化**：
> - **目录名**（下划线）= 执行注册表键：`skills/market-screener/` ⇔ `skill_run.EXECUTABLE_SKILLS["market-screener"]`。
> - **显示名**（连字符）= SKILL.md frontmatter `name: market-screener`，是 `list_skills()` / 注入给模型的那个名字。
> - `read_skill` 能吃显示名；`run_skill` 必须归一化后再传 `skill_run.py`（那边是精确匹配）。
> - 仍存在的隐患：**同一份上下文里两种拼写并存**，名字不一致本身就在诱导模型犹豫。
> - ✅ **2026-10-14 已修（注入路径）**：`qd_service._prefetch` 曾用**显示名**去查 `_executable_skills()`（键是**目录名**）→ 恒 `None` → 落回正文注入分支，把整份 SKILL.md 正文灌进上下文，**分发卡片自 2026-10-10 起对所有执行型技能实际失效**。修复：新增 `_canonical_skill_name(skills, name)`（复用 adapter 的 display→name 映射 `skills.get(name).name`，取不到原样返回，fail-open），先归一化再查白名单。实测（现在买什么股）：注入 2529→407 字符，步数 9→4、元工具调用 6→0、token 290,065→64,159（**-78%**）、耗时 328.9s→200.9s。回归守卫 `tests/test_v6_d11_whitelist_knobs.py`（新增 4 项 `_canonical_skill_name` 断言）。
> - ✅ **2026-10-14 解耦修复（技能卡片 ↔ 工具激活）**：执行型技能注入分发卡片点名的 `run_skill` 是**按需工具**（`QD_ON_DEMAND_TOOLS` 默认含它），而 §3.3 的预选看的是**剥掉注入后的用户原始问题**（`qd_preselect._preselect_query`）⇒ 看不到技能、不会点 `run_skill` ⇒ 模型实测要白花一轮 `search_tools` 才发现（trace step1）。兜底 ②（"预选目录由 `_on_demand_names` 构建"）在此场景**不成立**：目录里有名，但模型不知道有技能。修法：`_prefetch` 把卡片点名的工具写进 `report["skill_force_tools"]`（卡片分支与二次指针分支都写），service 挂到 `agent.prefetch_force_tools`，agent 在**预选之后、`tool_map` 渲染之前** `activate_tools`（放 `_activated` 尾部，避开 FIFO 先淘汰）。回归守卫 `tests/test_v6_d11_whitelist_knobs.py` §④（4 项）。
> - ✅ **2026-10-14 实时覆盖层 + 非空结果纪律（`deep_analyze` bar/rt 对账）**：`run()`/`deep_analyze` 的 tech 只吃 `fetch_kline`（本地日线），盘后 bar 滞后时可执行性字段与真值打架（实测 600408：bar 3.69/+4.53%/非涨停 vs 实时 4.06/+10.03%/封板）。主 agent 闻到矛盾后自设计划「技术面+资金流+实时报价验证」逐只重拉 ⇒ **11 步 / 210k token / budget_wrapped**（对照 buy2 基线 4 步 / 64k）。修法两件：① `_helpers.fetch_rt_map` + `apply_rt_overlay` —— 历史指标（MA/RSI/20 日位）留 bar，可执行性字段（收盘/涨跌停）以 rt 为准，显式标 `stale_bar` / `rt` / `rt_risks`；② `qd_system.txt` §重活分发 + `_dispatch_card` 补**非空结果纪律**（证据齐 ⇒ 直接交付；禁止逐只重拉 quote/flow/tech；只允许 Top1–2 `inspect_stock` 或补明确 missing，合计 ≤2 轮）。守卫 `tests/test_v6_market_screener_rt.py`（4 项）+ `qd_smoke` test_38 ②c（2 项）。

> ⚠️ **子进程「跑完退不出」陷阱 —— 600s 超时的真身不是流水线慢**：
> - 现象：盘前 `run_skill(market-screener)` 恒定 `Error: skill_run 超时（>600s）已中止`，一度被读作「盘前全市场扫描比盘后慢 12 倍」。
> - 实测：`run()` 本体只要 **51~58s**，随后**进程 10 分钟不退出**。真因：取大盘日线走 mootdx，`Quotes.factory(heartbeat=True)` 会起 `tdxpy.heartbeat.HeartBeatThread` —— **非 daemon**，主线程结束后 `threading._shutdown()` join 它 ⇒ 永不返回。
> - 两道防线：① `app/utils/mootdx_client.py::_daemonize_heartbeat()` 把心跳线程设为 daemon（**根治**）；② `scripts/skill_run.py` 的 `__main__` 显式 `os._exit(_rc)`（止血）。
> - 守卫：`tests/test_skill_run_exits.py`。修复后子进程 **43.6s 自行退出**。

**两层分工裁定（2026-10-10）**：知识型技能注方法论正文（渐进式加载），执行型技能只注分发卡片。执行型正文注进上下文是真冗余且有行为风险（诱导主对话硬跑，与「重活分发」抢方向盘）。

> 📌 **与 mimo 原生子代理的关系（别混）**：`run_skill` 是**独立子进程**跑本项目自己的流水线；mimo 的 `task`/`actor` 是**同进程子循环**（共享 env/model）。两者**正交，不要互相替代**。

> **白名单为什么留在代码里（2026-10-14 D-11 结论，别再当"硬编码"去搬）**：
> `EXECUTABLE_SKILLS` 的取值是**模块路径 + 允许函数名 + 默认函数名**（`skills.market-screener.run` /
> `("run",)`），属**代码契约**而非"阈值/口径" ⇒ 塞进 env 只会更易错、且失去重构保护。
> `qd_service._executable_skills()` 把它当**单一真源**读取（2026-10-14 起改为包内相对导入，
> 不再按文件路径加载），另见 D-11 关于元工具名单 `QD_META_TOOLS` 的下沉。

#### 技能优先路由（2026-10-20，两种模式）

技能与工具同时在场时如何走，有三种历史做法。前两种已否，现行是第三种：

| 模式 | `activated` 工具面 | 路由 | 缺点 |
|---|---|---|---|
| 旧·软（无顺序） | 技能声明 ∪ 预选全激活 | 无明确顺序 | 枪太多 ⇒ 模型散调、不跟技能（trace 实锤 9 工具 + 技能正文并存） |
| 硬收（`restrict_to_skill_declared`） | **只留**技能声明集 | 只能跟技能 | 技能差 ⇒ 锁死；Tool 是底层原语被降成技能附属，**层反了** |
| **按序软（现行）** | 技能声明 ∪ 预选**全激活、可直调** | **谁排前走谁**：技能在 ⇒ 先走技能流程；工具任务 ⇒ 工具流程 | 依赖模型服从顺序（提示层约束） |

- **按序软**（现行）：注入块/`qd_system` 写明「技能已给出⇒先走技能流程；取数工具已在工具面可直调，无需 search_tools」。实测「分析振华股份」3 步、无 update_plan 单飞、无 bash 散调、完整 T+3 报告——与硬收同路由效果，且不锁工具。**更贴三层设计**：Skill 管「怎么分析」，Tool 管「拿数」，Tool 常驻可调。
- **真·技能优先**（备选，未落地）：`activated` **只先激活技能集**；预选多点的**不进 activated**，但仍在注册表——不够时点名/`search_tools`/`activate_tools` 补枪。比按序软更「纯」（Skill 编排、Tool 按需取），代价是可能多一步补枪。若按序软仍散调，再上此模式。

> 两案共同前提：**core（bash/compact/update_plan 等）跨领域必选、始终在面**；领域层（finance/knowledge/capability）互不可见。`qd_system` 为静态模板，加载时不分领域——分领域只作用于工具面（预选按 query 激活），不作用于 system 文案。

> ★ **模式 F（锻造轮）落地（2026-12-08；规格《F模式锻造轮_v1.1冻结规格_20261208.md》，块3 最小子块）**：
> **plan 三态契约** `report.plan_mode ∈ {S,F,G}`（缺省 S，存量口径）——S=正好匹配（run_skill 一次收口）；**F=近似参考+缺口**：第 1 轮锻造（**禁答**——只产/登记技能，不答用户），第 2 轮按 S 交付用户级交付物；G=无参考（动态正文，稀角）。
> F 轮执行链：`read_skill(参考)` → 写 `skills/<new>/SKILL.md`（frontmatter + 方法论 + **不适用段必填** + 通用化）→ 门禁 `chain/skill_forge.validate_gates`（拦写死的域内实体实例；实体模式表注册进 `tools/*/domain_meta.py`，共享层不写域分支）→ `publish_forged_skill`（原子写盘 + registry 登记 + **收工前 refresh**）→ 指纹去重；失败 fail-open 退 G。
> **评估隔离实测证伪**（无需 forged 标记）：禁答锻造轮无方向 claim ⇒ `correct`/`pnl` 恒 NULL ⇒ 计分与归因双路跳过（`record_selection` 只是影子观测，不直接计分）。
> **锻造发布器 `chain/skill_forge.py`** 只做「给定成品文本 → 发布」，内容生成是 agent 锻造轮 LLM 的事；全程 fail-soft，不留半发布（写盘 staging + atomic replace）。
> **热刷新断点已修**（审计断点 1）：`refresh_skill_adapter` 现刷 `agent.skills` 模块单例 + `QDAgentService` 实例属性 + 失效 `_EXECUTABLE_SKILLS_CACHE`——长驻进程盘后酿造/锻造的新技能**当轮可见**，不再等重启。

> ★ **片段补丁（fragment_patch，2026-12-19 A1）**：挂在片段上的「用法微调经验」——**不是片段本体、不进 skills/**；针对某片段目录记「上次踩过的坑/纠偏提示」，该片段下次加载时附在末尾。存储 `state/fragment_patch/<fragment>.jsonl`（env `QD_FRAGMENT_PATCH_DIR` 可覆盖）；`source_hash` = 片段源文 sha256 前 12 位——源文一改旧补丁自动失效（防「源文已修好、旧坑还在提示」）。

### 3.5 追责闭环（`chain/`）

**四张表**（`migrations/agent_v4_trace.sql`）：

```
qd_agent_decisions    一次对话一行(闸门不通过 ⇒ 一行都不写)
qd_agent_claims       可证伪断言(direction / magnitude / level)
qd_agent_resolutions  T+N 判定结果(verdict / score / attribution / deviation)
qd_domain_resolvers   域→策略配置(enabled / horizon / judge 采样率)
```

**三条裁定**：① 不追责的不入库（`intake_gate` 前置，宁漏不脏）；② 慢调、容忍误判（方向对即 hit 0.75，幅度差只记 deviation；但 `undecidable`/`data_missing` **不计权重** —— 常量污染 ≠ 误判）；③ 多域通用，v1 只开 finance。

**闭环**：

```
resolutions ──weight_feed.feed()──→ qd_agent_weights(layer='domain')
                                      │ EMA 慢调:α=clamp(n/50, 0.1, 0.5)
                                      ↓
                            chain/weight_hints.py(唯一读取口,TTL 600s)
                                      ├→ 工具预选 history_hint(只提示不过滤)
                                      └→ qd_service._rank_skills 排序分乘子(G)
                                           score × (0.5 + 0.5×weight),weight∈[0.5,2.0]
```

**表分层（四层快照 skill / tool / chain / domain）**：两条产线各写各层、互不覆盖——
`weight_feed` 只写 domain（resolutions 挂 claim→decision，不带 tool/skill 归因）；
skill/factor/tool/chain 由旧 `evaluator.update_weights`（traces 侧）负责。
样本纪律在写侧（n<MIN_SAMPLES 只记账），读侧不重复校验。

> **P4-4 表拆分（2026-12-15）**：`qd_agent_weights` 的 layer 取值曾复用为
> `brew_state`（weight 列存 fail_streak）/ `run_lock`（锁行）两类**非权重语义**——
> 已拆出 `qd_brew_state`（key/last_brew_date/fail_streak）与 `qd_run_locks`
> （run_id/locked_at/lease_until）两专表（migration `qd_brew_run_state_20261215.sql`，
> 存量行幂等迁移），weights 表 layer 回归权重单义（skill/factor/tool/chain/domain）。
> store 六函数（get/set_brew_state、acquire/release_run_lock、get/set_skill_revision、
> set_skill_low_streak）已切新表；chain/ 内 `layer='brew_state'/'run_lock'` 残留清零。
> 裁定：chain/domain 层留表（同为权重语义）、skill 修订史不拆（无痛点）。

**状态字面量单源**：`chain/run_status.py::RunStatus`（**9 终态**：IDLE/TRUNCATED/EMPTY/
BUDGET_WRAPPED/**STEP_WRAPPED**(K3 新增)/GROUNDING_FAILED/LIMITS_EXCEEDED/INTERRUPTED/ERROR）——
qd_agent 两处主判定点（回炉 `_failed`、收尾过滤）与 `qd_aftercare._ABNORMAL_RUN_STATUS`
收敛到枚举，不再散落字符串字面量（trace 字段写入/报告文案等展示面保留字符串，不属状态机判定点）。
预算/步数耗尽共用一次性无工具合成：分别 `budget_wrapped`/`step_wrapped`，合成失败才 `truncated`——
三者均为外层 run 终态，不 replan、不重复消耗工具或 grounding 重写。

**判定两阶段**：阶段 A 代码算数（取真实 K 线）；阶段 B LLM judge（默认关，`QD_CLAIM_JUDGE` 开）。

### 3.6 澄清优先（`resolvers/`）

`resolvers/bridge.py` 挂在 `_run_sync` 取数**之前**：`clarify_question` 非空 ⇒ **直接反问、不进执行**
（`QD_RESOLVER=0` 关整套；`QD_RESOLVER_CLARIFY=0` 退化为"只解析不阻断"）。解析出的标的/领域注入上下文，并供技能选择使用。

⚠️ 副作用需接受：非交易日问「今天买什么股票好」会被反问。

> **（2026-12-29 用户裁定）`StockResolver` 只做补充、不做闸门**：不再产生任何
> `clarify_question`——零命中（「分析兴齐眼要」）与多候选歧义（「分析平安」）一律
> 不反问、不猜首个，只跳过该片段，能确定的实体照常补充进 `effective_input`；
> 原零命中澄清词表（`clarify_intent`/`clarify_exclude`）与 `QD_RESOLVER_CLARIFY_MISS`
> 开关一并移除。`tests/test_resolver_clarify_miss_20261228.py`（app/agent 外，禁改边界）
> 的零命中澄清断言与此裁定冲突，待在用户授权后清理。

> **（2026-12-29 用户裁定）`TimeResolver` 同样只做补充、不做拦截**：删除「语义异常
> 澄清」（finance 域行情语境下「今天/明天/后天/下周X」落在非交易日 ⇒ 反问
> "查最近收盘日还是做开盘规划"），非交易日信息改为时间词旁内联标注
> （「今天(日期，非交易日；最近已收盘交易日=…)」）；时间窗不明反问早已取消
> （2026-12-09）。至此 stock.py / time.py 均不再产生 `clarify_question`；
> 唯一残留的 clarify 来源是 `bridge._degraded_clarify`（解析异常 + strict 域 + 标代码形态）。
> 上一条 ⚠️「非交易日问『今天买什么股票好』会被反问」随之失效。

### 3.7 grounding gate

结论中的数字必须能在本轮工具输出（`_observation_corpus()`）里溯源；无法溯源的数字改写为"未获取"并说明缺失口径。
重试给**独立步数预算**（否则主轮耗尽后重试瞬死）。仍不过 → `status="grounding_failed"`。

**span 级溯源（P0-2，2026-12-15 落地）**：检出门从"比例门"升级为"标注协议 + 检出增强"——

- **协议（答案生成侧）**：拒收重写引导三落点（`utils/grounding.py` 数值段/小数段 guide +
  `qd_grounding.py` 数字纪律文案）统一教 `[工具名#messages内该工具第N次调用]` /
  `[算式:前收×1.059]` 标注；**无标注的数字按未溯源处理**（检出门一致）。
- **步号锚点 = messages 侧累计序**（trace step 是观察批序、会回退重取，不可锚）；
  `[get_kline#3]` 的 N = messages 内 role=tool 且工具名=get_kline 的第 3 条，模型可自算。
- **verify_spans 两层**（`utils/grounding.py`）：L2a 存在性（标注格式合规）+
  L2b 正确性（标注工具在该 step 的 trace 里确有 ok=True 的 tool_result；
  corpus 按工具切片归因，跨工具数字落统计信号不硬拦）；概率标注豁免（claims 口径）。
  **P1-e（2026-12-17）**：算式核验抽 `_verify_formula` 纯函数并扩展——四则（结果在等号
  左/右）、百分比加成 `B×(1±r%)`、变化率 `(B−C)/C`、操作数须在语料、复杂表达式拒
  （逼迫拆分引用）；算式 span 扩展 span 后首数（中文标签夹数字的场景）。黄金样本 11 例双向验证。
- **渐进生效**：无任何标注时降级回比例门（采纳率=0 不硬拦，无回归）；标注出现后 span 级短路比例门。
  黄金样本双向验证（编造价格/比率/跨轮拦、标注真数据过）。

**证据审查（自审轮，默认开）**：grounding gate 之后一次独立 LLM 调用（`qd_grounding._run_evidence_review_call`，
`QD_EVIDENCE_REVIEW` 默认开）按四段式（①列证据 ②指最弱 ③「暂不判断：理由」④「结论可交付」）自审证据强度。
**域门**（2026-12-17，`_evidence_review_applies`）：域词面（`review_applies`，卡 domain_keywords）∪ **本轮实际调用的
工具域**两路信号；「6700xx 今天涨了吗」这类只有标的无域词的问法靠工具域兜底命中；
代码/方法论交付直接 unknown 放行（不花 LLM 不误拦）。
★ **2026-12-24 用户裁定「溯源门只在金融领域」**：`_review_domain` 的默认从「未声明⇒审」
翻成「**未声明⇒不审**」，只有卡片显式 `policy={"evidence_review": True}` 的域（当前仅 finance）才审；
无卡片/未声明域一律放行。数字溯源门（`_run_grounding_gate` 的 `_numeric_on`）与证据自审共用同一域门，故一并收敛。
**verdict 结构化消费**（`parse_evidence_verdict` → pass/hold/unknown）：pass/unknown 不动交付（消除纯增 token）；
hold 只加标注（`_label_hold`：`【证据强度提示】本轮部分结论证据偏弱`，无数字不可误读为新证据）。
**2026-12-18 用户裁定：移除二次重写链**——旧 `_rewrite_held_answer`（hold → 二次 LLM 重写正文）实测成功率仅 24%，
97 次交付退化成固定文案，已删；`QD_EVIDENCE_REVIEW_REWRITE/_RETRIES` 旋钮随之退役。
每次自审落 `evidence_review` trace 事件（verdict/reason_head/delivered=labeled|skipped/digest_chars）。

### 3.8 计划质量轻校验（`_plan_lint`）

`update_plan` 的清单若收尾时仍留 `in_progress`/`pending`，通常是跑偏/被截断的信号。
`_plan_lint()` 在 run 收尾落 `plan_lint` trace 事件 + warning，**只告警不拦截**。
`current_plan` 是 **per-run** 的（与步数同生命周期，run 开头归 `None`）。
⚠️ **落点（2026-10-15 拆分后；K1 后为 Service）**：`qd_aftercare.py::AftercareService._plan_lint`（B4 去 mixin 后不再是 AftercareMixin）；`qd_agent.py` 只保留 run 主干与 `execute_action`（§2.3）。

### 3.9 观测计数器（只观测，不改行为）

| 模块 | 观测 | 阈值（写死在 docstring） |
|---|---|---|
| ~~`plan/plan_stats.py`~~ | ✗ 已删（12-24） | 空域观测计数器随预选退役下线（`qd_plan.py:_empty_route` 稳定归类仍在） |
| `chain/judge_stats.py` | judge vs 规则锚点分歧率 | <10% 且样本>100 ⇒ 永远别开；>20% ⇒ 建人工校准集 |

设计约束：只观测，不自动改判定行为；原因标签走 `_empty_route()` **稳定归类**（gate/no_pick/lint_void/call_error/unknown），不许存 `reason` 原文（改文案会断统计）；空域日志 keyword **`preselect-empty-face`**。

⚠️ 计数器是**进程内**的，重启归零（D-8）。

**日更度量骨架（2026-12-15 落地）**：`chain/metrics.py` 把关键观测落 `tmp/` 日更 JSONL
（aftercare 两采集点 fail-open 接线），`scripts/metrics_readout.py` 出五指标读数——
候选管线命中率 / grounding 拦截率 / 案例命中率 / claim 丢弃率 / Brier 覆盖率。
**度量先行已兜现**：改动前基线已可读（候选管线 0.744 / grounding 0.0015 / 案例 0.169），
后续提智改动有对照读数。卡片指标（`card_metric` trace 事件 + `tmp/card_metrics.jsonl`）
同格式双写，读数兼容。

### 3.10 其余组件

| 组件 | 说明 |
|---|---|
| RAG (`rag/`) | BGE reranker + pgvector + PostgresFTS + 历史检索 |
| Memory (`memory/`) | 跨会话记忆（`remember`/`recall` 工具化） |
| LLM | **单文件 `app/agent/llm.py`（301 行，本包内）** —— **agent 链路的出口唯一**，对外给 `complete` / `acomplete` / `resolve_provider` / `LLMResponse` / `clear_model_cache`，底层是 `mimoagent.models.get_model`。<br>⚠️ **位置 2026-10-13 变过两次**：旧自建 `llm/` 子包（P2 删，7 个文件含 `LLMFactory` + `QDSkillAdapter`）→ `app.agentcore.llm`（P2~P15）→ **P15 迁回本包**。<br>⚠️ `QDSkillAdapter` **仍在**，但住在 `skills_adapter.py`（不在 `llm.py`）；`LLMFactory` 已随旧包消失，不要照旧文档找它。<br>★ **与 `app/services/llm.py` 的关系（2026-10-13 用户裁定：两套并存，各自用自己的，不合并）**：本文件管 agent 链路（`chain/`×3、`skills/base`、`cli`、`market_cn/auto/chat_why`）；`app/services/llm.py`（723 行，`LLMService`，requests 直连）管旧分析/指标/策略链路（`routes/indicator`×2、`routes/settings`、`routes/strategy`、`services/experiment/runner`、`services/fast_analysis`×2、`services/polymarket_*`×2）。两者**不互调**：services 那套独有 JSON mode / 模型名归一化 / Gemini 原生协议 / fallback 链；本套独有 mimo tenacity 重试 / reasoning_signature 保链 / Model 缓存。**要复用对方能力须做能力平移，不要直接换出口**（换出口即回退自建轮子，属降智） |
| ~~Capabilities (`capabilities/`)~~ | ✗ 已移除（2026-12）：准入制退役，工具注册纯目录扫描 | |
| ~~Cron (`cron/`)~~ | ✗ 已迁出 agent（2026-12）：定时任务归 `market_cn/scheduler.py` | |

### 3.11 案例记忆（`utils/case_memory.py`）

run 级一次性 few-shot（CBR），填技能酿造的粒度空档。**增益层**：一切 DB/向量操作 fail-open，绝不阻断主链（但失败要 warning 可见 —— 本模块高发"声明了没接线"，静默=断链复发）。

| 环节 | 机制 |
|---|---|
| **写入** | `_spawn_tail` 后台后置 `_record_case` → `record_case()`；label 恒 `pending`，真值待 T+N 回填；失败坑/成本/plan_digest 齐落；**payload 已扩展为 EV-1**（下编 §13） |
| **检索/注入** | `qd_service._prefetch` → `retrieve_cases()` + `format_case_injection()`；`CASE_MEMORY_ENABLED` 总闸（默认开） |
| **取舍** | `incorrect` **硬排除**（错误结论不许以 few-shot 自我复制）；`pending` 降权 0.5×；近重复（相似度>0.95）只留最新且已验证一条；成功例给骨架+坑，失败例只给坑 |
| **分类** | `classify_case_tags` 六类：诊个股/选股/板块复盘/大盘研判/交易确认/止损复核；同型标签 ×1.2 只调序不过滤 |
| **回填** | `backfill_by_root`：T+N 定论后 pending→correct/incorrect；只写 pending 行（人工反馈 `human_reviewed` 不得被覆盖） |
| **存储** | pgvector 表 `qd_agent_cases`（JSONB 存向量 + Python 余弦，不依赖 pgvector 扩展）；无 embedding 配置退化 2-gram 词面相似 |
| **预算** | 单例注入 ≤500 tokens（实测最大 240，tiktoken） |

> ⚠️ **金例不会被压缩吞掉（但有条件）**：`_prefetch` 在 `_run_sync` 内只调用一次，注入结果拼进**首轮 user 消息**；mimo 的 `compaction/surgery.py::create_original_user_issue_anchor_message` 把首轮 user 消息原样包进 `<original_user_issue>` 作 anchor，压缩后保留。
> **风险仍在两处**：① 多轮 session 复用 agent 时，第二轮的注入**不是** anchor ⇒ 压缩即丢；② anchor 永久占用上下文，注入块越大越挤。
> 纵深防御：`_QD_COMPACT_NOTES` 已追加「must preserve the `[参考案例]`/`[参考资料]` injection blocks verbatim」；守卫见 `tests/test_v5_compaction_guard.py`。

### 3.12 共现权重（整链已删，12-24/28）

`plan/plan_cooc.py` 已删（12-24）；`rank_candidates` 消费端随 candidate_index 删除（12-24）；`record_task_calls` 采集点全库无实现（缺陷分析 P0-2，未接线）——共现权重支**整链不存在**，非"用旧快照"。校准链（pairs→c3p/calib_feed/p_final_feed）是活链，未动。

预选底座仍是启发式（token 倒排 + 域词典），此层给它加**可学习的排序权重**：

1. `plan/plan_stats.record_task_calls` 落盘「任务 → 实际调用工具」对（env `QD_PRESELECT_PAIRS_FILE`）；
2. `preselect_cooc.py`：token×工具共现 `build_weights`、mtime 缓存 `load/get_weights`、加权 `rank_candidates`、验收器 `heldout_recall`、周级 CLI（`--db` 读现表 `qd_agent_traces`，**未开新表**）；
3. `qd_agent` 两钩子：过域闸门后加权目录序、收尾校对。

**铁律**：权重缺/样本<50/零覆盖/异常 → 原序返回，**冷启动与纯启发式 bit 级一致**。
验收口径：held-out 任务预选召回率 ≥95% 且 token 不回升。

### 3.13 评测三尺（谁管什么）

| 尺 | 管什么 | 产物 |
|---|---|---|
| `scripts/qd_smoke.py` | 回归（不调模型） | **259** 项断言（40 个 test 函数，**2026-10-22 实测 40 passed · 0 failed · 0 skipped**）；`--with-env` 把环境缺件 fail→skip。⚠️ 旧记「258 项」（258/260）、「257 项」（255/257）、「256 项」「248 项」是更早时点的数，现以 **259** 为准（口径演变见 §9；10-19 的 -1 来自 skill 阶段 5 的 test_39 改制：G 乘子五断言 → 摘除后四不变量；10-22 起 40 函数全过，见附录 AP.7/AP.8） |
| `scripts/qd_prompt_eval.py` + `prompt_tasks.yaml` | prompt 行为（真实端点） | 10 任务/35 断言，含规划 5 题 |
| `scripts/qd_bench.py` + `bench_tasks.yaml` | 能力质量（C） | 25 题五类各 5；五维确定性打分 |
| `scripts/qd_dispatch_ab.py` | 成本对照（B） | 分发 vs 不分发单变量 A/B；`--rejudge` 不重跑复核 |

`qd_bench` 五维：coverage 30 / grounding 25（复用 `utils/grounding`）/ claims 20（复用 `chain/claims`）/ structure 15 / human 10。

### 3.14 观测层（`tools/_observe.py`：全系统唯一裁切点 + 唯一落盘点）

工具结果**如实返回全量**后，由观测层统一「落盘 + 开窗 + footer」，裁切权全系统只有这一个点。

**三层模型（各司其职）**

```
1 工具层   tools/**        如实返回全量，一个字段都不删（不预判调用方预算）
             │ ToolOutput.output（全量）
             ▼
2 观测层   _observe.observe()   ★唯一裁切点★ ★唯一落盘点★
             全量落盘 tmp/tool_output/run_<id>/…；输出 = 指针行 + 窗口 + footer
             │ 窗口（≤ QD_OBS_MAX_BYTES）
             ▼
3 框架层   qd_config.max_observation_length = 0（关闭，不与观测层叠加）
             续读走已挂载的 read(file_path, offset, limit)
```

**不变式（可验证）**
- I1 观测层是唯一裁切点，其它任何地方不得再做长度/条数裁切；
- I2 原始数据永远完整落盘，窗口 ⊆ 落盘内容，sha256 可验证；
- I3 footer 与实际裁切一致（边界精确、续读地址可用、落盘失败逐字披露）；
- I4 `max_observation_length == 0`。

**落盘（一次工具调用 = 一个文件）**
- 目录 `tmp/tool_output/run_<run_id>/`，文件名 `<tool>_<args8>_<ts>_<rand6>.<ext>`（可读+可复现+防撞）；
- 按形态落盘：**list → JSONL**（一行一条，行号 = 记录号，续读 offset 即记录索引）；**dict → JSON indent=2 多行**（否则 read 按行分页失效）；**str → 原样 txt**；**标量 → `{"value":…}`**；非 JSON 可序列化 → 拒绝并转 `save_artifact`（不让 `default=str` 毁掉）；
- 原子写：`.tmp` + `os.replace`（Windows 原子替换）；台账 `traces/tool_io/<run_id>.jsonl` 每 run 一份 append-only，只由 observe() 写。

**开窗与 footer（说真话）**
- 预算 `QD_OBS_MAX_BYTES=51200` + `QD_OBS_MAX_LINES=2000`（与 read.py 同源常量）；
- footer 三种：字节截断报 `records 1-N of M · offset=N+1`；dict 根报 partial + 不可恢复声明；txt 报字节边界无 offset；全量给 `(End of data - total N records)`；
- 落盘失败/超单次上限：不落盘 + footer 逐字 `full output could not be saved: …`（绝不假称已存）。

**三条通道（execute 出口分流）**
- 数据（默认）→ observe() 落盘 + 开窗；
- 错误（`ToolResult.success=False` / `{"error":…}` / `ok=False` / `status=="error"` 且无数据键）→ 错误文本透传，**不落盘、不计 records、无数据 footer**；
- 引用（`output_kind="reference"`，盘上已有原件：skill/artifact/runner 摘要）→ 透传，**不落盘**。

**接线**
- `_fn_adapter.execute()` 是函数工具唯一出口：数据走 observe()，错误/引用不落盘；
- `_runner`（`python -m app.agent.tools._runner`）统一到 observe()：stdout 直出观测文本，无第二套摘要机制；
- 幂等：工具已自行裁过并标 `metadata["truncated"]` 时 observe() 早退（防双重截断）。

**配置项（`QD_OBS_*`）**：`MAX_BYTES`/`MAX_LINES`/`FIELD_MAX_BYTES`/`MAX_SPILL_BYTES`/`NAME_RAND`/`SPILL_ALWAYS`/`RETENTION_DAYS`/`DIR`/`LEDGER_DIR`。

### 3.15 域拔插化（`domain_profiles/`：微内核 / 插件，框架零领域词）

`chain/`（抽取契约层）、`resolvers/`（实体解析）、`plan/`（预选词典）三个部门硬编码金融领域逻辑，无注册表。拔插化 = 建**域 Profile 卡片**（frozen dataclass），主框架只认接口不认领域。

**主框架（微内核）= 注册表 + 编排引擎**（极简两层，不含具体处理逻辑）：

| 部分 | 职责 |
|---|---|
| **注册表** `load_profile`/`load_profiles` | 按 domain 加载卡片；enabled 前置判（开关本体在框架级 `_policy.py`）、coverage_gap 显性报错；只供段（卡片含 `prompts` 段整体返回，拼接在抽取节点） |
| **编排引擎** | 复用现网 agent step 循环（`qd_agent.py`）+ **路由 LLM 域事实**（`route_domains` 输出）做节点调度；穿插执行，节点间数据经缓存传递，决定用哪些节点、丢哪些 |

**所有具体处理 = 可选钩子，可有可无**——钩子管有没有（卡片提供段数据，运行时挂载）、节点管跑不跑（编排引擎决定钩子何时跑、丢哪些）：

| 钩子（管有没有） | 职责 |
|---|---|
| **前处理** | 「昨天贵州茅台」→「昨天(2026-12-08)贵州茅台(600519)」实体+日期一次转换 |
| **claim 抽取** | 闸门→LLM→quote 子串校验→抽取 |
| **claim 存储/回评** | 入库、T+N 回评 |
| **多域选用** | 各域 resolver 按命中域选用 |

**边界判据**：不依赖域的 = 主框架（通用控制流/通用流程/编排/schema 契约）；依赖域的 = 插件（卡片段产数据进缓存、框架决定用不用）。按「依赖域与否」切，不按目录切。

**域卡片**（`domain_profiles/<domain>.py`，frozen dataclass）：1 域 = 1 卡片 = 多段，段三类——固定段 typed（`SubjectProfile`/`TimeProfile`，None=不挂载）/ 开放段 Mapping（direction/level/prompts/…，一对多 key，空=不挂载）/ 时间口径独立成段（`TimeProfile`）；段间隔离（各段自包含，节点契约枚举消费的段清单，越清单即违规）；开放段以不可变形式持有。finance 卡片当前唯一，code/sysctl 域待建。

**生命周期（加载与卸载）**：启动急切装配（不再惰性——装配微秒级，惰性省不了什么却把 import 错误推迟到盘中；急切让错误启动即暴露，fail-fast 哲学）；装配面与 enabled 解耦（enabled 是每 resolve 实时读库的运维开关，不冻结进装配缓存——配置改动实时生效走库、代码改动重启生效走进程，生命周期单位 = 进程，与 skills/tools 装载同构）；卸载三档（③ 彻底退域四件套：库行 enabled=false 保留审计 + 删卡片 + 删 resolver + 删工具）；失败语义（装配期失败 = coverage_gap 显性报错、执行期失败 = fail-open + warning，坑 3 时机边界）。

**多域**：领域同级无主副，命中多域卡片都加载、段可选；多域穿插执行（sysctl→finance→sysctl 交替，非串行链）；claim 级域归属（每条 claim 用其命中域词表，不跨域合并词表）；按路由分排执行优先序（优先序≠归属，超预算域降级为不跑抽取但 trace 记录）。

**与评估闭环层的分工**：本方案管抽取契约层（`claim_extract_llm`/`claims`/`intake` profile 化）；评估闭环层（`evaluator`/`store`/`sampler`）+ DDL 双源 + 执行核巨类属另一层，不重叠。耦合点 = `qd_agent_claims.domain` 列：claim 级域归属判出后要入库，但 `migrations/agent_v4_trace.sql:52` 建表 + `account_store.py:119` INSERT 均无该列——须 additive 补列（agent 内 additive DDL 惯例，复用 `cached_tokens` 先例，不碰 `migrations/`），闭环层按域统计/调权重依赖此列。

**域路由层（`domain_router.py`，2026-12-19）**：路由与答复分离——只做路由（消息 + 最近几轮上文 → 涉及哪些域，通用 LLM 实现、零外部模型依赖），**不生成答复**：空域/闲聊由主链 `QDAgent.chat_reply` 用完整 messages 做一次无工具对话回答（把答复塞进无状态窄路由会丢上下文、编造、格式跑偏——实测天气被编成「2024-05-20 晴 28℃」）。

### 3.16 能力卡系统（`cards/`：提智卡的宿主钩子总线）

> 与 `domain_profiles/` 的「域卡片」不是一套东西：域卡片管**领域数据**（词表/判据），能力卡管**通用提智机制**（怎么拦/怎么记/怎么评）。设计蓝本《Agent提智能力体系_统一实施文档》（仓库根），落地记录 `cards/README.md`。

**宿主契约**（`cards/runtime.py`）：卡片对宿主唯一作用方式 = `Effect`（六型：
`inject_context / block / advise / rewrite / annotate / metric`，terminal 短路语义）；
manifest（`card.yaml`）缺必填字段拒绝加载；状态单源 `effective_status = env 开关 > manifest.status`；
`kind`（online/prompt/offline/asset）决定挂哪些 hook；`fail_mode` 决定卡片异常时 fail-open/fail-closed；
全局预算 `QD_CARD_CTX_BUDGET`（inject_context token）/ `QD_CARD_CALLS_BUDGET`（LLM 调用数），超预算低优先丢弃记 `dropped`。
**shadow 卡照常执行但不应用 Effect（只落 card_shadow 观测）**；active 才应用——每卡可独立上线/回滚/验证。

**hook 点**（宿主各一行 emit）：`pre_plan / plan_lint / pre_action / post_action / pre_deliver /
post_deliver / on_compact / on_replan / on_trace`。与 `qd_hooks.py`（session 级外部钩子面：
SSE/停止/step_checks）**不互通**——禁止把 probes/event_cb 注册进 CardRuntime（双份执行/双份终止）。

> **inject 消费（CR-3 修复，2026-12-17 审计）**：`inject_context`/`rewrite` 效果此前 8 处调用点全丢弃，
> 现两口真实进上下文——**pre_plan**（ledger 工作记忆：purge 后注入 user 消息【工作记忆注入】带使用指引，
> qd_agent.py:1164-1174）与 **pre_deliver**（台账摘要追加交付文本，qd_agent.py:1087-1094）；
> 其余 hook 的 inject 仍不消费（on_compact 等消费属优化方案 A1 范畴）。
> **on_replan（回炉）**：1046 行 `_rec, _rinj`（记录/注入双返回）。

**落地卡（14 张）**：`ledger`（分析台账：只读现役 tool_io + 补记失败/非数据调用，coverage 双指标
`ledger_coverage_data`+`tool_call_total`）/ `anti_pattern`（护栏 DSL 影子双跑，StreakStore 新建）/
`num_linter`（散文 vs 表格数字确定性交叉）/ `self_check`（prompt 卡，A/B 实测回归后 disabled）/
`memory_loop`（近期教训 pre_plan 注入）/ `failure_mining`（trace 事故签名聚类 → 失败分布报告）/
`fewshot`（检索命中改名 `fewshot_retrieved`）/ `calibration`（离线报告）/ `eval_trio`（评估入口归一）/
`prediction`（12-28 升级：契约快照 + **五件套齐备性 pre_deliver 拦截+定向修复**，active，finance）/ ~~`route`~~（✗ 12-28 整卡删除）/ `termination`（收尾提醒）/
`actionable_error`（失败附正确参数形状）/ `caliber`（口径显式化，adapter 卡）。

**trace 快照**：`run_finish` 落 `cards_active`/`cards_injected`（本 run 实际生效/注入卡 id）——
卡级对照基线（`card_baseline.py --split-by`）的原料，准入判定（kill_criteria）的对照面。
单测：`pytest app/agent/cards -q`（26 passed）；指标 JSONL `tmp/card_metrics.jsonl`。

> ★ **新增两卡（2026-12-22）**：**web_ref（回炉外部方法参考，`on_replan` hook，**默认 off**——12-24 用户裁定关停：回炉注入的网络参考在代码/闲聊任务上是噪音、且诱导引用网络数字；实现保留待重新接线）**——被打回（失败/交付缺口/换参）时先上网搜一次「方法与排查方向」，把参考喂给下一轮规划，而不是让模型凭记忆重新规划。**薄壳**——检索/缓存/措辞全在 `retrieve/web_ref.py`（唯一实现；预选退役后仅剩执行层回炉一路，QD_WEB_REF=off|shadow|active）；进程内 TTL 缓存 `QD_WEB_REF_TTL`（默认 600s，底层 web_search 另有 120s 短缓存）。**参考 ≠ 证据**：只进规划输入，不进 `observation_corpus`，不参与数字溯源；结尾显式禁止引用其中数字。fail-open：检索异常/无结果 ⇒ 只回 metric 不注入。
> **prediction 预测契约链（P0-5，12-28，使命级：历史分析→预测→决策）**：
> ① **工具面**：`tools/finance/predict_tools.py`（predict_tail_prob / select_tail_topk /
> predict_direction_prob / market_context_frame / domain_calibration / stat_mining_slices）——
> 概率**从工具观测里来**，天然可溯源；② **prediction 卡五件套**（pre_deliver，active，finance）：
> 已给多空判断的交付确定性核对「方向/概率(条件件)/时间窗/证伪/动作」，缺件 block+repair 走
> 定向修复；概率件按观测语料条件化（无合法概率源不逼数字，降级 if-then 情景推演）；
> ③ **交付时 claim 登记**：Idle 收尾零 LLM 解析契约格式预测句直接写 claims（附 claim_id 尾注），
> resolve_due_claims 追责自动闭环；④ **概率对账**：`check_probability_grounding` 在
> check_grounding 内先于比例门接入（编造概率通常仅 1~2 个数字，比例门拦不到）——契约格式概率必须能在观测语料/已登记 claims 溯源
> （`chain.claims.probability_mentions` 单一真源），堵住 `_PROB_CTX_RE` 豁免盲区；
> ⑤ **预测句豁免 hold**（`forecast_exempt_from_hold`）：置信低降级情景推演而非不判断。
> **regime_winrate（市况胜率参考，shadow，`pre_plan` hook）**——把「当前市况格子里策略的历史命中率」在规划前注入，让档位/仓位跟着胜率走（此前只在统计报表里、从不影响选择）。finance 域专属（`domains: [finance]`，跨域装配不加载）；话术与阈值在 yaml 拔插配置（不写死档位名）；开关 `QD_CARD_REGIME_WINRATE` 默认 shadow（对照观测后再转正）。

### 3.17 混合动作与上下文外置（`code_call` + artifact，K3）

> 总纲 `内核重构_总纲_20261218_TraeCode.md` H 节落地：**动作表示用混合式**——确定性操作走结构化
> tool_call（schema 强校验 + 可审计），组合/计算/批处理走代码段；两者都进 trace，产物落 artifact store。

**artifact 一等公民**（`runtime/artifacts.py`，根沿用 `tmp/tool_output/run_<run_id>/`）：

- 小结果保留原文；大结果落盘后上下文只收**结构摘要 + 512-byte 预览 + 续读游标**——
  `read_artifact` 支持 JSONL/TXT 行游标与 UTF-8 边界字节游标，拒绝非法 UTF-8/NUL 二进制；
  长键/摘要分别受 `QD_OBS_SUMMARY_KEY_BYTES` / `QD_OBS_SUMMARY_BYTES` 约束。
- snippet 用 `snippet.py.txt` / `snippet.executed.py.txt`（CPython 可直接执行，避免被
  compileall/源码守卫当生产源码）；墙钟/停滞异常携带完整双路输出供原样落盘。
- **上下文只做外置不做丢弃**：被截断/压缩的证据必须可经 artifact 句柄取回（红线 I.2）。

**`code_call`**（`tools/code/code_call.py`，domain=common 常驻）：

- 经 `job_runner.run_job()` 启动子进程（12-29/30 起 **cwd = run 级工作区** `runtime/workspace.py`：
  `run_<id>/workspace/{data,scripts,out}`，子进程内 QD_WORKSPACE 生效，工具落盘结果进 data/）；
  `_code_call_runner.py` 注入 helper（2026-12-19 提智 P0）：
  `tools.<工具名>(**params)`（惰性命名空间，返回解析后的 payload，失败抛异常，`dir(tools)` 可发现）
  与 `call_tool(name, **params)`（显式派发，返回 `{ok, payload, observation, out_file, error}`，不抛）；
  12-28 另注入 `dump(name, payload)` → OUT_DIR/<name>.json（返回 path/bytes/rows/columns）与 OUT_DIR。
  两者只走 `_runner` 的 ToolProvider **函数面**——不开放 write/edit/bash，带确认闸的函数工具仍被拒绝。
  **code_call 不是安全边界或 import 沙箱**。
- **代码通道（12-28 裁定「取数一律写成代码」，12-29 落地，12-30 常开无开关）**：域插件在
  `tools/<域>/__init__.py` 声明 `TOOLS_VIA_CODE = True`（当前 finance/sysctl/code，目录自声明）
  后，该域函数工具进 **code_only 层**——`_partition_tools` 第 5 组 `_code_only_names`
  （⊄ core/on_demand、不可 activate_tools），工具地图/目录仍保留名字+签名+"仅代码调用"标注；
  `qd_agent._code_channel_block` 在**所有断路器之前**拦住直调并返回改道指引
  （emit code_only_redirect，不执行、不记 tool_fail ban；改道异常时 fail-closed 闭锁）。
  例外：requires_confirm 工具（交易确认闸）与原生 BaseTool 保持直调。
  编排主循环相应是：规划取数清单 → 一次 code_call 写完整取数（并发/落盘/末尾打印索引）
  → read_artifact 按 json_paths 读块分析 → 缺口写**新代码**再跑。
- Aftercare 从 `calls.jsonl` 逐条补记嵌套工具调用（不回放 observation 进父 messages）；
  `code_call_result` 事件只含 success/qd_run_id/嵌套数/失败数，供 `metrics_readout` 算成功率与省步估算。

**终止收尾**（RunStatus 9 终态）：预算与步数耗尽**共用一次性无工具合成**——分别返回
`budget_wrapped` / `step_wrapped`，合成失败才 `truncated`；三者均为外层 run 终态，不 replan、
不重复消耗工具或 grounding 重写，两类成功收尾不进证据审查，`_spawn_tail` 恰好执行一次。
（12-30 起 update_plan 为模型自主进度展示工具，步数预算经其结果尾注回注；纠偏内建 observe→repair。）

---

## 4 执行流程

### 4.1 单轮请求流程

```
用户输入
  │
  ▼
QDAgentService.chat()  (外部经 agent.run_agent 同步入口进入)
  ├── 设 agent.last_user_query = 原始问题(★ 预选只认它,防 prefetch 污染)
  ├── 0 resolvers/bridge.resolve() 在 _run_sync 内调用 → (info, clarify)
  │       └ clarify 非空且 clarify_enabled() ⇒ 短路反问,直接返回(不进执行)
  ├── preselect_prerun()(★ 2026-10-17 前移):reset_run_activation → _maybe_preselect_tools
  │       └ 产出 plan{goal, deliverables, domains, tools};domains=一级域
  │              (finance/knowledge/schedule,判不出=common only)
  ├── _prefetch(resolve_info) → (text, report):记忆/RAG/技能渐进式注入,report 落 trace
  │       └ 技能选择 = BM25/关键词相关性 + 显式点名（2026-12-28 删 skill_hint 通道）,
  │         执行型卡片点名的工具进 skill_force_tools
  ▼
QDAgent._run_inner()
  ├── _card_dispatch("pre_plan")   ← 能力卡 pre_plan（route/memory_loop/fewshot 等注入/观测，§3.16）
  ├── _steps_taken = 0 / current_plan = None     (per-run,不跨请求累积)
  ├── 跨轮防泄漏:_purge_transient_control + 预算/断路器状态按 run 重置(含 _qd_deviation_count)
  ├── 1 _preselect_prerun_done()? → 已预跑则跳过(否则 reset + _maybe_preselect_tools)
  ├── 2 prefetch_force_tools 激活(技能卡片点名的 run_skill 等)
  ├── 3 注入 now / tool_map / tool_availability
  ├── 4 super().run()  ReAct(每轮现算工具面;未激活直调 → fail-open 就地激活)
  ├── 5 空结果兜底:LimitsExceeded→可读文案;Empty→轻推一次(独立预算)
  ├── 6 grounding_gate:数字溯源拦截,最多重试 N 次(独立预算)
  ├── 7 _plan_lint():计划残账告警
  └── 8 _spawn_tail(后台收尾):flush→intake(追责入库)→C3P→_record_case(经验留痕)
```

> ⚠️ **顺序有讲究，别随便挪**：resolver 在最前（歧义要在花钱调工具之前拦截）；
> weight_hints 在预选时读（要影响工具选择，就得在选之前）。
> **2026-10-17 新增一条**：预选必须早于 `_prefetch`——技能要当 hint 传进去才能覆盖
> 关键词选择；因此 `reset_run_activation` 也一并前移，`_run_inner` 靠一次性标记跳过重跑。

### 4.2 步数与预算语义

`step_limit` 是**单次 run 预算**，会话复用同一 agent ⇒ `_steps_taken` 必须每轮归零，否则轮次多了新消息一进来就 `LimitsExceeded` 且 `str(e)==""`（静默空结果）。**每个"附加轮"（空回复轻推 / grounding 重试）都给独立预算**。

成本预算：`QDAgent._account_budget()` 挂在 `after_step`，按**请求**累计 `_run_tokens` / `_run_steps_total` / `_run_tool_calls`，超限抛 `LimitsExceeded(hint)` ⇒ 软收尾、不硬崩。**重试轮只归零 `_steps_taken`、成本不归零**（否则空回复轻推 / 溯源重写可无限续杯）。

> 实测起因：CLI「明天买什么股」一轮 **15 次 LLM 调用、≈40 万 token、零产出** —— 模型陷入「元工具发现环 + 占位探测」。
> 真近因：`ToolProvider.search()` 的**整串子串匹配**，模型用自然语言短语检索（`run_skill 执行技能流水线`）恒 False ⇒ 零命中；而 `list_tools` 却又列出了它 —— 自相矛盾把模型搞懵。
> 已修（`tools/_provider.py::search`，P10 改名后不在 `base.py`）：**整串匹配优先，仅当零命中时**降级为「空格/中英标点分词 OR」兜底。同提问复测：**15 次 / ≈400k token → 5 次 / ≈94k token**。

### 4.3 盘后 worker

`chain/evaluator.start_eval_worker()` → 每日 15:30 等 `post_market_done` → **`maintenance.run_post_market_maintenance()`**（2026-12-06 盘后维护归位；修约束#1：`market_cn/scheduler.py` 已删 `_plan_cooc_weekly`，外部层不再 import agent 内部）：

| job | 频率 | 内容 |
|---|---|---|
| `auto_evaluate` | daily | 四步回评：`judgment.extract_pending()`（LLM 抽 code/verdict/expect）→ `evaluate_pending()`（pnl 算术判对错，无 LLM）→ `resolve_due_claims(limit=200)` → `weight_feed.feed()` |
| `stat_mining` | daily | ②统计层切片挖掘（只读，§5.4） |
| `v5_collection` | daily | v5 盘后采集（情境帧 D1/D2，不可重建） |
| `skill_brew` | daily | 技能酿造（`skill_brewer.brew_skills`） |
| `plan_cooc` | ✗ 已下线（12-24），共现支整链已删（12-28 核验） | plan_cooc/rank_candidates/candidate_index 均删，record_task_calls 无实现；pairs→校准链（c3p/calib_feed/p_final_feed）为活链保留 |
| `policy_brew` | daily（12-21） | LLM 迭代卡片策略配置（写 overlay，不改源码；排在 auto_evaluate 后） |
| `card_judge` | daily（12-21） | 卡片裁判：有注入 vs 无注入 correct 率定性，只降不升（override 可删回滚） |

> ★ **回评链路四步法（2026-12-22）**：`auto_evaluate` = ① `judgment.extract_pending`（LLM 一次调用抽 code/verdict/expect，**宽松契约**：能解析出三字段就进回评，解析不出就不进，框架不设 schema 门）→ ② `evaluate_pending`（读已落库 expect 与真实 pnl_pct 算术判对错，**无 LLM**——否则同一笔 pnl 今天判对明天判错，权重失去意义）→ ③ resolve → ④ weight_feed。样本入库两条互斥来源：技能逐票（技能脚本自己写 `qd_agent_traces`，确定性）+ 对话批量（`extract_pending`，LLM）；`extract_pending` SQL 排除 stock_code 非空的行，互不替代。

 各 job **独立 try（fail-soft，失败互不影响）**——12-28 起 `auto_evaluate` 也一样隔离（失败落 `out[name].error`，不再 raise 回外层）。周幂等键记 `traces/maintenance_state.json`（比「today==周五」抗停摆；整周漏跑下周从全量历史重算，无实质损失）。

**停摆自愈 + 健康探针（2026-10-18 用户裁定 B+C，附录 AJ）**：

- **B 停摆自愈**：worker 线程启动时跑一次 `_post_market_catchup_plan()`——
  已过 15:30 + 交易日 + `scheduler_task_done("post_market_batch", 今日)` 为假
  ⇒ **等 `post_market_done` 事件**（批次由 scheduler 主循环在 ~10s 内补跑，
  单一触发点不破；EvalWorker 不自己跑批次），而不是睡到次日 15:30 错过事件；
  批次已完成而评估今日未成功（健康落盘有历史成功证据）⇒ **立即补评**。
  无证据（首次部署/从未跑过）⇒ 不敢补评（`weight_feed` 是 EMA，双跑会双步进）。
- **B' 消费即清**：`post_market_done` 改为**等到即 clear**（清在消费侧
  `_wait_post_market_done`，不在 batch 起始侧——后者与 15:30 准点 wake 有竞态）。
  修复「长跑进程第 2 天起等待恒跳过、15:30 评估与 backfill 赛跑」。
- **C 健康探针**：`_worker_health` 快照每轮落盘
  `traces/eval_worker_health.jsonl`（`AGENT_EVAL_HEALTH_FILE` 可改，相对路径
  锚定 app/agent/）；`probe_worker_health()` 只读判 staleness（上次成功 →
  下一交易日 15:30 + `QD_EVAL_STALL_GRACE_HOURS` 宽限仍无新成功 ⇒ stalled）；
  CLI：`python -m app.agent.chain.evaluator --health`（stalled/unreadable ⇒
  exit 1，宿主 down 时也可从外部判活）。

---

## 5 数据流

### 5.1 请求数据流

```
用户问题
  → resolver(实体/领域解析;clarify 非空 ⇒ 短路反问)
  → prefetch(记忆/RAG/技能/金例) → 预选(plan+lint:active 一级域+工具子集) → 激活工具
  → ReAct 多轮(每轮: 必注入层 + 已激活 schema + 历史)
  → grounding 拦截 → 文字结论
  → TraceCollector.flush() → qd_agent_traces(root/skill/tool 三层)
  → intake.record_decision() → decisions + claims(闸门通过才写)
  → _record_case() → qd_agent_cases(含 EV-1 载荷)   ← 下编的经验入口
```

### 5.2 追责 → 权重 → 行为

```
decisions/claims ──T+N到期──→ resolver.resolve_due_claims()
                                  ├ 取真实 K 线(exec_date 为基准★)
                                  ├ 阶段A 算偏差 → verdict/score/attribution
                                  └ 写 qd_agent_resolutions
                                        │
                                  weight_feed.feed()(EMA 慢调,domain 粒度)
                                        ↓
                                  qd_agent_weights
                                        │
                                  chain/weight_hints.py(唯一读取口,TTL 600s)
                                        ├→ 工具预选 history_hint(只提示不过滤)
                                        └→ qd_service._skill_score(tie-break)
```

⚠️ 非遗漏的设计选择：**只提示不过滤**（硬过滤与 fail-open 冲突）；**粒度只到 domain**（resolutions 不带 tool/skill 归因）；**因子层未闭环**（`get_factor_weights` 仍返回 `{}`，见 D-1；⚠️ 2026-10-14 复核：措辞不准 —— 不是 getter 恒空，是**样本层 0 行**，bull_bear 的**键名层已于 2026-10-14 对齐**（外层 factors 名 = ma/macd/rsi/boll/kdj，与权重键同名），technical_analysis 键也自洽，详见 D-1 行）。

### 5.3 执行型技能分发流

```
用户:"全市场扫一遍"
  → 主 agent 读 system「重活分发」纪律(或预选激活)
  → run_skill(name="market-screener")
       └ 子进程 skill_run.py → 白名单校验 → 执行 → 产物落盘
  → 回传预览 + full_path
  → 主 agent 引用预览写结论,明细留在文件里(不搬进上下文)
```

### 5.4 T+N 回评流向（全景；2026-10-15 补驱动器与判定口径）

```
【驱动器】app/agent/scripts/exp_grind.py（小量刷经验；不写任何合成数据，只是生产链路的驱动器）
  daily_universe 分层轮采(hot/warm/cold,同日确定) → run_agent 真实分析(每票独立 session)
    → claims/pairs 落库                                  ← S-5「daily_universe 只写不读」缺环至此闭合
                    ↓
【到期判定】盘后 worker(15:30) 或 exp_grind 跑完立即驱一次
  maintenance.run_post_market_maintenance() → auto_evaluate() → 到期 pending claims(due_date ≤ 今日)
    → resolver.resolve_due_claims()
        ├ 取真实 K 线(exec_date 为基准★;as_of 必须是 ISO 字符串)
        ├ 阶段A 算偏差 → verdict/score/attribution
        └ 写 qd_agent_resolutions(写败计 errors,不装成 resolved★)
              ↓                        ↘
   weight_feed.feed()(EMA 慢调)   calib_feed.build_samples()(pairs × resolutions JOIN)
     → qd_agent_weights(行为,§5.2)   → cells → fit_with_pooling → β₀ → p_final(§21.4)
              ↓
   stat_mining.run(horizon="T+1")（②统计层,只读）→ 切片证据 tmp/statmining/slice_evidence_*.jsonl
```

判定口径表（每一行都是静默事故换来的）：

| 环节 | 口径 | 不这么写会出事 |
|---|---|---|
| `resolutions.actual` | `as_of` 等日期字段一律 ISO 字符串 | date 对象（含 windows 嵌套）过不了 `json.dumps`，被 except 吞 ⇒ **82/86 条静默失败、报表却报 resolved=86**（B1，2026-10-15 实证修复） |
| `resolve_due_claims` 统计 | `resolution_id=None` 计 errors + warn | 计成 resolved ⇒ 报表 errors=0 一切完好、实际零落库（B2） |
| 一 claim 一票 | resolutions 按 claim 取最新一条 | 同 claim 多条判定会重复投票，权重被单票放大 |
| horizon 过滤 | 只判 T+1/T+3 到期的 claim | 提前判定 = 拿未来数据评过去（as-of 破坏） |
| 校准只用 `p_base` | pairs 进 samples 只取 p_base | p_final 已含 β₀，二次代入 = 自我强化循环 |
| `n_samples=0` / `Δp≡0` | **冷启动设计行为**，不是故障 | 簇 < `QD_CALIB_MIN_CLUSTERS`(30) 只出先验，`coefs_for()` 返回 None；**不要**为看非零 Δp 去编系数。观测入口 `calib_feed.build_report()` |
| `due=0` | 正常 | T+1 claim 要下一个交易日才到期；exp_grind 快照行的 resolutions/n_samples 计数是观测面 |
| **horizon 主口径** | **T+1 为主**（2026-12-07 用户拍板）；T+3/T+5 horizon 链已建（2026-12-16）：`build_samples(horizon)`/`recalibrate(horizon)`/`predict_next_day(horizon)`/`p_base_of(code,horizon)` 系数穿参各自重标，质量门未过权重不写盘（诚实）；回评调度按 horizon 算 T+N 个交易日 due_date | T+3 需 3 个交易日；horizon≠1 跳过 apply_weights（防覆盖 T+1 基键） |
| `stat_mining` 数据不足 | `status=insufficient` 自报（不崩不编造），EvalWorker 只记日志跳过 | 硬凑切片 = 新一代空转 |
| `resolved_at` 回填 | 前向根因修复：`sync_outcome_from_resolution` 在 resolved_at 空时取 `actual_as_of`；存量 1813 行已一次性回填（data_as_of 推导，非编造 PIT） | 曾自 ~10-28 起恒 NULL；stat_mining 已弃用该条件、改以 verdict 判定 |

### 5.5 闭环与问责总图（三环合一；专题细节在各指针章）

```
                 ┌──────────────── 追责环（每次请求都转）────────────────┐
用户问题 → ReAct → intake.record_decision → decisions ─┬─→ claims（闸门通过才写）─┐
                    （C3P 五段,§12）                   │                        │ T+N 到期
                        └─→ record_pair → pairs_*.jsonl┘                        ↓
                                                    resolver.resolve_due_claims()
                                                                    │
                                                    qd_agent_resolutions（verdict/score/attribution）
                                                          ↙              ↘
                                    weight_feed.feed() → qd_agent_weights   calib_feed → cells → β₀
                                              ↓                                  ↓
                                    weight_hints.py（唯一读取口,TTL 600s）   c3p.aggregate(coefs=β₀)
                                        ↙            ↘                            ↓
                          预选 history_hint    _skill_score(tie-break)        p_final → 下一次配对
```

| 环 | 转的是什么 | 产物 | 专题位置 |
|---|---|---|---|
| 追责环 | 一次请求的留痕 → 可判定的 claim | decisions / claims / resolutions | §3.5、§5.2 |
| 校准环 | 历史 pair 的概率位移校准 | β₀ → p_final | §17、§21.4 |
| 问责环 | verdict 反作用于工具/技能选择 | weights → 行为 | §5.2、§3.5 |

本节与 §3.5 / §5.2 / §21.4 / §F.3 的分工：那四处是**各环专题**（含代码级接线），本节是**语义级全景**——三环共用同一个 `qd_agent_resolutions` 岔口，改任一环的落库口径都必须回这里对账。

### 5.6 skill/tools 工具流（一次请求内的工具面生命周期）

```
① 分层（§3.2）  必注入层(15,每轮必带) / 二级·域内(预选集) / 三级·能力层(40,按需激活)
② 预选（§3.3）  技能目录前置 + 目录预过滤 → plan(skill+tools) → lint(加法先于减法★)
               → 技能声明工具补位 → history_hint(按本轮 query 过滤,只提示不过滤) → 激活 schema
③ ReAct 循环    每轮 = 必注入 + 已激活 schema + 历史；未激活直调就地激活
④ grounding     无依据数字拦截（§3.7）→ 文字结论 → TraceCollector.flush(root/skill/tool 三层)

工具供给链（2026-12 起纯目录扫描，capabilities/ 准入制已退役）：
  `tools/` 顶层 common/meta 域必注入 + 子目录（finance/knowledge/code/sysctl）
  扫描注册（子目录名即 domain，`_` 前缀跳过）→ 预选点名 + lint → 激活 schema

技能 vs 工具的分界：
  工具 = 一次确定性调用（转调函数，结果回注上下文）
  技能 = 多步编排（子进程 + 白名单 + 产物落盘，§5.3）
  ★ 二者**在预选层合流**（2026-10-17）：技能目录排在工具目录之前，LLM 一次点名两者；
    技能的 frontmatter 声明工具是方法论合同，参与工具补位（见 §3.3）。
    换言之：技能不再是"工具面之外的东西"，而是**工具面的上游约束**。
  先例：skills/strategy-debug 把 auto/tools 的 why/debug/doctor 包成子进程 4 个导出
        （零第二份规则；chat_why 是其退役前的轻量聊天壳）——注意这些是**子进程导出**，
        不是 agent 工具，声明时只写 agent 侧入口 run_skill
```

| 坑 | 说明 |
|---|---|
| 每轮现算工具面 | 框架只在 init 算一次；不 override `get_model_query_kwargs` 则激活无效 |
| 预选输入只认 `last_user_query` | 剥掉 prefetch 注入块，否则 goal 被历史个股带偏 |
| `run_` 前缀硬拒 | admission 的 `WRITE_PREFIXES` 把 `run_*` 一网打尽 ⇒ **只读语义的桥函数取名也要避开**（§5.7 的 `agent_backtest_strategy` 即因此命名） |
| fail-open 边界 | 工具挂不杀请求但必须 trace 留痕；"看得见调不动"比挂更糟 |

### 5.7 agent × market_cn/auto 回测桥（设计态，2026-10-15 立项；未实现）

用户裁定三原则：① **独立桥**——不侵入/破坏 agent 与 auto 两套架构；② **直传策略**——agent 自己想出的策略直接给 auto 回测；③ **不污染**——不影响其它回测链路中的数据。

⚠️ **2026-10-15 复核（数据流缺口）**：立项稿把 ①② 写成 `proposal.apply` 写活 yaml、③ 写成把 `.py/.yaml` 丢进 `strategies/`、执行写成同进程 `run_all`。这三条**同时违反原则 ①③**：

| 立项稿做法 | 实际串扰 |
|---|---|
| `proposal.apply` / 改活 `strategies/<key>.yaml` | `_yaml_doc` 按 mtime 热读；生产 scan/monitor/**别人的** `run_all` 下一轮就吃到 agent 改过的门 |
| 新策略落 `strategies/` | `autodiscover` 拾取；重复 key 直接抛；`strategy_keys()` 并进 store 查询/清理范围 |
| 同进程调 `run_all` | 共享 `_REGISTRY` 单例、`strategies/*._SPEC` 懒缓存、`cross_section._POOL` 单槽、`param_scan` 式 `default_params` 实例覆写；与盘中 scan/其它回测互踩 |
| 能力层 60s / `run_*` 前缀硬拒 | 全盘 5k 票远超 60s；函数名踩 `WRITE_PREFIXES` 会被 loader 当写操作拒 |
| 接到现有 `tools/finance/backtest_tools.py` | 那是 **指标/脚本策略链**（`BacktestService` → `qd_backtest_runs`），与 auto 折叠回测是两套口径 |

修正后的数据流（原则③的根 = **子进程 + 作业目录 overlay，永不 apply 到活策略树**）：

```
agent（LLM 想出策略假设："断板后缩量回踩 5 日线，胜率/盈亏比如何？"）
 ├─ 个股/小集合（默认）→ 工具 agent_backtest_strategy（三级能力层；名字避 run_ 前缀★）
 └─ 全盘            → 技能 skills/auto-backtest（§5.3 子进程+产物落盘；能力层 60s 扛不住）
        └─ app/agent/chain/backtest_bridge.py（独立桥：载体解析 / overlay 物化 / 预算 / 归一化 / 落盘）
            ├─ ① 载体 → 作业目录 data/backtest_bridge/jobs/<job_id>/
            │     yaml overlay +（③才有）.py；validate 用 proposal.py（只校验，禁止 --apply）
            ├─ ② 预算钳制：QD_BT_MAX_DAYS / QD_BT_MAX_CODES / QD_BT_TIMEOUT / QD_BT_MAX_CONCURRENT
            └─► 子进程 python -m app.market_cn.auto.backtest_cli
                  env: QD_STRATEGY_YAML_OVERLAY_DIR=<job>  （子进程才读 overlay）
                  公开入口仍是 run_all / backtest_stock → replay → fold_range → stdout JSON
            ←─ ③ 归一化 summary（n/winrate/pl_ratio/ret_buckets + meta{git_sha,effective_params,overlay_digest}）
            ←─ ④ 桥自有 JSONL：data/backtest_bridge/runs/<date>_<job>.jsonl
        └─ 回 agent：解读结论；（可选）§5.4 记一条 claim——回测假设可被 T+N 问责
```

与现网两条回测链的关系（必须画开，否则工具预选会把「回测」送到错链）：

```
用户说「回测」
  ├─ 指标/脚本策略（strategy_id 整数）→ 已有 run_backtest → BacktestService → qd_backtest_runs
  └─ auto 折叠策略（strategy_key 字符串 / proposal / 新 .py+.yaml）
        → 本桥 → backtest_cli → 内存 trades；零写 qd_backtest_runs / qd_dragon_signals
```

策略载体三档（用户拍板三档全上；物化目标 = **作业目录**，不是活 `strategies/`）：

| 档 | 载体 | 校验/红线 | 回滚 |
|---|---|---|---|
| ① proposal | 对现有策略 yaml 的 JSON（`param`/`gate_expr`/`gate_enabled`/`gate_add`/`gate_del`） | `proposal.validate` 全套红线（路径白名单改成「overlay 里的 `<key>.yaml`」；选择集须附 stability+pool_check；不删 qualify；as-of 禁正偏移）。**禁止 `apply --apply`** | 删作业目录即回滚；活 yaml 从未改过 |
| ② gate_add | ① 的子集：只加门，expr 限 `gate_stdlib` + 该策略已注册私有函数 | 同① | 同① |
| ③ 新策略 | `.py`（`@register` + 折叠契约）+ `.yaml` 成对放进**作业目录** | 子进程 `importlib` 按路径加载，key 必须 `agentbt_<job>_*` 前缀（防撞生产 key）；折叠契约三方法非基类；yaml 过 as-of 静态检查。**禁止写入 `app/market_cn/auto/strategies/`** | 删作业目录；生产 `autodiscover` 看不见 |

auto 侧唯一允许的薄钩子（原则①的「不破坏」边界——加法，默认关闭则行为与今日逐字节相同）：

- `_paths.STRATEGY_DIR` / `evaluate.load_strategy` / `strategies._yaml_doc`：若 env `QD_STRATEGY_YAML_OVERLAY_DIR` 下存在 `<key>.yaml`，**子进程**优先读它。未设 env ⇒ 现路径。生产进程不设此 env。
- 不改 `run_all` / `backtest_stock` / replay / fold / scan / store 的判定与写域。
- `proposal.py` 已有 `--strategy-dir`，validate 直指作业目录，零改也能用。

隔离清单（原则③；「数据」= 库表 + 进程内单例 + 磁盘策略树 + 生产缓存，四层都要列）：

| 不碰 | 为什么 |
|---|---|
| 活 `strategies/*.yaml` `*.py` `config.json` `.history/` | 物化只进作业目录；禁止 apply |
| `_REGISTRY` / `_*_SPEC` / `cross_section._POOL` / 实例 `default_params` | 子进程私有；父进程（Flask/scan/其它回测）零共享 |
| `qd_dragon_signals` / `qd_watchlist` | 生产 scan/rebuild/monitor 写域 |
| `qd_backtest_runs` / `qd_backtest_trades` | 指标回测链；混口径即污染 |
| `window_cache` 写路径 | `run_all` 日线主路走 `fetch_klines_batch`（不进缓存）；禁止桥调 `load_windows`/`scan`/`rebuild`。`load_market_gain` 会读滑动缓存——桥不传这条路径 |
| `daily_universe` | agent 采集链，桥不需要 |
| `run_scan` / `rebuild` / `monitor` / `store` 写函数 | 生产写者 |
| 共享表零写 | 桥只写 `data/backtest_bridge/**` |

JSONL 一行字段：`ts / session_id / job_id / strategy_key / carrier / overlay_digest / scope(codes|all) / days / stats{n,winrate,pl_ratio} / meta{git_sha,effective_params} / pid / conclusion_ref`。

实现落点见同目录 `backtest_bridge_plan.md`（TDD 先行）。代码落点：`app/agent/domain_packs/finance/backtest_bridge.py`（**pack 层六件之一**，2026-12-15 迁移；迁移前后对拍行为冻结）＋ `app/agent/tools/finance/auto_bt_tools.py`（**不**塞进现有 `backtest_tools.py`）＋ `skills/auto-backtest/` ＋ overlay 三行钩子 ＋ 守卫（桥不 import auto 写者、不碰四张表、作业目录不得位于 `strategies/`）。

> **施工回填（2026-10-15，双泳道已建成；署名：Trae agent / backtest_bridge_plan·Task 9 批次F）**：
> 上面的设计与缺口分析已全部落地（9 任务，批次A-E；施工中的计划修订 v2-v6 见 `backtest_bridge_plan.md` 文末；改进 A~N 逐条锚点见 `backtest_bridge_plan.md` §0）。设计者只需知道以下**与计划初稿不同的终态结构与不变量**：
> 1. **overlay 三钩子**（批次A）：`strategies/__init__.py` 的 `_resolve_yaml_path`（`_yaml_doc` 的路径解析统一走它）与 `_import_overlay_modules`（`autodiscover` 尾部，模块名 `qd_overlay_<stem>` 防撞 sys.modules；AST 静态预检 key 必须 `agentbt_` 前缀——不 exec 就能拒；exec 失败 `sys.modules.pop` 清残留，防"命中即永不重试"）；`evaluate.py::_overlay_yaml_path`（core 不反向 import strategies，自带薄实现——刻意的双份路径逻辑，非漂移）。
> 2. **桥核心 v4 修正**：existing 载体 key 单一事实源 = `carrier["key"]`（`strategy_key` 参数仅作回退，`carrier.get("key") or strategy_key`）；proposal 形状校验前移 Phase1（畸形入参不落任何盘）；`_assert_guards` 上移 **mkdir 前**（写域白名单先于任何写盘）；作业目录包含判断以 `os.sep` 锚定（`strategies_backup` 类兄弟目录不误拒）；`backtest_cli._build_report` 补 `meta` 纯字段透传（`report["meta"]` 回读 git_sha/effective_params 契约闭环）；`_manifest_is_stale` 判死超期 running（崩溃残留不锁桥）；posix `start_new_session` 杀树不误伤桥自己；scope=codes 空 codes 直接拒绝（堵 MAX_CODES 静默绕过）。
> 3. **载体规整单源**（批次C，v5 根修）：`backtest_bridge.parse_carrier` 是工具面/技能面共用的唯一入口——分发、days 归一、形状校验只此一份，技能 `run.py` 不再有降级副本（半③档不再静默路由成 existing）。失败形态统一 finance 域约定**裸 `{"error": ...}`**（`_fn_adapter._to_output` 单键判据才置 success=False；双键 `{"ok","error"}` 会把失败误标成功）。
> 4. **源码守卫单源**（批次D）：`tests/_ast_guard.py::_ast_violations(source, *, import_prefixes, call_names, package)`——import 前缀边界匹配 + 调用名（Attribute/Name）断言 + 相对 import 按 package 解析（解析不了 = fail-closed）；三静态 import 形态全闭环。svc CLI 守卫 3 个全部 AST 级（docstring 解释权恢复，改进 N 兜现）。
> 5. **svc 泳道与口径诚实**（批次E）：manifest 以 `lane` 字段区分双泳道、`_spawn_and_wait` 共用；`backtest_svc_cli.py` 只调 `run_strategy_snapshot`，persist_run/ensure_storage_schema 仅存于 docstring（零落库是铁律不是开关）；market 枚举单源 = `app/data_sources/factory.py::SUPPORTED_MARKETS`（7 市场公开 frozenset，工厂加市场自动跟进，桥不硬编码）；`cost_model` 口径标注——显式 `0` = 零费率毛收益、`None` = 引擎默认，summary 记 `source`，不造隐式费率默认值；svc 结论按「探索性参考」进 answer（问责边界在工具 docstring，`lane=svc` JSONL 可过滤）；user_id 全链透传（工具→桥→snapshot spec→CLI→Resolver，CLI spec 驱动故不加 argv）。
> 6. **不变量**：`services/backtest.py` **零改动**（桥只读消费，回填时已核实零引用桥/钩子符号）；测试终态 `tests/test_backtest_bridge.py` 23 例 / `tests/test_auto_bt_tools.py` 24 例 / `tests/test_auto_overlay_hooks.py` 8 例，各自独立全绿（venv 解释器、backend 根 cwd，不与现网基线混跑判成败）。
> 7. **执行域钉死**（改进 F，终态约束）：一期 `exec_engine="daily"`——双泳道回测引擎执行域固定 daily（桥签名默认值即 `"daily"`，`backtest_bridge.py` 作业入口注明"由调用方保证"），intraday/auto 的 1m 精修路径取数缓存行为未验证，二期验证只读后再放开；manifest/summary 记 `exec_engine` 供审计。
> 8. **claim 闭环归属**（改进 G，终态裁定）：**桥不记 claim**——回测结论不直接写 claims 表，agent 把结论写进 answer，由主请求 finalize 流程经 `chain/intake.record_decision`（闸门→提取→落库）自动接住；JSONL 只留 `conclusion_ref`（=session_id）作关联。svc 泳道结论按「探索性参考」表述（`lane=svc` 可在 JSONL 过滤），不与 auto 泳道结论同权重进 T+N 判定闭环。⚠ 澄清：上文立项稿数据流图中「（可选）§5.4 记一条 claim」字样已被改进 G 终态裁定取代——桥不记 claim，主流程接住，该行仅存历史价值。
> 9. **E/A/I 落点补充**：`apply --strategy-dir <作业overlay> --apply` 是唯一物化通道（禁的是活树 apply；`.history` 备份随 `--strategy-dir` 落在作业目录内）；摘要只搬 `stats`，**桥绝不重算指标**（口径单源 `core.backtest._summary`）；子进程固定 `cwd=backend_api_python` 根（CLI 的 `.env` 读取与 `python -m` 模块解析都依赖它）。
> 10. **状态澄清**：§5.7 回测桥自 2026-10-15 起为**已建成终态**（本章标题及 §8 配置表中「设计态/未接线」表述仅存历史价值）；§8 表中回测桥 env 默认值与代码不符——以 `backtest_bridge.py` 常量区为准：`QD_BT_MAX_DAYS=365` / `QD_BT_TIMEOUT=900` / `QD_BT_MAX_CONCURRENT=1` / `QD_BT_JOB_TTL_DAYS=7`（`QD_BT_MAX_CODES=50` 不变），表值 120/50/120/1 系立项稿预填，勿按表配置。

---

## 6 精巧处

1. **每轮现算工具面**：override `get_model_query_kwargs` —— 框架只在 init 算一次，不 override 则激活无效。
2. **预选输入只认 `last_user_query`**：剥掉 prefetch 注入块，否则 goal 被历史个股带偏。
3. **lint 加法先于减法 + 有补位不作废**：减法性规则曾把资金流工具全清空。
4. **域兜底 `fallback_domain_tools`**：宁可补 4 个也不能落回裸工具面。
5. **分层 fail-open**：既省每轮 token，又不制造"工具看得见调不动"的死胡同。
6. **未激活直调就地激活**：把"分层"的成本转嫁给真正用到的那一次调用。
7. **技能渐进式注入 + 会话去重**：同一技能连续命中时从 2419 → 101 字符。
8. **resource 路标只在 `list_resources()` 非空时才给**：无条件给会诱导必然失败的调用。
9. **指针不写"见上方历史"**：上下文压缩会改写历史 ⇒ 指针必须给 `read_skill(name=...)` 自取全文的路径。
10. **执行型技能走子进程白名单**：超时可击杀 + 崩溃隔离 + 主上下文 O(摘要)。
11. **追责闸门前置**：判不出来就不入库（宁漏不脏），避免用噪声训练权重。
12. **观测只计数**：不让观察演变成自动调参。
13. **执行型技能只注分发卡片**：正文既费 token 又诱导主对话硬跑。
14. **权重乘子冷启动 bit 级一致**：`score × (0.5+0.5×weight)` 但阈值仍看原始词典分 —— 调序不过滤。
15. **技能空结果也是结果**：盘后空筛是合法结论，不得回退主对话硬跑重现一遍。
16. **判定口径单一真源**：`chain/label_spec.py` 一张 `HOLDS` 表，持有期单位恒为**交易日**，旧名不留别名（附录 C）。
17. **Δp 的对照臂是免费的**：`p_base` 由冻结模型顺手算出，零额外采集（下编 §11）。
18. **不可复算的证据只作分组变量**：防止把主观判断合法化地塞进点估计（下编 §18.2）。

---

## 7 易错点与设计陷阱

### 7.1 导入与路径（**P5 起统一 `app.agent.*`**；下表前两条是坑史，后三条仍有效）

> ✅ **P5 导入现代化（2026-10-13）已根治本节前三条的病根**：`app/agent/` 不再进
> `sys.path`，全包统一**单一模块名 `app.agent.*`**（`app/__init__.py` 头注即记录），
> M-1「同一份源码两套 module 对象」病根消失。实测**活代码裸名 import 0 处**
> （仅 `tmp/*.bak` 备份件残留），`ensure_path_order()` **全仓已不存在**。
> ⇒ 下表标注 ✅ 的三条**不要再照着改代码**，保留只为理解历史；标 ⚠️ 的三条仍然有效。
> ⚠️ **守卫缺口（2026-10-13 发现）**：P5 的红线守卫 `tests/test_v6_import_modernize.py`
> （断言零裸名 / 零 sys.path / 零断裂引用）已随 **P16 归档**到
> `del/agentcore_retired_20261013/tests/`，**现无守卫** ⇒ 有人重新引入裸名 import
> 或 `sys.path` 注入不会 FAIL。建议从 `del/` 取回该守卫（它守的是 P5 契约，与
> agentcore 是否退役无关），或补一条等价断言。

| 坑 | 说明 |
|---|---|
| ✅ **（P5 已根治）`app/agent` 必须排在 `app/` 之前** | 旧世界：裸名 `import utils` 会命中 `app/utils`（23 个裸名全错位），故有 `ensure_path_order()` 保序。**现况**：裸名 import 与 `ensure_path_order()` 均已随 P5 删除，**无需再管 sys.path 顺序** |
| ✅ **（P5 已根治）`chain.X` 与 `app.agent.chain.X` 双模块实例** | 旧世界：`app/agent` 被单独加进 `sys.path` ⇒ 两套路径各有一份模块、模块级常量互相独立，测试须 patch 两条路径。**现况**：单一 `app.agent.*`，只 patch 一条 |
| ⚠️ **`skills/market-screener/common.py` 的路径层级** | 曾按"..×3"算成 3 层，实为 4 层 ⇒ 把 `app/` 插到 sys.path[0] ⇒ 9 个 finance 工具静默挂掉，而**能力层补位把缺口掩盖了**。改包内路径时仍按实数层级核 |
| ⚠️ **`cron_worker` 不是顶层名** | 必须写全 `from app.agent.cron.cron_worker import start_cron_worker`（`app/__init__.py` 即此写法）。裸名 `cron_worker` 根本不存在 ⇒ ImportError 被吞 ⇒ 定时任务从未启动 |
| ⚠️ **判定"是否真执行"查标志位** | 别靠日志（logger propagate 不可靠），查 `_worker_started` 这类状态标志 |
| ⚠️ **`python -m` 跑 smoke 会误报** | `-m` 会先导入 `app.agent.scripts` 包，留下长名键 ⇒ test_29 判"无 `app.agent.*` 长名键"失败。必须 `python app/agent/scripts/qd_smoke.py` |
| ⚠️ **扫 import 要覆盖三种形式** | `A.B.C` 连写、`from A.B import C`，**以及相对 import**（`from .rag.retriever import X` 须按所在包解析成绝对名）。只扫前两种会把包内相对引用漏成"零引用"（2026-10-13 差点据此误删 `rag/`/`audit/`） |

### 7.2 工具面

| 坑 | 说明 |
|---|---|
| **管线函数被注册成工具** | 非工具模块统一改 `_` 前缀（`_base` / `_provider` / `_em_utils` …），扫描器对 `startswith("_")` 天然跳过 ⇒ 目录名即契约，**不需要任何名单**。别照旧文档补 `_NOT_TOOLS`——加了等于回退 |
| **模块导入失败 = 静默降级** | 只 warning 没人看 ⇒ 落 `_TOOL_MODULE_IMPORT_FAILURES`，由 smoke test_30 断言为空 |
| **★ 工具描述就是给 LLM 的契约** | docstring 首行承诺了实现不返回的字段 = 教模型承诺拿不到的数据（2026-10-17 实锤两例：`get_realtime_quote` 承诺换手率/量比/PE/PB/总市值、`get_order_book` 承诺换手率/PE/市值，返回里都没有）。**改实现必须同步描述**；撤承诺要**同时给出路**（该口径去哪个工具取），否则模型只能写"未获取"。守卫对着 `func_to_openai_schema(...)["function"]["description"]` 验 |
| **★ 声明 ≠ 存在：frontmatter 的 `tools:` 要对着"可调全集"核** | 技能声明的是 **agent 工具**；执行型技能的 `run.py` 导出函数（`why_strategy` 等）**不在注册表里**，声明它们等于制造幻觉。判"死名"要用**三来源并集**（agent 注册表 ∪ `ToolProvider.list_tools()` ∪ `capabilities.load_admitted()`）——⚠️ 单用注册表会因能力层挂载时序**单跑绿全量红**。✅ **2026-11-28 P6 已合同化**：加载期逐名强校验 + 正文 lint（§3.4），幽灵名技能直接 unavailable，不再依赖人工核对 |
| **★ 读内核内部契约会静默失效（F15）** | `getattr(model, "token_stats", None)` / `hasattr(agent, "_do_compact")` 这类访问，内核改名**不报错、只拿默认值** ⇒ cached 落库恒 NULL（F10）、轮界压缩静默不触发（F12），**无人知**。K1 压平前走 `upstream_compat.py`（唯一入口，探测+记痕+问责）——**该文件已随压平删除**，契约访问现直接落 `kernel/`（仓内可控，升级走 B5 三方 diff）；守卫 `test_v36` 用 AST 禁生产码（`app/agent` 除 `scripts/`）出现这 5 个字段名的读取/导入。结构性 import（`MimocodeAgent` 等）会响亮 ImportError，**不在收口范围** |
| **★ ToolResult 的 `output` 一字段两用（F16）** | 改造前 `output: Any` 同时承载结构化数据与给模型的文本（`to_str()` 同字段转换）⇒ **trace 记的 ≠ 模型拿到的**。现 `ToolResult.metadata` 承载结构化元数据、`to_str()` 不序列化它；`_fn_adapter` 经 `from_raw()` 构造并把 `result.metadata` 合并进 `ToolOutput.metadata`。改执行出口必须守**逐字等价**（v37 用 13 样本 oracle 冻结改造前后文本） |

### 7.3 数据库与统计

| 坑 | 说明 |
|---|---|
| **游标行是 dict（RealDictRow）** | 必须 `row['k']`；`row[0]` KeyError、`for a,b in rows` 解包出列名（全静默）。裸 psycopg2 那几处是 tuple 行，**别一起改** |
| **`SELECT COALESCE(MAX(id),0)` 必须起别名** | 否则列名是 `coalesce` ⇒ 清理逻辑被静默跳过 |
| **`%m-%d` 丢年份** | 日期一律 `%Y-%m-%d` |
| **统计推断三坑** | ① AUC 写成补角；② 平移置换只能平移"标签序列"，平移值序列零分布退化；③ **跨基数比较**（过滤后 n 变小/NaN 静默丢样本 ⇒ "过滤提升"多为假象） |
| **★ 名义案例数 ≠ 独立簇数** | 同一只股连续几天的案例高度相关，UI 上「案例数 30」会让使用者高估置信度。**所有对外计数必须双报**（下编 §10.4） |
| **★ stock_code/stock_name 列宽** | 迁移初版 VARCHAR(10)/VARCHAR(50)（`migrations/qd_traces.sql`、`agent_v3.sql`），与 `chain/store.py` 写入前 `[:32]`/`[:64]` 截断不匹配——多标的 `'600519,000858'`（11 字符）超宽触发 `StringDataRightTruncation`，`save_tree` fail-open 吞掉 ⇒ **整棵决策树静默丢失**。修复双轨：存量库跑 `migrations/qd_agent_traces_stock_code_varchar32.sql`（幂等 ALTER 放宽）；全新部署由 `chain_evaluation.sql` 直接建 `VARCHAR(32)/VARCHAR(64)`。**改列宽必须迁移与代码截断两侧同步** |
| **★ 全新部署 DDL 口径** | docker-compose 只挂 `init.sql` + `chain_evaluation.sql`（后者 = 闭环表自包含合并 DDL，幂等可重跑）；其余 feature migration（agent_v3~v8、`qd_agent_weights*` 等）**不进** initdb。app 侧仅五组表有代码级 CREATE 兜底（experiences/cases/messages/pgvector/tail_recall）。**新增闭环表必须同步 chain_evaluation.sql**，否则全新 Docker 环境整条闭环断链（存量手工库不受影响） |
| **eval worker 双启动点** | `agent.py` 装配期与 `app/__init__.py` 各调一次 `start_eval_worker()`——靠同模块单例 + `is_alive` 防重入（历史上双 import 曾造出双 worker）。改动任一处启动点前，先确认防重入前提仍成立 |

### 7.4 行为一致性（prompt 与代码会漂移）

| 坑 | 说明 |
|---|---|
| **prompt 文案 vs 代码行为** | 曾出现 `qd_system.txt` 写"未激活直接调用会失败"，而代码是 fail-open —— 模型被误导绕远路。**改分层/改 fail-open 必须同步 system prompt** |
| **compaction 会改写历史** | 任何"见上方历史"式的引用都会失效。指针必须给可自取的 `read_skill(name=...)` |
| **会话去重键要同口径** | `_skill_seen` 的键必须 `str(session_id)`，与 `_get_agent` 一致 |
| **格式化类组件 = 一整轮 LLM** | `formatters/` 已因延迟摘除（稳态 11.7s）。恢复前必须满足：有超时 / 轻量模型 + max_tokens 上限 / 可选触发 |

### 7.5 验证方法

- **负向验证必须确认缺陷真注入**：曾因 heredoc 转义出错导致缺陷没注入却跑出全绿，差点误判"护栏失效"。改为落盘脚本（`inject`/`restore`）+ 断言还原后与原文字节相等。
- **env 类改动优先用真旋钮做负向验证**：如 `QD_ON_DEMAND_TOOLS=actor` 复跑。
- **护栏判据要可证伪**：新增判据后跑一次「注入缺陷 → 必须 FAIL → 还原 → 必须 PASS」。口径收口批的变异检验实测 **8/8 全被抓到**。
- ~~⚠️ `llm_inputs.log` 的 `TYPE=` 标签是启发式，不等于实际用途~~（2026-10-15 **已根除**）：该调试转储（`mimoagent/models/openai_chat.py::_debug_dump_messages`，受 QD_LLM_DEBUG 控制）是历史调试产物，随 mimoagent 重装为纯净上游版（只打 `patches/mimoagent_windows.patch`）已从包内移除，`llm_inputs.log` 不再产生。保留两条教训：① **第三方包内的行为升级即被覆盖，别去改它**；② 启发式二分标签曾把所有不带 tools 的轻量调用错标成 `PRESELECT预选`（含 C3P 证据抽取 / resolver），排查看 system prompt 别信标签。

---

## 7.5 整体审核发现与待优化项（2026-12-10 代码审计结论）

> 本节基于 app/agent 全量源码审计（链路/数据流/健壮性/闭环/bug），只记结论与待办，细节见代码：

**待优化项（按投入产出比）**：

| # | 项 | 级别 | 落点 | 状态 |
|---|---|---|---|---|
| 1 | JSONL 原子写（tmp+replace+文件锁，aggregator/context_frame/evaluator 收口） | 修 | `chain/` | ✅ 已收口（`utils/jsonl_io.append_jsonl` 跨进程锁+fsync+原子追加，trace/metrics/卡片指标全走它） |
| 2 | 可观测性 fail-open 分级（trace.emit except 至少 warning 一次；fail-open 链结构化 error 事件进 trace） | 修 | `qd_agent`/`utils/` | ✅ trace_adapter warn-once 去重已落地 |
| 3 | **闭环断层决策**：calibration→p_final 止于 JSONL，未接回模型选择/技能排序——明确补通路或承认离线研究降级文档承诺 | 决策 | `chain/calibration`/`weight_feed` | ✅ CR-1 已修（upsert_weight 签名统一，四层权重回写链复活）；P3 接线已通（§21.2）；行为反哺通路（权重→预选/技能排序）仍只到 domain 粒度——按 O-6 裁定"限展示"；后续按 `app_agent优化方案_20261218.md` B1（教训反哺双口）推进 |
| 4 | RAG pg_vector_store：异常路径 close、向量落维度、zip 对齐 assert、DashScope api_key 函数注入 | 修 | `rag/` | 待专项 |
| 5 | 权重反馈口径统一（weight_feed vs calib_feed T+N 窗口、去重单一函数；evaluator 外层 except 拆 per-layer） | 修 | `chain/` | 🟡 P4-4 表拆分已落地（口径单义）；窗口/去重统一待专项 |
| 6 | skill 装载脆弱（裸名模块导入改包内相对导入/注册表名映射） | 加固 | `skills_adapter` | 待专项 |
| 7 | OpenAI FC 单格式（以嵌套为准，Tool ABC 扁平格式加 shim 或删） | 清理 | `tools/_base` | 待专项 |
| 8 | 回测并发（manifest 计数升级文件锁） | 加固 | `chain/backtest_bridge` | 迁 pack 后仍待专项（`domain_packs/finance/backtest_bridge.py`） |

**与本方案的关系**：#1~#5 属评估闭环层/健壮性（`evaluator`/`store`/`sampler` + DDL + 执行核，同域分开立项）；#6~#8 属工具/skill 装载面。域拔插化（§3.15）管抽取契约层，与上述不重叠。**共享前置 = `qd_agent_claims.domain` 列**（claim 级域归属落库 + 闭环层按域统计均依赖，additive 补列见 §3.15）。

---

## 8 配置说明（`QD_*`）

| 变量 | 默认 | 作用 |
|---|---|---|
| `QD_ACCOUNTABILITY` | 1 | 追责总开关 |
| `QD_CLAIM_JUDGE` | - | 阶段B LLM judge（默认关） |
| `QD_TOOL_PRESELECT` | 1 | 工具预选总开关 |
| `QD_PRESELECT_GATE` / `_HINTS` / `_MAX` | 1 / "" / 8 | 域特征闸门与预选上限 |
| `QD_TOOL_TIER_MODE` | tiered | 分级口径 |
| `QD_EXTRA_CORE_TOOLS` | "" | 追加必注入工具。★ **2026-11-28 P3 裁定：保留为 env 逃生门**——默认空、无硬编码名单、无同步义务；换领域失效的病根已由预选派生表结构性免疫，退役反而砍运维手段（强核注入/lint 保护），不矫枉过正 |
| `QD_ON_DEMAND_TOOLS` | `actor,run_skill,task,edit,read,write,glob,grep`（8 个） | **反向旋钮**：把必注入降级为按需（config 基座） |
| **`QD_TOOL_CONNECT`** | "" | ★ **T7 覆盖层**（2026-10-17 接线）：`工具=态` 多条覆盖 config 基座，`;`/`,` 分隔；值域 `resident`/`deferred`/`disabled`/`capability`；非法值 **fail-loud**（ERROR + 登记，不静默）。支持**组级**条目（组表见 `preselect/tool_groups.py`）。例：`get_sector_board=disabled` |
| ~~`QD_PRESELECT_CATALOG_MAX`~~ | — | ✗ 预选退役（12-24）后失效（`shrink_catalog` 随预选 LLM 下线） |
| ~~`QD_PRESELECT_CAP_FOLD`~~ | — | ✗ 同上（能力层组面折叠随预选下线） |
| ~~`QD_PRESELECT_SKILL`~~ | — | ✗ 同上（技能段进预选随预选下线） |
| ~~`QD_PRESELECT_SKILL_TOOLS_MAX`~~ | — | ✗ 同上（声明工具补位随预选下线；补位现由 prefetch 卡片分支处理） |
| `QD_MAX_ACTIVE_TOOLS` / `QD_AUTO_ACTIVATE_MAX` | 12 / 8 | 激活上限 |
| `QD_CAPABILITIES` | 1 | 三级能力层总开关 |
| `QD_TOOL_PROBE_LIVE` / `_TTL` | "" / 600 | 启动期可用性探测 |
| `QD_CONTEXT_WINDOW` / `QD_COMPACT_WINDOW` | 65536 / - | 上下文窗口（统一由 `_context_window()` 读） |
| `QD_COMPACT_NOTES` / `QD_COMPACT_RATIO` / `QD_COMPACT_THRESHOLD` | - / 0.55 / - | 压缩纪律与触发阈值 |
| `QD_STEP_LIMIT` / `QD_STEP_SCALE` / `QD_EVAL_STEP_LIMIT` / `QD_EVAL_TIMEOUT` | - / 3 / 8 / 240 | 步数与超时 |
| **`QD_JOB_STALL_SECONDS`** | -（= 沿用各调用方 timeout） | ★ **F26-D1**（2026-10-18）：`exec/job_runner` 停滞看门狗全局提前杀阈值；目录内任何文件 mtime 算进度信号，超期未更新判死杀树。未设/0/负/非法 ⇒ 不提前杀（纯墙钟）。⚠️ 单产物长作业（技能流水线只在收尾写 result.json）设小了会误杀 |
| **`QD_SKILL_RUN_TIMEOUT`** | 600 | ★ **F26-D2**（2026-10-18）：`run_skill` 流水线墙钟（秒）；0/负/非法回落 600。到点杀**进程树**（此前 subprocess.run 只杀直接子进程） |
| **`QD_BENCH_MAX_ROLLOUTS`** | 5 | ★ **F19**（2026-10-18）：`qd_bench run --num-rollouts N` 的 N 上限（预算闸门，防误触烧钱）；未设/0/负/非法 ⇒ 告警回落 5。N 超上限 ⇒ 触服务前拒绝（exit 2）。每轮仍受 `AGENT_RUN_TOKEN_BUDGET` 约束 ⇒ N 轮总成本 ≈ N × 单轮 |
| `QD_WEIGHT_TTL` / `QD_FEED_MIN_SAMPLES` | 600 / 5 | 权重快照 / 慢调最小样本 |
| `QD_RESOLVER` / `QD_RESOLVER_CLARIFY` | 1 / 1 | 实体解析总开关 / 只反问 vs 只解析 |
| `QD_EVIDENCE_REVIEW` | 1 | 证据自审总开关（默认开；`_REWRITE`/`_RETRIES` 已随 2026-12-18 重写链移除而退役） |
| **`QD_CARD_*`** | shadow | 能力卡单卡开关（`QD_CARD_LEDGER` 等，值 shadow/active/off；`QD_CARD_CTX_BUDGET`=4000 token、`QD_CARD_CALLS_BUDGET`=4 为全局预算，见 §3.16） |
| `QD_POST_MARKET_BATCH_EVENT` | post_market_batch | 盘后批次事件名（env 可覆盖，scheduler 门控收敛常量） |
| `QD_PROVIDER_MAP` / `QD_CODE_VERSION` | - / unknown | 供应商映射 / 版本标识（**构建期注入**：Dockerfile `ARG`→`ENV`，运行期不读 `.git`） |
| `QD_PRESELECT_PAIRS_FILE` / `_COOC_FILE` / `_MIN_PAIRS` | - / - / 50 | K：配对落盘 / 共现权重 / 加权生效最小样本 |
| `QD_BENCH_DIR` | - | 评测与对照报告存档目录 |
| `QD_DISPATCH_COST_MAX` / `QD_DISPATCH_QUALITY_TOL` | 0.40 / 5 | B 对照判定阈值 |
| `QD_AB_ARMS` | `dispatch,inline` | 分发 A/B 对照臂顺序 |
| `CASE_MEMORY_ENABLED` | 1 | 案例记忆总闸（⚠️ 非 `QD_` 前缀） |
| `AGENT_RUN_TOKEN_BUDGET` / `AGENT_RUN_TOOL_CALL_BUDGET` | 200000 / 60 | 单 run 成本硬预算（已接线：`_account_budget`） |
| `AGENT_DAY_TOKEN_QUOTA` | 2000000 | 单用户日 token 配额 ⚠️ **仍未接线**（`add_day_usage` 无调用方） |
| `QD_MAX_OBSERVATION_CHARS` | 30000 | observation 字符闸门（上游设为 0=关闭，本项目必须开） |
| `QD_RUN_STEP_CAP` / `QD_RUN_STEP_GRACE` | 0 / 3 | 单请求累计步数上限 |
| **下编新增** | | |
| `QD_BAR_FREQ` | `1d` | 证据的 K 线频率（`label_spec.bar_freq()`）；分钟线暂不开库 |
| `QD_EV_MAX_CELLS` | 12 | 条件空间上限（格） |
| `QD_EV_KEY_DIMS` | `regime,vol_bucket` | 条件键维度（可选 `theme_heat`，加上就 27 格超预算） |
| `QD_AGG_LOGIT_MAX` | 0.4 | Δlogit 上限（约 ±10pp） |
| `QD_CF_VOL_LOW` / `_VOL_HIGH` | 0.12 / 0.22 | 情境帧波动分档（年化） |
| `QD_CF_HEAT_LOW` / `_HEAT_HIGH` | 0.5 / 1.5 | 情境帧题材热度分档（头部板块均涨幅 pct） |
| `QD_CF_INDEX_CODE` / `_KLINE_DAYS` / `_CLOSE_HM` | 000001 / 30 / 15:05 | 情境帧基准指数 / 回看天数 / 收盘时刻 |
| **C3P 接线（P2 新增）** | | |
| `QD_C3P_ENABLED` / `QD_C3P_MAX_CLAIMS` / `QD_C3P_BARS` | 1 / 2 / 120 | C3P 总开关 / 一次最多处理几条 claim / 取数根数 |
| `QD_C3P_LLM_MODEL` | `""`（=用全局模型） | ⚠️ **建议单独指定轻量快模型**：证据抽取是轻量 JSON 活，不需推理模型。未设时吃全局模型（`mimo-v2.6-pro` 类慢模型）⇒ 又慢又贵，直接加剧超时 |
| `QD_C3P_LLM_TIMEOUT` | **20** 秒 | ⚠️ **20s 对推理型模型 + 慢网关偏紧**（2026-10-13 实测当日 `APITimeoutError` 129 次、`APIConnectionError` 8 次；网关 `api.g2claw.com` 间歇性不稳）。超时本身不阻断主链（`extract_evidence` fail-open 返回 None 降级），但 mimo 的 tenacity 硬编码 5 次退避（4→60s）最坏要等 5×timeout 才放弃，用户体感是"卡住"。建议按网关实测中位延迟放大到 45~60s，或换轻量模型 |
| **§5.7 回测桥（设计态，未接线）** | | |
| `QD_BT_MAX_DAYS` / `_MAX_CODES` / `_TIMEOUT` / `_MAX_CONCURRENT` | 120 / 50 / 120 / 1 | 个股工具预算；全盘技能另用更宽超时。并发默认 1，避免与 scan 抢核 |
| `QD_STRATEGY_YAML_OVERLAY_DIR` | 空 | **只许子进程设置**。该目录下存在 `<key>.yaml` 则 `load_strategy`/`_yaml_doc` 优先读它。生产进程不设 |

> ⚠️ 上下文窗口**统一由 `QDAgent._context_window()` 读**：`QD_CONTEXT_WINDOW` > `QD_COMPACT_WINDOW`（旧名兼容）> `OPENAI_MAX_TOKENS` > 32768。
> ⚠️ 下列**非 env** 开关在 `QDAgentConfig`（继承自 mimo）：`AntiHackGuard` **默认开**；`wrap_up_hint` **保持关**。

---

## 9 回归基线

| 项 | 实测 |
|---|---|
| `compileall app/ scripts/` | ✅ 通过 |
| `qd_smoke.py` | ✅ **259 项**（40 个 test 函数）；**2026-10-22 实测 40 passed · 0 failed · 0 skipped**（259/259 断言口径）。⚠️ 口径演变：P12 写「256 项」、附录 F C-14 写「256/254」、2026-10-13 晚 255/257、2026-10-17 为 257/259、2026-10-18 为 258/260、2026-10-19 为 257/259（test_39 改制 -1 断言，见附录 AM）、2026-10-22 为 40 passed（259/261，pytest 壳，见附录 AP/AP.7/AP.8） |
| `qd_prompt_eval --validate` | ✅ 10 条任务 / 35 项断言；plan_* 断言 **17/19** |
| `qd_bench` | 25 题；真实端点首跑 **71.7**（coverage 81.5 / grounding 86.8 / claims 38.0 / structure 62.6） |
| `qd_dispatch_ab` | 首跑成本比 **0.889**（未达 0.40，见 D-18）、质量Δ +0.5 |
| v5 单测（pytest） | **162 passed / 1 skipped**（**14 个** `test_v5_*.py`） |
| 全量 `tests/` | ✅ **1627 passed / 4 skipped / 0 failed**（**2026-10-22 实测**，`pytest tests/ -q`；pytest.ini 已钉 `testpaths = tests`，裸 `pytest` 不会再递归进 `del/` 归档）。口径演变：716（2026-10-14 O-11）→ 1000+（2026-10-16 O1/O2）→ 1021（T7 接线 +21）→ 1045（skill 进预选 +16、契约修复 +8）→ 1102（批3 第一轮 F9/F10/F12/F13/F14/F17）→ 1135（批 4a/4b）→ 1169（批 4c F15/F16 +32、4c 收红 +2）→ 1184（批 4d F26 +15）→ 1241（批 4e：F18 qd_smoke 壳 44 + F19 qd_bench CLI 13）→ 1255（批 4f F21 blackbox 对照臂 +14）→ 1274（F22 A 口径对照 T1–T8 +19，见附录 AH）→ **1301**（EvalWorker 停摆自愈 B+C +27，见附录 AJ）→ **1374**（skill 阶段 3 Top-K，见附录 AK）→ **1408**（skill 阶段 4 反馈事件链，见附录 AL）→ **1423**（skill 阶段 5 软重排，见附录 AM）→ **1627**（v52 统一发现口 + 死代码清理/冗余收敛 + format_utils 移出同期增量，见附录 AP/AP.4）→ **1628**（旧 5 发现动词摘除后的守卫更新，见附录 AP.5）→ **1628**（工具三模块合并：执行层动词归并 + 旧 5 发现动词收拢为内部接口，见附录 AP.7；数字不变，结构收敛）→ **1627**（零名单改造：`test_v6_tools_base_split` 的 re-export 参数化用例移除 `_SUPERSEDED_BY_MERGE`，−1；见附录 AP.8）**。⚠️ **12-14~16 战役后口径注记**：本机 dev 环境缺 `mimoagent`/`apscheduler`/`psycopg2`/`lightgbm` 等依赖（requirements 未列 pytest/部分运行期依赖），全量套件存在**环境类收集 ERROR 与 failed**，非回归——定向回归（`pytest app/agent/cards -q` 26 passed、`test_v6_qd_agent_split` 18 passed、breakers/pack/label_spec 等战役批 100+ passed）为验收口径；全量绿需先补齐运行期依赖（venv 就绪环境以实测为准） |
| 工具面 | 注册表 **93**（窄口径：工具 **53** + 能力层 **40**；宽口径叠加 mimo 原生为 10-17 快照 **101**）；必注入 **8** / 按需 **85**。⚠️ 10-19 的 89 → 95 为附录 AN 无记录恢复事件（2026-10-19 用户裁定：保留恢复、正式登记）；**10-21 的 95 → 96 为附录 AO 用户补丁（新增 `get_price_stats`，有记录）；10-22 的 96 → 98 为 v52 统一发现口新增两个 common 工具（附录 AP2）；10-22 的 98 → 93 为旧 5 发现动词摘除（附录 AP.5）；10-22 的 AP.8 零名单改造不改数字（18 个旧工具函数 `_` 前缀私有化，本就不在注册表）** |
| 技能 | **7** 个目录，其中可执行 **3** 个（`market-screener`/`strategy-debug`/`auto-backtest`） |
| `formatters/` | 不在生产包内（已归档 `del/agent_formatters_20261001/`） |
| **解耦包验收（2026-11-30）** | P1~P7 落地核验：验收批 **105 passed**（基线 78 + 新增 27），失败/ERROR 清单与改造前逐字一致（全为 `mimoagent`/`apscheduler`/`psycopg2`/`lightgbm` 缺失的环境存量）；派生表实测 16 域候选全 ⊆ 注册表、`check_domain_dict` 空；p9 行为基线已 `--save` 刷新（对拍 **0 差异**；裸对拍曾有 27 处差异 = 18 messages 前缀豁免 + 9 `parse_plan.*.domains` 登记，零超范围漂移）。⚠️ 本机 dev 环境缺上述模块 ⇒ 全量套件 13 文件收集 ERROR + 188 failed 均为环境类，非回归；market-screener 技能相关失败属 entry_check 独立工作线（用户裁定不在解耦线评估） |

⚠️ smoke 输出里的 Traceback 多来自 `chain/store.py save_tree` 在无 `DATABASE_URL` 时的 fail-open ERROR（smoke 不加载 `.env`）—— 已知、非故障，别误判。

**跑法**：`cd backend_api_python && python app/agent/scripts/qd_smoke.py`（**不要用 `-m`**，原因见 §7.1）。
**全量 pytest**：`python -m pytest -q --ignore=del`。⚠️ ① 不加 `--ignore=del` 会收集归档目录并因
`app.agentcore` 已退役而 collection error（`Interrupted`，易误判"全崩"）；② **跑全量期间不要改源文件**
——`inspect.getsource` 类守卫会读到半新半旧的文件而假红（2026-10-17 实踩：单跑绿、全量红）。
**K1 后口径（2026-12-18）**：mimoagent 压平进 `kernel/` 后不再有"缺 mimoagent 依赖"的环境类失败；
全量实测 **2430 passed / 40 failed / 19 skipped / 2 errors**（实施方口径）。
**2026-12-19 全量对账（署名 TeleAgent，只修 test* 文件）**：40 failed 逐条对账——
**39 项为测试过期/隔离问题已修**（K1/B4 重构后测试引用已删模块/改名/私有属性/签名变更：
tool_fail_ban/format_error_ban 私有属性与卡系统隔离、v17d/v6_llm/v6_market_screener_rt 工具迁 kline_tools、
v17/v9 模块退役守卫改写、v8 ToolResult 形态归一、v46/v56/v58/v6_skills/v6_domain 等断言迁移），
**5 项 P1-e 正样本标 xfail**（grounding.py 的 `_verify_formula` 在 12-18 18:21 被覆盖回退，
功能待恢复，恢复后自动转绿）；**1 项为真 bug 保留红**——`present/test_scheduler_imports.py`：
scheduler 延迟 import 的 `app.market_cn.auto` 缺 `events` 契约名（修法在生产代码，
超出"只改 test*"授权，待裁）。对账后全量：**2456 passed / 1 failed / 5 xfailed / 19 skipped**。
**K2/K3 后口径（2026-12-19 晚，实施方总纲 §七/§九）**：全量 **2491 passed + 1 个目录外既有
scheduler 失败**（即上条真 bug，测试侧无法修），smoke 359/361（2 skip 为未注入真实凭据的环境切片，
不记生产通过）；25 题非严格参照 67.1（历史 75.5），code_call 63/65 成功、nested=0。
**B4 严格质量门禁状态 needs-verification**：缺 pre-B4 可执行快照、同模型受控 A/B 与隔离 corpus/trace，
不得以 +3.7 或局部测试通过替代该门禁。

---

# 下编 · 条件化预测引擎（目标态）

> 本编来自 `agent扩展设计-v5.md` 全文 + `agent扩展设计-v4.md` 的统计地基（§7 功效预算、§28 实测、§3.2 特征三分、§8.4 支撑度门槛、§17.3 分层、§19.3 两腿分离、§23.3 `evidence_class`）。
> **吸收 v4 的目的**：v3 自包含，读本文不需要再翻 v4。v4 保留作原始论证，但**统计结论以本编为准**（本编已含 v4 之后的新实测）。

## 10 统计地基（先读这一章，否则后面全是空谈）

### 10.1 瓶颈是独立簇数，不是案例数

A 股日频、T+3 窗口、150 只/日 ⇒ 名义 **36,450 条/年**。但这些样本彼此**高度相关**，折算后只有 **361 个独立簇/年**。

**实测（v4 §28，可复现）**：

| 量 | 实测值 | 含义 |
|---|---|---|
| 平均成对相关 ρ̄ | **0.2191** | 主导成分是**市场共同因子** |
| PC1 解释方差 | **24.1%**（谱参与率 14.3/500） | 相关性不是噪声，是有结构的 |
| 同题材内 ρ̄ | **0.2416** | 比全体只高 **+0.0226** ⇒ 题材分层是**次要的** |
| 日设计效应 `DEFF_day` | `1 + 149×0.2191 = ` **33.6** | 150 只/日 ≈ **4.5 个独立观察/日** |
| T+N 窗口重叠相关 | `(N−1)/N`（T+3 = **0.667**） | 相邻窗口天然重叠，是时序相关的真实来源 |

### 10.2 独立簇与 MDE 表

样本公式：`n = 7.8489 · p̄(1−p̄) / Δ²`；反解 MDE：`Δ = √(7.8489 × 0.25 / n)`（p̄=0.5）。

| 窗口 | 独立簇/年 | MDE（可检测最小改进） |
|---|---|---|
| T+1 | 1,083 | **4.3pp** |
| **T+3（主判据）** | **361** | **7.4pp** |
| T+5 | 217 | 9.5pp |
| T+20 | 54 | 19.0pp |

单标的纯时序（一只股连续分析一年）：T+3 = **81 簇 / MDE 15.6pp**。
⇒ **跨标的池化是最大的功效杠杆**：MDE 从 15.6pp 降到 7.4pp。

### 10.3 条件空间必须按簇预算反推

```
max_cells = floor(独立簇数 / 每格最小簇数) = floor(361 / 30) = 12 格（T+3，年 1）
```

默认 `regime × vol_bucket` = 3×3 = **9 格** ≤ 12 ✅；加 `theme_heat` ⇒ **27 格** ❌ 超预算。

### 10.4 计数必须双报（硬要求）

**同一只股连续几天的案例高度相关**（窗口重叠 + 基本面/资金面延续）。看起来「这只股攒了 30 条案例」，实际只等于 **1–2 个独立事实**。这是整个经验库里**最容易骗人的地方**。

⇒ 所有对外展示的计数必须同时给出 **名义案例数** 与 **折算后独立簇数**；注入决策（§18.3）以独立簇数为门槛，**不以案例数为门槛**。

### 10.5 特征三分（PIT 纪律的依据）

| 类 | 内容 | 能否回溯重建 |
|---|---|---|
| **A 类** | OHLCV 派生（量比、均线乖离、连板数……） | ✅ 可重建 |
| **B 类** | 历史已落库的横截面（板块统计、成分股排名） | ⚠️ 可重建但带**成分股前视污染**，须先修 |
| **C 类** | 实时 API 现算（当时盘口情绪、题材热度、市场态） | ❌ **不可重建，只能前向积累** |

⇒ C 类「不急，但必须现在开始」：晚一天就永久少一天。这就是 `chain/context_frame.py`（每日一帧）存在的理由。

### 10.6 支撑度门槛（v4 §8.4）

| 用途 | 门槛 |
|---|---|
| 进**呈现位**（给用户看） | `n_eff ≥ 30` **且** 独立簇 ≥ 10 |
| 进**升格位**（当作可信经验影响行为） | 独立簇 ≥ 30 **且** out-of-time 验证 **且** BH-FDR 通过 |

### 10.7 `evidence_class` 三值（分开报，不合并）

| 值 | 含义 | 能否报 agent 判断质量 |
|---|---|---|
| `live` | 无污染的前向证据 | ✅ **唯一可报**，headline 只取它 |
| `rule` | 固定规则回测产出（无 LLM） | 可以报，但与 live 分开 |
| `replay` | agent 重放历史（**有污染**） | ❌ 只作探索，**不得当作「经验有效」的证据** |

---

## 11 第一性原理：换 estimand，而不是等样本

### 11.1 老 estimand 为什么贵

要回答「有经验的一组比没经验的一组命中率高多少」= **两独立样本的比例检验**：

- 每臂 `n = 7.8489·p̄(1−p̄)/Δ²`，Δ=5pp 时每臂 783、双臂 1566；
- 再除以 `DEFF` ⇒ 落到 361 簇 ⇒ **MDE 只能到 7.4pp**。

贵的根源有三处：

| 贵的根源 | 老现状 | 解法 |
|---|---|---|
| ① 两组**独立**样本，方差含个体差 | 必须两组，样本翻倍 | **配对**：同一个 (标的, 日期, 情境) 上跑两次预测，用差的方差 |
| ② 结果是**二值**（hit/miss） | 信息量最粗 | **连续量** `Δp`，可用 t 检验 / 符号检验 / 回归 |
| ③ 对照臂要**额外采集**（20–30 只/日，成本 +13~20%） | 没对照臂就算不出 lift | **天然对照臂**：`p_base` 来自冻结模型，零额外成本 |

### 11.2 新 estimand：Δp 的符号正确性

```
p_base  = 冻结基线模型的概率（不用经验）        # chain/frozen_predict/predict.predict_next_day
p_final = p_base ⊕ 经验校准项                  # 定量聚合层，见 §15
Δp      = p_final − p_base                     # 经验带来的概率位移（连续、可正可负）
```

结果标签沿用既有口径，不新建：`chain/schema.py::classify_return`（`±0.3%` 死区，`DIRECTION_THRESHOLD=0.003`）⇒ `y ∈ {+1, 0, −1}`。

**主判据（预注册，写死）**：

```
H0: sign(Δp) 与 sign(y) 的一致性 = 随机（0.5，剔除 y=0）
H1: 一致性 > 0.5，且按聚类折算后显著
```

即：**「经验把我推的方向，是不是更可能是对的」**。

### 11.3 配对带来的功效增益（⚠️ `ρ_pair` 未实测 —— G19）

`Var(Δp) = 2σ²(1−ρ_pair)` ⇒ 样本需求降为独立设计的 `(1−ρ_pair)` 倍。

| ρ_pair | 功效倍数 | T+3 的 MDE（基线 7.4pp） |
|---|---|---|
| 0.3 | 1.43× | 6.2pp |
| 0.5 | 2.0× | 5.2pp |
| 0.7 | 3.33× | 4.1pp |
| 0.8 | 5.0× | 3.3pp |

> ⚠️ **`ρ_pair` 目前没有实测值**（`p_base` 与 `p_final` 尚未成对落库）。上表是**条件表，不是承诺**。
> **G19**：P2 真正接线后第 4 周第一件事就是实测 `corr(p_base, p_final)`；实测前不许对外报「把可检测下限降到了 X pp」。**若 `ρ_pair < 0.2`，上表作废，退回绝对口径。**

### 11.4 这违反「两腿只对比、不加权平均」吗 —— 不违反

红线是：**两条腿的汇合点只能是对比表，不能是加权平均**。

- `Δp_evidence` **本身就是对比量**（经验相对基线的位移），不是「两个模型各占一半权重」；
- 两腿的产出始终**分开落库、分开报数**：`p_base`（量化腿）、`Δp`（经验腿）、`p_final`（合成）三条都存；
- 任何 headline 数字只取 `Δp` 的检验结果，`p_final` 只用于实盘输出；
- `Δp=0` 时系统**退化为纯基线**（fail-open），经验挂了不会带崩预测。

⇒ **相加是合成，不是融合**：融合会把两条腿的错误混在一起再也分不开，合成随时可以拆开归因。

---

## 12 C3P：条件化预测流水线（五段）

```
① 情境键抽取  →  ② 证据生成  →  ③ 定量聚合  →  ④ 配对产出  →  ⑤ 记账校准
   (确定性)       (LLM)          (无 LLM)        (天然对照)      (条件校准)
   0 token        ~400 token     0 token        0 额外成本      盘后 T+N
```

| 段 | 做什么 | 是否用 LLM | 成本 | 产出 |
|---|---|---|---|---|
| ① 情境键 | `regime/vol_bucket/theme_heat` → `condition_key` | 否 | 0 | 冻结字符串键 |
| ② 证据生成 | LLM 读数据 → 输出**证据向量**（§13） | **是** | 一次推理 | `EvidenceVector` |
| ③ 定量聚合 | `p_base` + β₀ + Σβⱼ·eⱼ ⇒ `p_final` | 否 | 0 | `p_base`、`p_final` |
| ④ 配对产出 | 同一次推理同时落 `p_base`/`p_final`/`Δp` | 否 | **0 额外** | 一条 pair 记录 |
| ⑤ 记账校准 | T+N 后回写结果，更新该条件格的校准参数 | 否 | 0 | 校准表更新 |

**段 ④ 是整个成本杠杆**：老设计要「每日 20–30 只同池随机对照、成本 +13~20%」；新设计里对照臂是 `p_base` —— 冻结模型对**每一个被分析的标的**都能顺手算出，不需要额外跑一只票、不需要额外一个 token。**G7 因此免费关闭**。

### 12.1 LLM 角色的重定义（这是最硬的一条）

| | 老设定 | v3 |
|---|---|---|
| LLM 输出 | 方向 + 置信度（**一个概率**） | **证据向量 + 证伪条件**（**没有概率**） |
| 概率从哪来 | LLM 自报 | 定量聚合层（可校准、可回测、可替换） |
| 置信度可信吗 | 不可信（LLM 自评校准差） | 不需要 LLM 自评；置信度 = 聚合层输出 + 条件格的 `n_eff` |

**红线 R1：LLM 输出的概率字段一律丢弃并记违规。** 若模型在证据向量外自行给出「上涨概率 X%」，该字段不入聚合器，只入 `violations` 计数 —— 它是提示词纪律的体温计。

> 实现落点：`chain/evidence.py::_strip_llm_probability`（生成侧）+ `chain/aggregator.py::_scan_r1`（聚合侧再拦一道）。两侧 `_P_KEYS` 覆盖 `p_up/p_down/p_up_pct/probability/prob/confidence_llm/llm_confidence/p_llm/win_prob/胜率/概率`。

---

## 13 EV-1 证据向量契约（冻结字段，版本化）

```jsonc
{
  "ev_ver": "ev1",
  "condition_key": "neutral|low",           // ① 段产出,冻结键集合;取不到标 unknown(不猜)
  "subject": {"code": "002031", "kind": "stock"},
  "claims": [                                // 可验证声明(沿用 chain/claims.py 闸门口径)
    {"direction": "bullish", "window": "T+3", "magnitude_pct": null}
  ],
  "discriminators": [                        // 命中的判别特征键(≤5 个)
    {"key": "vol_ratio_gt_2_and_ma20_up", "value": 1, "computable": true}
  ],
  "falsifiers": [                            // 证伪条件,≥1 条
    {"key": "vol_ratio", "op": "<", "threshold": 1.2,
     "meaning": "若次日量能掉到 1.2 倍以下,我的放量启动判断不成立"}
  ],
  "evidence_strength": 0.9,                  // 随内容计算(0.2 起 +claims .2 +disc .2 +fals .3 +frame .1)
  "violations": [],                          // R1 拦截记录
  "provenance": {
    "producer_ver": "ev1-producer",
    "prompt_sha": "...",                     // 与 audit/trace_adapter.repro_meta 同一口径
    "evidence_class": "live",                // ★ 见 §10.7 三值
    "bar_freq": "1d",                        // label_spec.bar_freq()
    "as_of": "2026-10-12"
  }
}
```

**字段纪律：**

1. `computable` 是分流开关（关键设计，见 §18.2）：
   - `computable: true` ⇒ 可被客观复算 ⇒ 允许进聚合器的 βⱼ 点估计；
   - `computable: false` ⇒ 主观判断 ⇒ **只能作分组变量进 `condition_key` 的扩展维**，永远不能直接当 βⱼ 的自变量。**理由：不可复算的量无法 PIT 化，进点估计就是合法化的过拟合。**
2. `evidence_strength` 只用于**事后分析**（看 LLM 自评与 Δp 正确性的关系），**不进 `p_final` 的判定口径**。
3. `falsifiers` 缺失 ⇒ 该次预测降级：不进正式判定队列，只记账（§19.1）。
4. `ev_ver` 变更 = 生产者版本变更 = 校准参数必须重新积累。

> ⚠️ **代码现状偏差**：`chain/evidence.py::_evidence_class()` 当前返回 `weak/medium/strong`（按有无 falsifiers/discriminators 判），与 §10.7 的 `live/rule/replay` **不是同一组语义**。前者是「这次证据的强度」，后者是「这条证据的污染等级」。两者都需要，但**不能互相顶替** —— 见附录 F 偏差表 B-3。

---

## 14 条件空间：定义与格子封顶

### 14.1 条件 = 情境维 × 证据维

```
condition_key = f(情境维) × g(证据维)
  情境维（冻结，年 1 只开下列单维，不做笛卡尔）:
    layer   ∈ {L1板块, L2题材, L3个股}          # 与 §17.1 分层对齐
    regime  ∈ {weak, neutral, strong}
    vol_bucket ∈ {low, mid, high}
    theme_heat ∈ {cold, warm, hot}             # 默认不开（开了就 27 格超预算）
    window  ∈ {T+3, T+5}
    bar_freq ∈ {1d}                            # 分钟线暂不开库
  证据维（动态，来自 §18 挖掘，年 1 上限 4 个键）
```

**实现**：`chain/evidence.py` —— `_DIM_CARD = {"regime":3,"vol_bucket":3,"theme_heat":3}`；`_DEFAULT_DIMS = ("regime","vol_bucket")`；`cell_count()` 算当前格数；`max_cells()` 读 `QD_EV_MAX_CELLS`（默认 12）；`assert_cell_budget()` 超预算**如实返回 False 并 warning**，不静默、不崩。

### 14.2 格子数必须按独立簇预算反推（硬约束）

见 §10.3：**年 1 上限 12 格，且必须全部预注册**。新增一格 = 从现有格子里挤掉一格或等下一年。

### 14.3 键的冻结与版本化

- 情境维键集合冻结在代码里（`chain/evidence.py`），改动即 `COND_VER += 1`；
- `COND_VER` 变更 ⇒ 所有既有条件格的 `n_eff` 归零重算（不许跨版本合并）；
- 制度断点（如涨跌停规则变更）两侧的条件格**禁止合并**；
- **G23**：必须有一张 `exp_cond_registry`（键 / 提出日期 / 依据 / 预期方向 / 样本预算 / 状态），**未登记格一律不进判定**。

### 14.4 聚类口径裁定：以 `date` 为主

v4 §28 实测（§10.1）：同题材 ρ̄=0.2416 vs 全体 0.2191 ⇒ **题材内增益仅 +0.0226**。

⇒ **裁定：聚类单位以 `date` 为主**，`date×theme` 只在有明确证据支持时才用；条件键默认**不含 theme**（现状代码已如此，与本节一致）。这条同时修正了 v5 §7.2 原文「按 `date×theme` 聚类折算」的口径。

---

## 15 定量聚合器（无 LLM）

### 15.1 形式

```
logit(p_final) = logit(p_base)                     # 冻结基线
               + β₀(condition_key)                 # 条件截距
               + Σⱼ βⱼ(condition_key) · eⱼ          # 可复算证据项
```

- 无经验时（新格子 / 冷启动）：`β₀ = 0, βⱼ = 0` ⇒ `p_final = p_base`，**fail-open 天然成立**。
- `β` 的估计：**层级部分池化**（§17），不是每格独立估计。
- 杠杆上限：`|Δlogit| ≤ logit_delta_max()`（默认 0.4，约 ±10pp），防止单条经验把概率推飞；触发记 `clipped=True` 并留痕。

**实现**：`chain/aggregator.py::aggregate(p_base, evidence, condition_key, coefs)` 返回
`{p_base, p_final, delta_logit, clipped, used_coefs, fail_open, reason, condition_key, violations, agg_ver}`。

三条硬设计（写在代码注释里，别改）：

1. **`logit(0)` / `logit(1)` 会炸** ⇒ 夹到 `(1e-6, 1−1e-6)`；
2. **裁剪必须被记录**（`clipped=True`）—— 静默裁剪会让校准报告误判"模型很保守"；
3. **系数非数字 ⇒ 报错走 fail-open，不是静默当 0** —— 「β 真的拟合成 0」与「β 配置损坏」表现完全一样，静默当 0 事后无从区分。

### 15.2 为什么基线必须是冻结模型

`p_base` 来自 `chain/frozen_predict/predict.py::predict_next_day`（watchlist 解耦阶段 A，2026-12-16：
`predict.py`/`model.py`/`pred_weights.json` 三件自包含平移进 agent，只改 import 路径，模型/AUC/SCORE_VERSION
原样——**换路径不换模型**） —— 手写 logistic，系数由离线脚本拟合后冻结（样本 3200、AUC 0.6126、`SCORE_VERSION=3`）。

三个理由：
1. **确定性**：同一输入永远同一输出 ⇒ `p_base` 可以事后补算，`Δp` 可复现；
2. **零成本**：不消耗 token，天然对照臂成立；
3. **不与经验互喂**：它读不到 `qd_agent_weights` ⇒ 两腿独立性天然成立。

> **红线 R2：`p_base` 路径禁止接入任何来自 `qd_agent_weights` / `exp_*` 的信号。**
> 若有人把 `qd_agent_weights` 接进 `pred_weights.json`，基线就不再独立，`Δp` 会退化成自证。
> 守卫：静态扫描断言 `chain/frozen_predict/` 不得 import 任何 `qd_agent_weights` / `exp_*` 符号
> （解耦后 watchlist 原 predict 路径仍保留观察一轮，全链路确认无其他消费方后再走 del/ 流程）。

### 15.3 `p_final` 不做什么

**`p_final` 只用于单标的的条件判断，不做全市场排序** —— 排序仍是量化腿的活（RankIC 只作评估不作生产）。
Δp 的正确性是整套设计里**唯一能被外部客观指标直接打分的出口**。

---

## 16 配对双跑：Δp 怎么产出、怎么落库

### 16.1 一次推理，三条记录

| 记录 | 来源 | 是否进判定 |
|---|---|---|
| `p_base` | 冻结模型，对同一 subject 顺手算 | ✅（对照臂） |
| `p_final` | 聚合器输出 | ✅（实验臂） |
| `Δp` | 二者之差 | ✅（主判据） |

**实现**：`chain/aggregator.py::record_pair(...)` / `pair_path(as_of)` / `load_pairs(as_of)` —— 当前落 **JSONL**（`exp_pair` 表尚未建，见 §22 O-4）。

### 16.2 检验方式（预注册，写死）

1. **主检验**：符号一致性配对检验。剔除 `y=0`（0.3% 死区）后，`sign(Δp) == sign(y)` 的比例 vs 0.5，**按 `date` 聚类折算**（§14.4）。
2. **副检验**：`y`（或残差收益）对 `Δp` 的回归斜率 > 0（连续量，功效高于符号检验）。
3. **辅助展示**：分组命中率、`lift` —— **只展示，不作判定**。
4. **多重比较**：同批 × 同 layer 内做 BH-FDR。

### 16.3 这条路上有哪些坑（诚实列出）

| 坑 | 为什么 | 处置 |
|---|---|---|
| **Δp≈0 常态化** | 若经验挖出的证据只是基线的重述 | G20：先测「证据项与 base 特征的相关性」，高度共线 ⇒ 该证据项作废 |
| **Δp 被杠杆上限截断** | `LOGIT_DELTA_MAX` 压住大位移 | 记录 `clipped` 比例，>20% 说明先验太强 |
| **标签仍不可靠** | `_get_actual_return` 走**实时行情源**，历史日期会取到当下价格 | G21（P0-3）：判定改用本地 K 线库 |
| **长度效应** | 注入证据变长本身可能改变行为 | 保留 C 臂（等长无信息安慰剂） |
| **y=0 被剔除** | 0.3% 死区内的样本没有方向 | 剔除比例本身要报；>50% 说明死区或窗口选错了 |

---

## 17 条件校准与层级部分池化：把 361 簇借到千级

### 17.1 为什么必须借力

361 个独立簇 ÷ ≤12 个条件格 ⇒ 每格约 30 簇，**刚好踩在门槛上，没有任何余量**。
单格独立估计必然过拟合。合法出路只有两条：减少格子数（§14.2 已做）、**跨格借力**（本节）。

### 17.2 三层结构

```
L1 板块层   （簇最少,最稳,30–60 簇/年）
  └─ L2 题材层  （50–100 簇/年）
       └─ L3 个股层  （上千量级,但噪声最大）
```

L0（市场层，10–30 簇/年，需 3 年+）在年 1 **不作为估计层**，只作为**全局先验的锚**（给 β 的先验均值，不参与显著性判定）。

> ⚠️ **L0/L1/L2 是分层变量，不是待验证假设** —— 别把它们当「要检验的条件」去加格子。

### 17.3 收缩规则（经验贝叶斯，参数可算不许拍）

```
β̂_cell = w · β̂_cell_ML + (1 − w) · β̂_parent
w      = n_cell / (n_cell + τ)
τ      = σ²_within / σ²_between        # 由同层各格的实测方差反推,不是常数
```

- 逐级收缩：L3 → L2 → L1 → 全局先验（L0 锚）；
- `τ` 每个季度重估一次，**不许硬编码**；
- 每格同时存 `n_eff`（聚类折算后）与**独立簇数**（独立簇 < 30 的格子**只出先验值，禁止出独立估计，禁止进判定**）。

**实现**：`chain/calibration.py` —— `fit_cell()` / `fit_with_pooling()` / `_parent_key()` / `is_fresh()` / `coef_usable()` / `calibration_report()`；`min_clusters()`、`tau_days()` 走 env。

**喂数层**：`chain/calib_feed.py`（2026-10-14 P3 接线）—— `build_samples()`（pairs × resolutions JOIN，含 G24 一 claim 一票 + horizon 口径过滤）/ `build_cells()`（独立簇**折算**，走 `app.utils.stat_power.estimate_independent_clusters`）/ `coefs_for()`（进程内缓存 → 落盘 τ 内复用 → 重拟合）/ `build_report()`。`ρ` / `horizon` / 缓存秒数 / 回看天数一律走 env。

> ⚠️ **算法层与喂数层为何分家**：`calibration.py` 保持**纯函数**（零 IO、好测），
> `calib_feed.py` 承担读 JSONL + 查 PG + 缓存/落盘。与 `weight_feed`（resolutions → weights）
> 同一范式 —— 别把 IO 塞回 `calibration.py`，否则 P3 的单测就要连库。

### 17.4 借力的诚实边界

> **借力增加的是稳定性，不是新信息。**
> 收缩后的 β̂ 方差更小、样本外更稳，但它的**偏差**来自「各格同质」这个假设。
> 若某格的真实效应与父格相反，收缩会把它抹掉。
> ⇒ **每个格的原始 ML 估计必须一并落库**，季度复盘时看「被收缩抹掉的方向性差异」是否集中在某些格 —— 那是要升级为独立假设的信号，不是噪声。

---

## 18 判别特征：挖掘 · 分流 · 注入

### 18.1 挖掘

同一条件格内 hit vs miss 做 contrastive，产出**判别特征键**。

- 特征键必须**可命名、可复算、可证伪**（三有原则），否则不入键表；
- 每个键必须给出**客观计算式**，与 `computable` 标记严格对应；
- 年 1 证据维上限 4 个键（由 §14.2 的 12 格预算决定）。

### 18.2 两类证据的分流（关键设计）

| 证据类型 | 例子 | 能否进 βⱼ 点估计 | 依据 |
|---|---|---|---|
| `computable: true` | 量比>2、连板数、距 MA20 乖离、换手率分位 | ✅ 可以 | 可客观复算 ⇒ 可 PIT 化 ⇒ 可回测 |
| `computable: false` | 「该股是这波题材的龙头」「资金明显在抢筹」 | ❌ 只能作分组变量 | 不可复算 ⇒ 无法 PIT ⇒ 进点估计 = 合法化过拟合 |

> 这条把 §10.5「特征三分」的 PIT 纪律**落实到聚合器的输入侧**：
> A 类进点估计；B 类（须先修成分股前视）修好后进；**C 类永远只作分组变量**。

### 18.3 注入：证据键怎么回到 LLM

判别特征有两个去处，**必须都做**：

1. **进聚合器**（`computable: true`）：纯数值，不经过 LLM；
2. **进提示词**（全部键）：以「本次请重点检查这些特征」的形式注入，让 LLM 在证据生成阶段**知道要看什么**。

> 一次挖掘两处收益：**「现在的注入项」+「未来的 SFT 语料」**。37,500 条/年喂 SFT 足足有余，喂频率统计则差两个数量级。

**注入门槛以独立簇数为据，不以案例数为据**（§10.4）。

---

## 19 三个回收组件

> 这三项在 v3 的老版本里被静默丢弃，v3 合并时捡回并**重新挂点**（不是原样搬回）。

### 19.1 证伪 gate（挂 `falsifiers` 字段）

**为什么它比"把对的说得更有把握"更划算**：§10.2 实测把可检测下限压到 7.4pp，意味着「提升置信度」的空间极窄。此时更划算的路径是**减少错误方向的发声** —— gate 正是这个机制。

**规则（写死）**：

1. 每次预测**必须**产出 ≥1 条 `falsifiers`；
2. 缺失 ⇒ 该次预测**降级**：不进正式判定队列，只记账，且 `p_final = p_base`（不给经验加成）；
3. T+N 后回看：若该次被证伪条件命中且结论错误 ⇒ 计入 `falsified_wrong`，是**最有价值的训练样本**；
4. **指纹防失真**：统计口径用「**证伪后仍维持方向结论的比例**」，不用「反向证据率」—— 后者会因为 gate 的存在而恒高，变成没有分辨力的常数。

**归因复用** `qd_agent_resolutions.attribution` 六值（`data_missing｜logic_error｜black_swan｜timing｜caliber｜noise`），**不新建分类**。

### 19.2 自适应算力（挂样本缺口）

推理深度 ∝ **不确定度**：

```
U = w1·格子样本缺口(max(0, 1 − n_eff/30))
  + w2·证据冲突度(computable 证据与 LLM 判定方向不一致的比例)
  + w3·多路不一致度(K 路 rollout 的方向分歧)
```

| U | 动作 |
|---|---|
| 低 | 单路（K=1）、不跑证伪展开、不回测验证 |
| 中 | K=2、跑证伪 gate |
| 高 | K=3 + 证伪 + 转中性选项（宁可不发声） |

> 老设计要每个落库案例都跑 K=3（成本 3×）。U 路由让**同样的预算花在真正不确定的地方**。
> ⚠️ 「K 不增加独立样本数」依然成立 —— K 路只测**稳定性**，不增加统计功效。

**成本记账**：检索 / digest / 仲裁 / K 路 rollout 的 token **一并计入 run 预算**；日配额 `add_day_usage`（G9）必须接线，否则自适应路由会绕过日成本保护。

### 19.3 多路仲裁与方向冲突裁决

老设计只讲「置信度的读取顺序」，**没讲方向冲突怎么裁**。补这一层：

1. K 路方向**一致** ⇒ 正常产出，分歧度记 0；
2. K 路方向**不一致** ⇒ 按证据的**客观性**加权，不是按票数：
   - `computable: true` 的证据项占权重 ≥ 0.7（可复算的说了算）；
   - 若不一致全部发生在 `computable: false` 的主观项上 ⇒ **转中性**（不发声），记 `abstain_by_conflict`；
3. **仲裁器自身也要进计分**：每次仲裁的后续正确性落校准表，否则它就是一个不受监督的拍脑袋组件。

---

## 20 输出契约与红线

**最小必填（缺一项 ⇒ 不进判定队列）：**

| 字段 | 来源 | 缺失时 |
|---|---|---|
| `ev_ver` + `condition_key` | ① 段 | 不进判定，只记账 |
| `claims[{direction, window}]` | LLM | 不进判定（不可验证 = 不可追责） |
| `falsifiers[≥1]` | LLM | 降级：`p_final = p_base` |
| `p_base` / `p_final` / `Δp` | 聚合器 | 不可能缺失（基线必算） |
| `provenance{prompt_sha, producer_ver, evidence_class}` | 运行时 | `prompt_sha` 缺失 ⇒ 记 G10 违规，该批不进判定 |

**可选增强（不进判定，只做分析）**：`evidence_strength`、K 路分歧度、`clamped`、耗时/token。

**红线（不放松）：**

| 编号 | 内容 | 落点 |
|---|---|---|
| **R1** | LLM 自报概率一律丢弃并记违规 | `evidence._strip_llm_probability` + `aggregator._scan_r1` |
| **R2** | `p_base` 路径禁止接入 `qd_agent_weights` / `exp_*` 信号 | 静态扫描断言 |
| **R3** | 不同 `evidence_class` 的数字**禁止合并**；headline 只取 `live`；`replay` 不得当「经验有效」的证据 | 报数层 |
| **R4** | `range` 类型已由 `claims.py` 砍掉，不加码 | `chain/claims.py` |
| **R5** | 判定维度**冻结不细化**：direction / magnitude / level | `chain/schema.py` |

---

## 21 落地路径与当前进度

> 原则：**不复辟空表**。在标签还不可靠时建表，只会得到一张漂亮的空表。

### 21.1 批次总表

```
【P0｜阻断级】—— 不做完,后面全是脏标签上的精密统计
├── P0-1  delisted 单列(G18)                    → chain/resolver.py
├── P0-2  _VERDICT_SCORE 补 delisted: 0.0(G18)  → chain/weight_feed.py
├── P0-3  判定取价改本地 K 线(G21)              → chain/evaluator.py
├── P0-4  验证 weight_feed 真的喂数了           → chain/weight_feed.py feed()
└── 并行  D1  C 类情境档案每日一帧(不记即丢)     → chain/context_frame.py

【P1｜证据向量接线】—— 复用既有写入/注入链路,不新建管道
├── P1-1  落 chain/label_spec.py(口径单一真源)
├── P1-2  record_case 的 payload 扩展为 EV-1     → utils/case_memory.py
├── P1-3  注入块升级为「金例 + 判别特征检查清单」 → utils/case_memory.py
└── P1-4  修 prompt_sha missing(G10)             → qd_agent.py

【P2｜聚合器与配对双跑】—— 核心,也是 G7 的关闭点
├── P2-1  新建 chain/aggregator.py(含 LOGIT_DELTA_MAX 截断)
├── P2-2  p_base 复用 app/watchlist/predict.py(只调用不改)
├── P2-3  一次推理落三条(p_base/p_final/Δp)
└── P2-4  红线 R2 守卫(静态扫描)

【P3｜条件校准与层级池化】
├── P3-1  建 exp_cond_calib(格参数 + n_eff + 独立簇数 + 父格 + τ)
├── P3-2  收缩实现(§17.3),τ 季度重估(不许硬编码)
├── P3-3  独立簇 < 30 的格只出先验值、禁进判定(硬断言)
└── P3-4  exp_cond_registry 台账(G23)

【D｜数据采集】（v5 §19.2 分层配额拍板)
├── D1  context_frame 每日一帧
├── D2  sampler 分层配额选股(活跃 60% / 中热 25% / 低热+随机 15%)
├── D3  双窗口标签(T+1 快速出结论 + T+3 主判据)
└── D4  盘后自动采集接线
```

### 21.2 进度（2026-10-13 实点）

| 项 | 状态 | 证据 |
|---|---|---|
| P0-1 `delisted` 单列 | ✅ 已落地 | `chain/resolver.py` `verdict='delisted'` |
| P0-2 `_VERDICT_SCORE` 补 `delisted: 0.0` | ✅ 已落地 | `chain/weight_feed.py` `_COUNTED_VERDICTS` 含 `delisted`；`_VERDICT_SCORE` `delisted: 0.0` |
| P0-3 判定取价改本地 K 线 | ✅ **已落地**（2026-10-13） | `evaluator._get_actual_return` 已改为按交易日历算真实跨度取足够长窗口 + 走 `CNStockDataSource().get_kline(...,"1D",...)`；源码注释即实测案例（`from_date=2026-08-29/T+3` 原取到 `2026-09-22`） |
| P0-4 验证 `weight_feed` 真喂数 | 🟨 待验 | **接线已确认存在**（`evaluator.py:972` `from .weight_feed import feed as _feed_weights`，2026-10-13 复核）；仍缺跑后断言：`sample_count` 全 0 的行数下降 |
| D1 `context_frame.py` | ✅ 已建 + 已接线 | 392 行；`data/context_frames/context_frames_2026-10.jsonl` 已落帧 |
| D2 `sampler.py` | ✅ 已建 + 已接线 | 292 行；`data/daily_universe/daily_universe_2026-10.jsonl` 已落 |
| D3 双窗口标签 | ✅ 已落地 | 同条 resolution 挂 T+1/T+3；`tests/test_v5_dual_window.py` |
| D4 采集接线 | ✅ 已接线 | `collector.run_daily_collection()` 由 `evaluator` 调用（**v5 唯一真正接线的组件**） |
| P1-1 `label_spec.py` | ✅ 已落地（ls2） | 口径已统一为单一 `HOLDS` 表，见附录 C |
| P1-2 `record_case` 扩展 EV-1 | ✅ **已接通（含写侧）** | `qd_agent._record_case()` 现在传 `evidence=`（取自 `_c3p_pipeline`）；守卫 `qd_smoke` test_40 ③ 断言实参**不是常量** `None` |
| P1-3 注入块升级 | ✅ 已落地 | `tests/test_v5_case_injection.py` |
| P1-4 `prompt_sha` | ✅ 已落地 | `tests/test_v5_prompt_sha.py`；`audit/trace_adapter.repro_meta` 同口径 |
| P2-1 `aggregator.py` | ✅ **已接线** | `chain/c3p.py` 调 `aggregate()`；不再只被 `tests/` import |
| P2-2 `p_base` 复用 | ✅ **已接线** | `c3p.p_base_of()` → `kline_feed` → `predict_next_day`；`_MIN_BARS` 与 `predict.MIN_BARS` 有守卫测试绑死 |
| P2-3 `record_pair` | ✅ **已接线** | 按 **claim_id** 落三条（p_base / p_final / Δp），写 JSONL |
| P2-4 R2 守卫 | ✅ **已落地** | `qd_smoke` test_40 ④ 扫 `app/watchlist/**` 不得反向 import chain；变异检验 M7（真注入违规）证明有 bite |
| P3 `calibration.py` | ✅ **已接线（2026-10-14）** | 经 `chain/calib_feed.py` 接入：`c3p._c3p_pipeline` 的 `aggregate(..., coefs=calib_feed.coefs_for(ck))`；守卫 `test_v5_c3p.py::test_aggregate_coefs_is_not_constant_none`（AST 级，变异检验已证有 bite）。**四个孤岛全通** |

> ✅ **2026-10-14 P3 接线已完成**：四个孤岛（`evidence` / `aggregator` / P1-2 写侧 /
> `calibration`）**全部接通**。新增接线层 `chain/calib_feed.py`（喂数），
> `chain/calibration.py` 保持纯算法层不动。
> 接线点：`qd_agent._finish_collector` → `_intake_accountability` → **`_c3p_pipeline`**
> → `calib_feed.coefs_for(ck)` → `aggregate()` → `_record_case`。
>
> ⚠️ **Δp 仍恒为 0 是设计内的预期行为**（冷启动）：样本不足 ⇒ `coefs_for()` 返回
> `None`（独立簇 < `min_clusters` 只出先验，P3-3 禁进判定）⇒ `p_final == p_base`。
> 本阶段在**攒数据**，不是看效果 —— 别为了"看到非零 Δp"去凭空编系数。
> ⇒ 判别「接线有没有真生效」不看 Δp，看 `build_report()` 的格子与簇数，
> 以及 smoke/单测的接线守卫（详见 §21.4）。

### 21.2b 12-14~16 战役进度（工程整理 + 数据诚实性 + 解耦）

| 项 | 状态 | 落点 |
|---|---|---|
| **P4-1 断路器 interceptor 化** | ✅ 七模块 + RunContext + 调度收敛（93 行） | `breakers/`、`run_context.py`、短路序守卫测试 |
| **P4-4 weights 表拆分** | ✅ brew_state/run_lock 拆出两专表 | `qd_brew_state`/`qd_run_locks` migration + store 六函数 |
| **pack 层六件** | ✅ adapter/context_blocks/prompts/backtest_bridge/extractors/vocab 全落 + pack_lint + wiring 组合根 | `domain_packs/finance/` |
| **P0-1 语义基线** | ✅ v9 语义层三断言 + bash 规则合并 + planner 改名 | `tests/test_v9_*` |
| **P0-2 span 级溯源** | ✅ 协议三落点 + verify_spans + 比例门降级（渐进） | `utils/grounding.py`、`qd_grounding.py` |
| **P0-3 证据审查** | ✅ 默认开 + verdict 结构化消费（重写默认关） | `qd_grounding.py`、`parse_evidence_verdict` |
| **P0-4 教训反哺 + T3** | ✅ weight_hints 追加 failure_modes / 指代追问检索改写 / 意图门控死代码核已退役 | `weight_hints.py`、`qd_service.py` |
| **P1-5 数据诚实性** | ✅ 超容淘汰显式告知 / 曝光 kind 索引修正 / claim 丢弃率落盘 | `_search_tools`、`qd_service`、`claim_extract_llm` |
| **P1-6 标定扩面** | ✅ A 档（同条件历史命中率 + 多标的循环）；B2 档 T+3/T+5 horizon 链已建 | `context_blocks`、`qd_service`、`calibrate(horizon)` |
| **P1-7 因子权重反向校准** | ✅ A 档（根因修：Brier 数据面打通 + brier_coverage_rate 读数）；B 档（权重公式）留专项 | `condition_eval`、`metrics_readout` |
| **P1-8 结论自评** | ✅ E 链路双断修（save_resolution 触发 outcome sync）+ 自评置信注入 | `chain/resolver.py`、`qd_agent` |
| **P1-1 钩子表 run_id 化** | ✅ _HOOKS 键 run_id 主键 + session 回退；worker 补 bind_run_id | `qd_hooks.py`、`message_queue.py` |
| **watchlist 解耦** | ✅ 阶段 A（frozen_predict 平移，对拍逐键一致）+ 阶段 B/C（技能去 AUC 打分改 LLM 判断） | `chain/frozen_predict/`、`skills/*` |
| **能力卡系统** | ✅ Phase A（宿主+四样板卡）+ Phase B 三批 11 卡 + Phase C failure_report 裁决 | `cards/`（§3.16） |
| **P0-e domain_calib 死代码** | ✅ 消费侧统一 float 消费（形状契约修复） | `qd_agent.py` |
| **P1-f 卡对照基线** | ✅ 阶段 A 落地：`card_baseline.py --split-by cards_active --card-id <卡>` 出 A/B 两组对照指标 + kill_criteria 裁决输出；**实测裁决：A 组样本 0**（卡 active 后进程未重启、cards_active 尚无 active 记录）→ 基线不可判定，继续影子运行积累。trace 全量 982 runs：B 组 success_rate 0.8187 / steps_mean 2.14 | `scripts/card_baseline.py`、`trace_adapter.py` |
| **P1-e 算式重算** | ⚠️ 实现曾落地（`_verify_formula` 纯函数 + `_NEXT_VALUE_RE` 放宽，黄金样本 11 例双向验证全绿）——**2026-12-18 18:21 内核压平期间被覆盖回退**（grounding.py 只剩旧 ×/÷ 内联实现），黄金样本 5 正样本标 xfail 待恢复；负样本在旧实现下仍全拦 | `utils/grounding.py`、`tests/test_p1_e_formula_recompute_20261217.py` |
| **P2-d 规划器延迟对拍** | 🟨 离线分布已出（近 7 日 746 runs）：**preselect 耗时 trace 不可测**（tool_plan 与 run_start 同刻落盘，需 plan_stats 落盘或真实对拍）；grounding 段 p50 0.12s / **p90 25.5s**（证据审查 LLM 调用是长尾主因）。真实对拍（双模型同 query）成本待用户裁定 | `tmp/planner_latency_profile.py`（复跑工具） |
| **12-17 审计四 Critical 修复** | ✅ CR-1 upsert_weight 签名统一（7 处调用补 cur，四层权重回写复活）；CR-2 直调路径登记 `_active` + `request_stop_run(run_id)` 精确自停；CR-3 inject_context 两口消费（pre_plan 工作记忆/pre_deliver 台账摘要）；CR-4 anti_pattern 阶梯 level 决策（4 advise/7 block/10 disable）；附 H10 预算口径（成本计数器按请求归零） | `chain/store.py`、`agent.py`、`qd_agent.py`、`cards/anti_pattern/module.py`（详见 `app_agent审计报告_20261217.md`） |
| **12-18 证据审查降级** | ✅ hold 改纯标注 `_label_hold`（用户裁定移除重写链：旧链成功率 24%，97 次交付退化固定文案）；域门两路信号 `_evidence_review_applies`；`QD_EVIDENCE_REVIEW_REWRITE/_RETRIES` 退役 | `qd_agent.py:1510-1535`、`qd_grounding.py:376-440` |
| **技能检索别名+BM25** | ✅ 精确名+别名+BM25（语义对齐 MiMo-Code）；P1-4b 修复 metadata.aliases 硬编码永不生效 | `skills_adapter.py:911-919,65-67` |
| **K1 内核压平（去 mimoagent）** | ✅ vendor 进 `kernel/`（@467f0a19，MIT，23.1k→实测 3723 行）；QDAgent 只继承 MimocodeAgent + 六 Service 组合（metaclass 拼接删除）；通知与卡片共用 HookRegistry；`upstream_compat.py` 删除、code 域归域（coding 特判删除）；全量对账 40 failed → 1 failed（scheduler events 真 bug 待裁）+ 5 xfailed（P1-e 待恢复） | `kernel/`、`qd_agent.py:203-220`、`去mimoagent_内核自持方案_20261218_TraeCode.md` |
| **K2 内核瘦身 + 分层装配** | ✅ 行数硬门（≤1.5k）取消（实测 3723 行，验收改依赖方向+无领域默认规则+B0 回归）；antihack 分离（通用 kernel/ + 域规则 runtime/，config 显式注入）；`_finish_collector` 退役、`_spawn_tail` 唯一收尾 owner（异步跨轮快照 `_snap` 修复竞态）；`retrieve/index.py` 两段式检索 | `kernel/antihack.py`、`runtime/antihack.py`、`retrieve/index.py`、`内核重构_总纲_20261218_TraeCode.md` |
| **K3 混合动作 + 上下文外置** | ✅ `runtime/artifacts.py` artifact 根（原子写+受限读取，`read_artifact` 行游标/UTF-8 边界、拒二进制）；`code_call`（common 常驻，子进程 job_runner+`_code_call_runner.py`，只走 ToolProvider 函数面）；RunStatus 增 `step_wrapped`（9 终态）；25 题非严格参照 67.1（历史 75.5）、code_call 63/65 成功、nested=0；**B4 严格质量门禁 needs-verification**（缺 pre-B4 快照与同模型受控 A/B） | `runtime/artifacts.py`、`tools/code/code_call.py`、`K3_混合动作与上下文外置_实施方案_20261219_TraeCode.md` |

**剩余欠账（诚实清单）**：fewshot/memory_loop 卡准入对照基线（重启进程积累 active 卡样本后按 `--split-by` 裁决）；P2-d 真实对拍成本确认后执行；`[工具输出改造规则]` 与 span 协议采纳率的月度读数；12-17 审计 High 级 12 项（H1 MCP in_flight 泄漏 / H5 系数覆盖无锁 / H6 租约无属主校验 / H7 verdict 三套标度等，见 `app_agent审计报告_20261217.md`）；**scheduler events 契约缺失**（`app.market_cn.auto` 缺 `events`，scheduler 延迟 import 目标，每次触发 ImportError——修法在生产代码，2026-12-19 对账发现）；**P1-e `_verify_formula` 恢复**（grounding.py 被覆盖回退，黄金样本已标 xfail）；evaluation_store.py:913 JSONL 重复读取改用 `chain/_jsonl.read_jsonl`；`cards/self_check/__init__.py` 带 BOM（测试侧已容忍，生产待清理）；**K4/K5 未落地**（packs/ 三域 pack + 卡片按域装配 + 技能取优闭环，总纲批次表）；**B4 严格质量门禁 needs-verification**（冻结 pre/post 快照同模型成对 A/B 后才能签）。后续排期以 `app_agent优化方案_20261218.md` 与 `内核重构_总纲_20261218_TraeCode.md` 为锚（优先级：D2 pin+冒烟 / C1 读数 / M7 轨迹库 → A1 快照 / A2 预算 → B1 教训双口 → G1 域包合同化）。

### 21.3 分层配额（v5 §19.2 拍板，已落代码）

| 层 | 占比 | 来源 | 作用 |
|---|---|---|---|
| 活跃 | 60% | 龙虎榜 / 热榜 / 涨跌停炸板 / 策略扫描 | 主体经验来源 |
| 中热 | 25% | 成交额/换手分层抽样 | 撑开情境维的**中段变异** |
| 低热 + 随机 | 15% | 全市场随机 | 保证情境维有足够的**低尾变异**，兼作天然对照 |

三条硬要求：① 配额按 `date` 强制，不许「今天活跃股多就多采」；② 每层**独立记账**（`sample_layer` 字段）；③ 低热层不得因「分析价值低」被跳过 —— **它的价值不在单条案例，在撑开变异**。

> **为什么必须分层**（第二条理由，同样硬）：若采样集中在少数活跃股，`theme_heat`/`vol_bucket` 等情境维在样本里近乎**常数** ⇒ **条件化失效**（β₀/βⱼ 估不出来）。
> 而 §10.2 的表说明：覆盖 5,000 只 ⇒ 共享参数 361 簇 / 7.4pp；覆盖 500 只 ⇒ 个股级只有 24 簇 / 28.4pp。
> ⇒ **数万条案例的价值，取决于它们覆盖了多少只不同的股票，而不是总条数。**

### 21.4 P3 接线细则（2026-10-14 新增）

```
pairs_*.jsonl（p_base / condition_key / claim_id / extra.horizon）
   ×  qd_agent_resolutions（每 claim 只取最新一条，G24）
      →  samples[{ck, as_of, p_base, y}]        # y ∈ {hit 1.0, partial 0.5, miss/delisted 0.0}
        →  cells{ck: {n_clusters, win_rate, mean_p_base}}
          →  calibration.fit_with_pooling() → β₀（含来源层标注）
            →  coefs_for(ck) → aggregator.aggregate(coefs=...) → p_final
```

| 环节 | 口径 | 为什么不这么写会出事 |
|---|---|---|
| **JOIN 键** | `claim_id`（不是 run / 不是股票） | Δp 的真值 y 挂在 claim 上，按 run 配对会对不上 |
| **y 的来源** | resolution 的 `verdict`（`verdict_score` 缺失时取 `schema.VERDICT_SCORE`） | `undecidable` / `data_missing` 是**常量污染**，不是半票 ⇒ 不进样本 |
| **一 claim 一票** | 同一 claim 多条留痕只认 `res_id` 最大 | resolution 是纯 INSERT（留痕）⇒ 不去重会把**重试次数**当样本数，n 虚涨 ⇒ 门槛虚过 |
| **horizon 过滤** | 默认只收 `T+1`（`QD_CALIB_HORIZON`） | `p_base` 来自 `predict_next_day`（**次日**概率）；拿 T+3 判定校它 = A 尺子量 B |
| **只用 p_base** | β₀ 的 estimand 是「实际胜率 − p_base 均值」 | 用 `p_final` 会让系数去追自己上一轮的修正 ⇒ **自我强化** |
| **n_clusters** | `stat_power.estimate_independent_clusters(天数, 每日本人)` 折算 | 150 只/日 ≈ 4.5 个独立观察；用名义样本数当 n 会**严重高估功效** |
| **τ 与落盘** | 系数落 `data/calib/coefs_cal1.json`，τ 内跨进程复用 | 若每次冷启动都重拟合，`fitted_at` 恒为 now ⇒ τ（季度重估）形同虚设 |

**观测入口**（接线生效与否，不看 Δp 看这些）：

```python
from app.agent.chain import calib_feed
calib_feed.build_report()      # 每格：n_obs / n_days / n_clusters / win_rate / β₀ / source_level
```
`_c3p_pipeline` 的返回值带 `calib{used, source, n_clusters, pooled_n_clusters}`，
pair 的 `extra` 带 `calib_source` / `calib_n` / `calib_pooled_n` ⇒ **事后能一眼看出
这条 Δp 是本格自己的还是借来的**（把借来的当成自己的 = 静默放大）。

> ⚠️ **诚实的边界**：`win_rate` / `mean_p_base` 是**样本等权**均值，而门槛用的是
> **折算簇数** —— 两者口径不同：当"每日本人很多、天数很少"时，点估计方差仍被低估。
> `min_clusters` 门槛 + 层级池化已在保护，但**严格按日等权**要等 O-4 建 `exp_pair`
> 表之后再做（现在先记着，别当它不存在）。
>
> ⚠️ **P3-1 的 `exp_cond_calib` 表仍未建**（附录 F D-2）：当前用 JSON 落盘替代，
> 够跑通链路但不做 JOIN。建表属 O-4 批次，不阻塞 P3 已接线的事实。

---

## 22 优化分析（不考虑兼容性）

> 本章回答「还能不能更优」。每项给：现状 → 目标态、收益、代价/风险、**是否推荐与顺序**。
> ⚠️ 「不考虑兼容性」= 允许改表结构、允许删代码、允许改命名；**不等于允许放松统计纪律**（红线 R1–R5、支撑度门槛、格子封顶一律不动）。

### 22.1 优化项总表

| # | 优化 | 收益 | 代价 / 风险 | 推荐 |
|---|---|---|---|---|
| **O-1** | 盘后四条独立链路 → 单条**日终结算**流水线 | 行情取数 O(4N)→O(N)；同一 as_of 快照保证一致；整批可重放 | 需重排 `evaluator.auto_evaluate`；失败域变大（要分段 try 保留） | **① 先做** |
| **O-2** | `qd_agent_traces` 旧评估链路**退役** | 消掉双账本；消掉 D-7（prompt_sha 3/5 missing 的源头之一）；省盘后时间 | `qd_smoke` 有若干断言要同步摘 | **② 做** |
| **O-3** | 判定取价再加一道：claim 创建即冻结 `exec_date` + **基准价**，T+N 只查本地日线（G21 已修窗口长度，本项是「基准价冻结」的加固版） | 标签可复现、可批量、可回补；**口径变更不再恐惧重算** | 要补一张价格快照表或复用现有日线表 | **③ 做（加固，非救火）** |
| **O-4** | Δp 记账从 JSONL 提到 `exp_pair` 表，并建 `exp_cond_calib` / `exp_cond_registry` | P3 的核心操作是「按 condition_key 聚合」—— JSONL 做不了 JOIN | 一次 migration | **④ 做** |
| **O-5** | 经验存储**合一**：一次推理一行 case（内嵌 EV-1 + pair + condition_key，frame 按 as_of 单独存） | 从「同一次推理散在 4 个文件」到一次写入一次检索 | 要改 `qd_agent_cases` 的 payload schema（本来就要扩展） | **⑤ 做** |
| **O-6** | 权重闭环粒度从 `domain` 升到 `condition_key`（新增 `layer='cond'`） | 闭环对象与条件化引擎对齐；domain 层保留作粗粒度 | 每格 30 簇 ⇒ **只作展示，不作行为调整** | **⑥ 做（限展示）** |
| **O-7** | 观测计数器进程内 → 落盘 JSONL（D-8） | 拿到长期趋势 | 便宜 | **⑦ 做** |
| **O-8** | `app/agent/utils` → `qdutils`（D-13） | 可读性：同名目录在 grep / IDE 检索里易串 | 涉 9 处改名 | ⑧ **降级为可选**（⚠️ 2026-10-13 复核：原动机「sys.path 顺序雷」已被 P5 根治，本项不再是"排雷"，只余可读性收益，不必抢在 O-1 前后做） |
| **O-9** | 日配额 `add_day_usage` 接线 + 自适应算力 U 路由（G9 + §19.2） | 自适应路由不会绕过日成本保护 | 要定 U 的三个权重（不许拍，先观测一季） | ⑨ 做 |
| **O-10** | `admission.json` 落进工作副本 | 干净环境不再「注册 0 个、不抛错」地静默降级 | 与「本地不入库」裁定不冲突（落工作副本即可） | ✅ **已落地（2026-10-13 复核）**：文件实测在 `app/agent/capabilities/admission.json`、未被 .gitignore 忽略（P13 已订正「不在工作副本」的旧说法）。**本项关闭**；残留问题转为 D-9（文件在，但 71 条 `doc` 全空） |
| **O-11** | 小项打包：`run_skill` 白名单下沉（D-11）/ `_skill_seen` LRU（D-12）/ 旧系统反向依赖（D-2） | 各自都是几十分钟 | 低 | ✅ **三项全部收口（2026-10-14）**：D-11 元工具名单下沉 `QD_META_TOOLS` + 白名单改包内相对导入；D-12 LRU 容量上限 `QD_SKILL_SEEN_MAX`；D-2 cron 对外能力出口契约入代码。新增 3 个守卫文件（`test_v6_skill_seen_lru.py` / `test_v6_d11_whitelist_knobs.py` / `test_v6_cron_boundary.py`），变异检验 15/15 全有 bite。**本项关闭** |
| ~~`preselect_stats._NOT_TOOLS`（D-3）~~ | ✅ **已由 P10 根治**（非工具模块改 `_` 前缀，扫描器天然跳过；名单方案整体删除） | — | — | **不做（已解决）** |
| **O-12** | ~~工具面简化：撤掉「LLM plan + lint + 共现权重」三层~~ | ~~省掉预选那一整轮 LLM~~ | ❌ **方向错了**：实测预选 `stock_screen` **-72%** token / `trade_confirm` **-65%**；且净收益随工具数**单调递增**（见 §22.4 成本模型） | **不做（明确保留）** |
| **O-13** | 冻结基线 `p_base` 换成更强的量化模型 | 短期绝对准确率更高 | ❌ 会引入「两腿互喂」风险，且 Δp 的分母变得不可复现 | **不做**（与红线 R2 同源） |
| **O-14** | 预选目录**分级展开**（先给域摘要，只展开命中域）+ 按 query 哈希缓存预选结果 | 工具面上百后预选那一轮自身也不便宜（N=500 时目录 36.7k 字符）；分级后回到 ~1k 量级 | 域摘要要维护；命中域判错会漏（已有 `has_domain_hint` + lint 补位 + `list_tools` 兜底三道） | **⑫ 做**（工具面破 120 个时启动） |

### 22.2 三条最值得先做的（展开）

**O-1 日终结算合一**：现状 `evaluator.auto_evaluate()` 里四段独立 try、各自扫表取数。目标态：

```
daily_settlement(as_of)
  ① build_frame(as_of)              ← 一次取大盘/波动/热点,后面三段共用同一快照
  ② pick_daily_universe(as_of, n)   ← 分层配额
  ③ resolve_due_claims(as_of)       ← 判定用 ① 的价格口径
  ④ weight_feed.feed()
  ⑤ 落 Δp 配对记账
  每段独立 try + 一段失败不阻断其余(保留现状的容错语义)
```

**O-2 traces 退役**：`qd_agent_traces` 现有 874 条 root 已 unverifiable、`qd_agent_weights.sample_count` 全 0 —— 这链路**跑了但没产出可用信息**。保留 traces 作**观测流水**（tool/skill 调用记录），摘掉它的评估写路径与 `update_weights`。

**O-5 经验存储合一**：现在同一次推理的产物散在 `qd_agent_cases`（EV-1 载荷）+ `data/context_frames/*.jsonl` + `data/evidence/*.jsonl` + `data/pairs/*.jsonl` 四处。目标态：

```
qd_agent_cases 一行 = { 原有 CBR 字段
                      + ev: {...EV-1...}
                      + pair: {p_base, p_final, delta_logit, clipped, ...}
                      + condition_key
                      + as_of }        # frame 按 as_of 单独存,不每条重复
```

### 22.3 明确不做 / 需先测量的

- **O-12（撤预选）——不做，且不需要再测量。** 初版把这条写成「需先做 A/B」是**判断错误**：A/B 早就跑过了（`stock_screen` 153,960→43,318 tok，**-72%**；`trade_confirm` 100,150→34,976 tok，**-65%**），再测一遍是重复劳动。真正的判据是 §22.4 的成本模型：**预选的净收益随工具数单调递增**，撤掉它只会让工具面越大越亏。共现权重（K）另有一层价值：它是「可学习」的长期资产，撤了就没了。
- **O-13（换更强基线）**：绝对准确率与 Δp 的可估性是两回事。更强的基线通常更不透明、更难冻结，会破坏 §15.2 的三条理由。
- **扩条件格**：§10.3 的 12 格是**上限不是目标**，实际年 1 先开 ≤3 格。扩格会让每格掉到 30 独立簇以下、全部落进「只出先验值」，等于用实证换精度。

### 22.4 O-12 成本模型（2026-10-13 实测，为什么净收益单调递增）

> 测量脚本：`tmp/measure_preselect_cost.py`（2026-10-14 随 agent/tmp 移除迁到项目级 tmp/）。当前工具面 **53 个**（finance 41 / common 11 / knowledge 1）
> —— ⚠️ 早期版本写「58 个 / common 16」，是 P10 清理误注册统计函数之前的数（2026-10-13 订正）。

**单位成本（实测）**

| 项 | 字符数 | 说明 |
|---|---|---|
| 单工具 JSON schema | **544** | 每步都要随请求下发 |
| 预选目录单行（`name\|desc\|params`，`max_desc=60`） | **73.4** | 只在预选那一轮出现一次 |
| 比值 | **7.4×** | 目录是 schema 的压缩摘要 |
| 预选固定开销（system + prompt 骨架，不含目录） | **504** | **常数，不随工具数变** |

**决定性的一点：schema 是「每步」都发，预选是「一次」。** 撤掉预选不等于省一轮 LLM，而是把「全量 schema × 步数」这笔账加回来。

| 工具数 N | 无预选：N×544×6 步 | 有预选：目录一次 + (必注入 13 + 激活 ≤8)×544×6 步 | 节省 |
|---|---|---|---|
| 53（当前） | 172,992 | 66,410 | **62%** |
| 100 | 326,400 | 69,860 | **79%** |
| 200 | 652,800 | 77,200 | **88%** |
| 300 | 979,200 | 84,540 | **91%** |
| 500 | 1,632,000 | 99,220 | **94%** |

> 本表已按 2026-10-13 实测参数重算（必注入由 16 降为 **11**，P10 清理误注册统计函数所致）。
> **结论不变且更强**：节省率随工具数单调递增，53 → 500 从 62% 升到 94%。

> 模型低估了实测值（实测 -72% vs 模型 62%），差额来自步数从 6→2：工具面窄，模型更少「摸索式」试错。但**趋势是对的且方向不可逆**：固定成本是常数，被省掉的成本线性增长 ⇒ **工具越多，预选越划算**。用户「tools 目录内会有多个域、上百个 tools」的判断，恰恰是**加强**预选的理由，不是撤掉它的理由。

**功能侧：撤掉也不致命，所以更不能拿「没影响」当撤的理由。**
`list_tools` / `search_tools` / `activate_tools`（`tools/tool_discovery.py`，`common` 域 ⇒ 必注入层，永远可达）+ 分层 fail-open（未激活直调就地激活）+ `fallback_domain_tools` 兜底 —— 三条退路都在，所以「撤掉预选功能上跑得通」成立。但**跑得通 ≠ 划算**：省一轮 5k 字符的调用，换回每步 31k→（未来 272k）字符的常驻支出。

**正确的方向是 O-14：给目录分级，而不是把预选删掉。**
N=500 时目录本身 36.7k 字符、占预选输入 99% —— 这确实是个负担，但解法是「先发域摘要（约 10 行），只展开 `has_domain_hint` 命中的 1–2 个域」，把目录压回 ~1k 量级。`build_catalog_grouped(defs, domain_names, ...)` 的域过滤参数**现成就支持**这一改动，只需把「先算命中域 → 再按域建目录」两步串起来。触发条件：工具面破 120 个。

---

## 23 诚实边界：这套系统证不了什么

1. **证不了绝对预测力**：Δp > 0 只说明「经验让概率朝对的方向动了」，不说明 `p_final` 本身有多准（`p_base` 50% → 51% 也是 Δp > 0）。**绝对水平必须另报**（`p_final` 的 Brier / 校准曲线，按季）。
2. **证不了因果**：条件格是**观察到**的，不是随机分配的。「在 `theme_heat=hot` 格里 Δp 显著为正」≠「因为热度高所以经验有用」。随机化呈现证因果明确不做。
3. **证不了跨 regime 稳定性**：12 格已经吃满 361 簇，**不要再按 regime 切第二刀**。
4. **层级池化借来的是先验，不是数据**：`n_eff` 变大、区间变窄 —— 但**窄来自假设（可交换性），不来自观察**。报数时必须同时报「自有独立簇数」和「借用后有效样本数」，不许只报后者。
5. **符号检验在 Δp≈0 时退化为抛硬币**（G20）。这是**最可能失败的方式**，且失败形式是「跑了一年，什么也没测出来」，不是「测出来无效」。
6. **12 格之外的条件空间一律不报数**。第 13 个格子的任何结论都是过拟合。
7. **`computable:false` 的证据永远只能做分组变量**。这条一旦被打破，聚合器就从「定量层」退化成「LLM 意见的另一个马甲」，红线 R1 形同虚设。
8. **Δp 证不了分钟线**（不同 estimand，该用 RankIC / 方向准确率）；日频跑通前**不开分钟线库**，开了也不混。

---
# 附录 · 踩坑点速查（v4）

> 现行为 + 陷阱，不含历史改动记录。改代码前先过一遍本表。

## A. 导入与路径（全包统一 `app.agent.*`）

| 坑 | 说明 |
|---|---|
| **相对 import 要按所在包解析** | 扫引用必须覆盖三种形式：`A.B.C` 连写、`from A.B import C`、相对 `from .rag.x import y`。只扫前两种会把包内相对引用漏成"零引用"，误判死代码 |
| **`python -m` 跑 smoke 误报** | `-m` 先导入 `app.agent.scripts` 包留长名键；必须 `python app/agent/scripts/qd_smoke.py` 直接跑 |
| **`cron_worker` 不是顶层名** | 必须写全 `from app.agent.cron.cron_worker import start_cron_worker` |
| **"是否真执行"查标志位** | 别靠日志（propagate 不可靠），查 `_worker_started` 这类状态标志 |

## B. 工具面与预选

| 坑 | 说明 |
|---|---|
| **域 = 目录名，一级** | `tools/<目录>` 名即域（finance/knowledge/schedule）。**禁止**再引入二级子域（quote/kline/…）——已整体退役；新增领域 = 新建目录放工具文件，框架代码零改动 |
| **工具声明与代码零硬连接** | skills/tools 全走扫描 + docstring（OpenAI Function Calling 标准）；docstring = 给 LLM 的契约，首行承诺了实现不返回的字段 = 教模型幻觉；改实现必须同步描述 |
| **声明名单会静默腐烂** | 凡"工具名 → 属性"的手维护名单（旧 PRESELECT_META / 治理表 / preexec 声明）一律不建——同步是义务，忘了是静默的。预选域表由注册表目录派生，名字出自注册表 ⇒ 结构免疫 |
| **preselect 元数据/preexec 已退役** | 域表吃 `provider.get_domain()`（目录派生）；多工具取数走主循环 bash 脚本（qd_system.txt 指引），不再有框架代跑机制。想恢复先问：代跑声明 = 又一份手维护名单 |
| **docstring 就是契约** | 工具改实现同步改 docstring；撤承诺必须同给出路（该口径去哪个工具取），否则模型只能写"未获取" |
| **frontmatter tools: 对可调全集核** | 技能声明的是 agent 工具；执行型技能的 `run.py` 导出函数不在注册表，声明等于制造幻觉。三来源并集判据（注册表 ∪ ToolProvider ∪ capabilities） |
| **读内核内部契约会静默失效** | `getattr(model,"token_stats")` / `hasattr(agent,"_do_compact")` 内核改名不报错只拿默认值 ⇒ cached 恒 NULL、压缩静默不触发。K1 压平前走 `upstream_compat.py`（唯一入口，探测+记痕+问责）——该文件已随压平删除，契约访问现直接落 `kernel/`（仓内可控，升级走 B5 三方 diff） |
| **模块导入失败 = 静默降级** | 导入挂了只 warning 没人看 ⇒ 落 `_TOOL_MODULE_IMPORT_FAILURES`，smoke test_30 断言为空 |
| **非工具模块 `_` 前缀** | 不是工具就改下划线前缀，扫描器天然跳过。列出 `_NOT_TOOLS` 名单 = 回退旧病 |

## C. 多工具取数（v4 新路径）

| 坑 | 说明 |
|---|---|
| **脚本取数走工具函数同源 import** | `from app.agent.tools.finance.data_tools import agent_get_kline` —— 与工具层同口径，不要在本文件复制计算（旧沙箱语义偏差坑的教训：计算必须复用规范实现） |
| **大结果写临时文件再按需读** | 脚本输出直接 echo 进上下文 = 一次把上下文撑爆；写文件 + `grep`/`read` 取需要的部分。写文件也让"结果大小"与"上下文成本"解耦 |
| **单工具任务别写脚本** | "查 600519 现价"直接调工具；脚本是给 ≥3 个入选工具的多维取数用的。脚本跑挂重写比盲试同一个失败工具快 |
| **脚本里的数据纪律不变** | 数字纪律（每数两个合法来源）照常适用；脚本输出照样带来源工具名 |

## D. 数据库与统计

| 坑 | 说明 |
|---|---|
| **游标行是 dict（RealDictRow）** | 必须 `row['k']`；`row[0]` KeyError。裸 psycopg2 是 tuple 行，别一起改 |
| **`SELECT COALESCE(MAX(id),0)` 必须起别名** | 否则列名是 `coalesce` ⇒ 清理静默跳过 |
| **日期一律 `%Y-%m-%d`** | `%m-%d` 丢年份 |
| **名义案例数 ≠ 独立簇数** | 同一只股连续几天的案例高度相关；所有对外计数双报（§10.4） |
| **统计三坑** | AUC 写成补角；平移置换只平移标签序列；**跨基数比较**（过滤后 n 变小/NaN 静默丢样本 ⇒"过滤提升"多为假象） |

## E. 行为一致性（prompt 与代码必同步）

| 坑 | 说明 |
|---|---|
| **prompt vs 代码** | `qd_system.txt` 写的行为与代码不一致 = 误导模型绕远路（枚举"未激活直调会失败"而行 fail-open）。改分层/fail-open 必须同步 system prompt |
| **compaction 改写历史** | "见上方历史"式引用会失效；指针给可自取的 `read_skill(name=...)` |
| **会话去重键同口径** | `_skill_seen` 键必须 `str(session_id)`，与 `_get_agent` 一致 |
| **格式化 = 一整轮 LLM** | 恢复前必备：超时 / 轻量模型 + max_tokens 上限 / 可选触发 |

## F. 关键裁定（忘掉会返工）

- **会话上下文不做裸跨进程恢复**（D 裁定）：恢复旧消息会把过期工具输出洗成"可溯源"，闭环学到伪规律；跨进程连续性走记忆近史受控通道
- **本地即运行，不做 git 入库**（J 裁定）：本地工作副本即唯一事实源；admission/del 归档不入 git
- **两腿分离**（B.5）：量化臂与经验臂对比而非加权平均；`p_final = p_base + Δlogit` 是在 Δlogit 层相加的合成，不是融合
- **先验量化、后决定**（B.6 精神）：拿不准先装观测计数器，不写自动调参；护栏判据必须可证伪（注入缺陷→必须 FAIL→还原→必须 PASS）

## G. 验证纪律

- **负向验证确认缺陷真注入**：heredoc 转义出错导致缺陷没注入却全绿 ⇒ 落盘脚本（inject/restore）+ 断言还原字节相等
- **env 类改动用真旋钮负向验证**：如 `QD_ON_DEMAND_TOOLS=actor` 复跑
- **护栏判据可证伪**：新增判据跑一次「注入缺陷 → FAIL → 还原 → PASS」；变异检验全抓到才算数
- **第三方包内行为升级即被覆盖**：别去改 venv 里的包（mimoagent），行为差异走本项目 shim/compat 层
