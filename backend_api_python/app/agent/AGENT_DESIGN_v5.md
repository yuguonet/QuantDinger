# QuantDinger Agent 设计文档 v5 —— SDK 执行宿主 × 条件化预测引擎（2027-01-01 重建版）

> **读本文前先看这三条**
> 1. **本包就是本文描述的执行系统**，现名 `app/agent/`（`app.agent.*`）；2026-12-31 起执行引擎为 **OpenAI Agents SDK**（`openai-agents==0.30.0`），自研 mimo 编排宿主整体退役（归档 `backend_api_python/del/legacy_removed_20261231/`）。
> 2. **本文描述现状**（代码即文档），不写改动史；历史沿革查 git 历史、各模块头注与 `docs/archive/`。
> 3. **全流程细节（分支/子流程/外围/错误处理）见本目录 `AGENT_FLOW_v3.md`**——本文描述"是什么"，那份描述"怎么走"。
>
> **数字口径**：标「实测」的为可复现基线；标「未实测」的不许当承诺。
> **引用纪律**：*行号只作线索，函数名才是锚*。

> **同步记录**
> - 2027-01-01 重建（署名：TeleAgent）：对照 2026-12-31~2027-01-01 代码（SDK 迁移提交）**从零重建**——旧版（12-30 核对版）归档至 `docs/archive/AGENT_DESIGN_v4_20261230.md` / `AGENT_FLOW_v2_20261230.md`。本文全部断言按现网源码核验：宿主 `qd_sdk/agent.py::SDKBridgeAgent`、引擎 `Runner.run_sync`、工具桥 `qd_sdk/tool_bridge.py`、卡片薄适配与交付闸 `qd_sdk/agent.py`（原 cards.py / deliver_repair.py 2027-01-01 已内联）、SDK 追踪 `qd_sdk/tracing.py`；legacy（qd_agent/qd_plan/kernel/breakers/domain_router/qd_run_state）已归档。冲突处以代码为准。

---

## 第 0 章 本文主张（记住这五句）

1. **执行引擎外置**：QuantDinger 不自研 agent 循环——编排宿主只做「QD 领域能力装配 + 质量门 + 收尾」，循环交给 OpenAI Agents SDK（Runner.run_sync），领域资产（tools/chain/cards/domain_packs）原样复用。
2. **工具面全量直调 + code-only 隔离**：非 code-only 工具全量常驻 SDK FunctionTool 面（256K 窗口下直调 18 个工具仅 +2% 上下文，省掉激活往返）；域插件声明 `TOOLS_VIA_CODE=True` 的函数工具只走 code_call，直调被拦截改道。
3. **质量门后置且确定性**：数字溯源门（含概率对账）、证据审查、交付核对（覆盖度续跑）、交付闸（pre_deliver 卡片+定向修复）全部是 run 末的确定性环节，零 LLM 判定为主、fail-open 旁路。
4. **记忆交给 SDK**：跨轮上下文 = SDK SQLiteSession；QD 侧只保留 pre_plan 卡片注入（fewshot/memory_loop 工作记忆）与预取块（记忆/RAG/技能）。
5. **预测是交付契约不是可选项**：predict_* 工具面产出可溯源概率，prediction 卡五件套拦截缺件，交付时零 LLM 登记 claim，盘后 pnl 算术回评——使命「历史→预测→决策」闭环。

---

# 上编 · 执行系统（现状）

## 1 设计思路

```
用户消息（Web/CLI/cron）
  → qd_queue 统一队列 → agent.chat → _run_sync（服务门面）
  → bridge.resolve 澄清优先（拿不准就反问）
  → _prefetch（记忆/RAG/技能注入，拼主任务）
  → SDKBridgeAgent.run（pre_plan 卡 → 动态上下文 → Runner.run_sync → 质量门 → 收尾）
  → aftercare 后台收尾（落库/追责/C3P/案例）
```

三层决策树不变：Chain（编排）→ Skill（专业分析）→ Tool（数据/指标）。技能自由度优先：框架只规定"怎么被调用"与"样本怎么进回评"，不规定技能内部怎么判、输出什么格式。

## 2 目录树（关键件）

```
app/agent/
├── agent.py               # 对外 Facade：run_agent/chat（qd_queue 派发）
├── qd_service.py          # QDAgentService：会话/LRU/锁/_run_sync/_prefetch
├── qd_queue.py            # 统一任务队列（submit→worker→chat；停止位在 qd_hooks）
├── qd_hooks.py            # run 级停止位 + 会话钩子表（run_id 键）
├── qd_sdk/                # ★ SDK 接管层（宿主+桥+卡适配+交付闸+追踪+子代理）
│   ├── agent.py           # SDKBridgeAgent（build_sdk_agent 工厂；主链 run()）
│   │                      #   + 内联：卡片薄适配(cards)、交付闸(deliver_repair)、build_sdk_model(model)（2027-01-01 合并）
│   ├── tool_bridge.py     # 工具→FunctionTool（ToolBox 替代旧注册表；schema 原样透传）
│   ├── tracing.py         # QDTraceProcessor + SDKTraceCollector（替代 trace_collector）
│   ├── actors.py          # 子代理（SDK Agent.as_tool：actor_explore/actor_general）
│   ├── reasoning.py       # reasoning_signature 保链
│   └── __init__.py        # 包定位：只在此 import SDK，不污染主链顶层
├── qd_tool_face.py        # ToolFaceService：工具分层/code-only 目录/可用性探测
├── qd_grounding.py        # GroundingService：数字溯源门 + 证据审查
├── qd_aftercare.py        # AftercareService：_spawn_tail 收尾链
├── qd_deliver_repair.py   # 定向修复实现（validate→repair→revalidate）
├── qd_config.py           # 系统模板/窗口/压缩口径
├── agent_config.py        # 配置分组读口（RouteConfig/ObserveConfig/budget 组表）
├── skills_adapter.py      # 技能装载/渐进注入/热刷新（skills 单例）
├── tools/                 # 顶层 19 py（code_call/artifact_tools/exec_tools/read/task/
│                          #   web_search_tools + _provider/_observe/_fn_adapter 等）
│   ├── finance/(31) code/(12) sysctl/(2)   # knowledge/ 已删（12-28）
│   └── finance 新增 predict_tools（12-28 P0-5：predict_tail_prob/select_tail_topk/
│             predict_direction_prob/market_context_frame/domain_calibration/stat_mining_slices）
├── cards/                 # 15 卡（runtime.py 钩子总线 + registry.py 装载 + scope.py 域过滤）
├── chain/                 # 42 py：回评/追责/C3P/酿造/挖掘/预测契约/评估存储
├── domain_packs/           # 域 pack（finance 六件 + wiring 组合根 + query_deliverables 六类抽取）
├── domain_profiles/       # 域卡片注册表（finance/code）
├── resolvers/             # 实体解析（bridge：澄清优先 + 降级转 clarify）
├── rag/ memory/           # 检索四路线 + 跨会话记忆
├── runtime/               # artifacts（原子写/受限读）/workspace（run 级工作区）/env/model
├── models/                # 三协议模型适配（anthropic/openai_chat/openai_responses）
├── exec/                  # job_runner（子进程：kill_tree/墙钟/停滞看门狗）
├── plan/                  # 4 py（catalog/domain_state/tool_groups；预选退役后仅域装配）
├── audit/                 # TraceAdapter 执行留痕
├── utils/                 # budget/grounding/case_memory/jsonl_io/health/env_helpers 等 20 py
├── scripts/               # qd_sdk_smoke（回归）/qd_bench/qd_prompt_eval/skill_run 等 17 py
└── skills/                # Python 类技能（base.py 基类 + _p_up_judge.py；
                          #   SKILL.md 格式仍兼容支持，现网无 markdown 技能实例）
```

**已退役（归档 del/legacy_removed_20261231/）**：qd_agent.py、qd_plan.py、kernel/（mimo 内核 vendor）、breakers/（断路器链）、domain_router.py（路由 LLM）、qd_run_state.py、trace_collector.py、message_queue.py（拆分入 qd_queue/qd_hooks）、events.py、chain/skill_forge.py、cards/route。

## 3 注册机制

### 3.1 工具

- 扫描：`tools/` 下 public 函数（`_` 前缀为 helper）按文件名排序注册；BaseTool 子类经 `discover_all_tool_classes()` 插件式发现。
- SDK 桥：`qd_sdk/tool_bridge.build_tools` → 逐工具 `to_function_tool`（**schema 原样透传**，不用 `@function_tool` 装饰器重生成；`strict_json_schema=False`）；容器 `ToolBox` 替代旧 MimocodeToolRegistry。
- 直调面：`is_tool_enabled` 非 code-only **全量常驻**（不再分层激活；`activate_tools` 仅兼容 facade，回 unknown/disabled/code_only 提示）；code-only 域（`TOOLS_VIA_CODE=True`）不进直调 schema，`_should_expose` 过滤，读不到标记时 fail-closed 隐藏直调；`QD_TOOL_CONNECT` disabled 仍尊重。
- 同名函数后载静默覆盖——已知权衡。

### 3.2 技能

双格式装载（skills_adapter）：① **Python 类技能**（`skills/*.py` 继承 `base.Skill`，现网唯一实例形态）；② SKILL.md 技能（`skills/*/SKILL.md`，Anthropic 标准，兼容契约保留、现网无实例）。frontmatter `tools:` 加载期对注册表强校验（幽灵名 ⇒ unavailable + 启动期告警，fail-loud）；正文工具引用 lint；注入渐进式（使用场景+大纲+路标；执行型技能分发卡片已随 run_skill 于 2027-01-01 退役）；`[技能目录]` 无条件常驻。

### 3.3 子代理

唯一同进程子代理 = `qd_sdk/actors.py`（SDK `Agent.as_tool` → actor_explore/actor_general）；角色资产 `subagent_presets.py`；`task` 是任务账本，不是重复实现（`run_skill` 子进程流水线已于 2027-01-01 B 方案退役，实现保留供恢复）。

### 3.4 域卡片

`domain_profiles/` 注册表 + finance/code 卡片；启动急切装配、enabled 实时读库；依赖方向 卡片→框架合法；三处同名对齐单位 = 域名（tools/<域> + domain_profiles/<域> + domain_resolvers/<域>）。

## 4 工具观测与代码通道

- **观测层唯一裁切点**：`tools/_observe.py::observe()`——小结果原文；大结果完整落盘（`runtime/artifacts.py` 原子写）+ 结构摘要 + 512B 预览 + 续读游标；`read_artifact` 支持行游标/json_paths 多段/同参 180s 重复提示；域结论投影 + 通用表格投影（`_generic_table`）。
- **代码通道（常开无开关）**：finance/sysctl/code 域函数工具只走 code_call；模型写 `tools.<name>(**params)` 或 `call_tool(name, **params)` 到 code_call（cwd = run 级工作区 `runtime/workspace.py`，data/scripts/out）；编排主循环：规划取数清单 → 一次 code_call 写完整取数 → read_artifact 按 json_paths 读块 → 缺口写新代码再跑。
- **SDK 输入修剪**：`ToolOutputTrimmer`（call_model_input_filter）把旧轮超大 tool 输出换成预览（QD_SDK_TRIM_*）。

## 5 SDK 宿主（SDKBridgeAgent）

### 5.1 装配（build_sdk_agent）

- `Agent(name="qd", instructions=_render_instructions(), tools, model=_thread_model(), hooks=_SdkStopHooks())`
- **会话记忆**：SDK `SQLiteSession`（:memory:）；不可用时 `_host_input_items()` 兜底（等价 LocalMemory）。
- **模型**：`qd_sdk/agent.py::build_sdk_model` 复用 `llm.resolve_provider`；AsyncOpenAI 不能跨 loop ⇒ 线程本地 model（`_thread_model`），每轮 run() 重设宿主与子代理 model。
- **运行配置**：`RunConfig(tracing_disabled=False, trace_id, workflow_name="qd_agent")` + `SessionSettings(limit=QD_SDK_SESSION_LIMIT=400)`。
- **reasoning_signature 保链**（qd_sdk/reasoning.py）：SDK 自带 model 不经本仓 models/openai_chat.py ⇒ 在 `client.chat.completions.create` 层包保链（input items 层实测不可行：Converter 抛 UserError）；增强面，装不上静默退化。

### 5.2 主链（run()）

```
pre_plan 卡片（fewshot/memory_loop 注入拼进任务文本；terminal block 只留日志）
→ _dynamic_context_text（[当前时间]+[本轮工具面·可直接调用]+说明+code-only 目录）
→ 校准参考（domain_calib）
→ trace.run_start → Runner.run_sync（SQLiteSession/max_turns/error_handlers）
→ 游离   文本纠正（≤2 次）
→ delivery_check 覆盖度核对（未覆盖且未续跑 ⇒ 注入续跑指令再跑一轮，每轮至多一次）
→ 数字溯源门（概率对账先于比例门 → 数字溯源 → 合规 → _rewrite_round 重写轮）
→ 证据审查（hold 只加标注）
→ 交付闸 apply_pre_deliver_gate（pre_deliver 卡 + 定向修复→复验）
→ claim 登记（仅 Idle，零 LLM）
→ post_deliver/on_trace 卡 → _flush_usage_to_model → ingest_sdk_traces
→ AftercareService._spawn_tail（恰好一次）
```

- **停止位**：SDK Runner 无 step 边界钩子 ⇒ `_SdkStopHooks.on_llm_start` 在 LLM 轮边界查停止位，命中抛 `_SdkStopRequested` → INTERRUPTED（服务层返回 ""）。
- **轮次触顶**：`RunErrorHandlers(max_turns)` 保留最后答复 + 收尾说明（不抛异常）；无 budget/step wrap-up 合成。

### 5.3 工具执行路径

每个 tool_call 先过 input guardrails（停止探针 + pre_action 卡片）→ FunctionTool 执行 → `_observe` 观测 → tool 消息回写宿主投影（`_refresh_messages_projection`，session 正常时由投影接管，消除双写）。

## 6 卡片系统

- CardRuntime（cards/runtime.py）：shadow 照跑不应用、active 才应用、disabled 跳过；Effect 六态（inject_context/block/advise/rewrite/annotate/metric）；注入额度只观测不拦截。
- 域过滤：scope.py card_applies（domains 缺省=全域；非空=与 run 域集合交集；未知→通用 fail-open）。
- SDK 适配：qd_sdk/agent.py 内联卡片薄适配（复用 emit，按 status=="active" 过滤 shadow 效果）；pre_action 走 SDK input guardrail（make_pre_action_guardrail），其余钩子宿主 `_card_dispatch` 显式调用（pre_plan/pre_deliver/post_deliver/on_trace）。
- 15 卡：ledger/anti_pattern/num_linter/self_check/memory_loop/failure_mining/fewshot/calibration/eval_trio/prediction/termination/actionable_error/caliber/web_ref(默认 off)/regime_winrate(shadow)。
- prediction 卡（pre_deliver，active，finance）：五件套齐备性（方向/概率条件件/时间窗/证伪/动作），缺件 block+repair → 定向修复；概率件按观测语料条件化（不逼模型编概率）。

## 7 技能系统

见 §3.2。注入两路（显式点名扫描 + BM25 auto）；酿造链（skill_brewer：LLM 修订→门禁→publish_skill_doc→幂等跳过→refresh）。（执行型技能分发卡片 + run_skill 子进程已于 2027-01-01 B 方案退役；`_run_skill` 实现在 `tools/exec_tools.py`，其依赖 `exec/skill_params.py` / `scripts/skill_run.py` 已归档至 `del/`。）

## 8 交付质量门

- **数字溯源门**（GroundingService）：证据域只认子目录域；溯源门只在显式声明域生效（当前仅 finance）；空语料加严；重写轮走 `_rewrite_round`（复用 session/model）。
- **概率对账**：契约格式概率必须能在观测语料/已登记 claims 溯源（chain.claims.probability_mentions 单一真源）；先于比例门（编造概率通常仅 1~2 个数字）。
- **预测句豁免 hold**：含契约格式预测句豁免「暂不判断」，置信低降级 if-then 情景推演。
- **交付核对**：问句确定性抽取六类期望交付物（计数/时序锚点/多标的清单/预测型/清单条数/对比软提醒）；未覆盖 ⇒ 本 run 内续跑一轮补齐（不是整轮回炉）。
- **交付闸**：pre_deliver 卡 block+repair → validate→repair→revalidate（qd_deliver_repair）→ 修好替换原稿、否则贴横幅（fail-open）。
- **claim 登记**：Idle 收尾零 LLM 解析契约格式预测句直接写 claims（附 claim_id 尾注），盘后 resolve_due_claims 追责闭环。

## 9 回评与自进化

- auto_evaluate 四步（LLM 只在①；②pnl 算术；③追责；④喂权重）；只认 factors.expect，缺省不进胜率；样本双来源互斥（技能逐票/对话批量）。
- qd_agent_weights 五层（skill/factor/chain/domain/domain_calib）；tool 层已退役。
- pairs→校准链（c3p/calib_feed/p_final_feed）活链；共现权重支整链已删。
- 盘后 JOBS 六项（auto_evaluate/stat_mining/v5_collection/skill_brew/policy_brew/card_judge），全 job 独立 try 隔离。

## 10 观测与评测

- TraceAdapter（fail-soft+warn-once；jsonl_io 跨进程锁+fsync+原子追加）+ QDTraceProcessor/SDKTraceCollector（SDK function span 按 (name,规范化入参) 去重并入 qd_agent_traces；替代 trace_collector）。
- 评测：qd_sdk_smoke（SDK 路径机制级冒烟：装配/主链/stray 纠正/工具回写/delivery_check/SDK Session，离线 ScriptedModel 不调真实 LLM）/ qd_bench（五维）/ qd_prompt_eval / qd_dispatch_ab。
- fail-open 健康度：warn-once + degraded 累计计数落 tmp/health.json（utils/health.py）。

---

# 下编 · 条件化预测引擎（目标态）

## 21 预测契约链（12-28 起已落地）

| 件 | 落地 |
|---|---|
| 阶段 0 工具面 | predict_tail_prob / select_tail_topk / predict_direction_prob / market_context_frame / domain_calibration / stat_mining_slices（概率从工具观测来，天然可溯源） |
| 阶段 1.1 五件套卡 | prediction 卡 pre_deliver 拦截 + 定向修复（active，finance） |
| 阶段 1.2 claim 登记 | 交付时零 LLM 登记 + claim_id 尾注 |
| 阶段 1.3 预测型问句 | query_deliverables 第四类抽取（「怎么看/明天/后市/该不该」⇒ 须含前瞻判断） |
| 阶段 2.4 概率对账 | check_probability_grounding 先于比例门 |
| 阶段 2.5 自审分流 | 预测句豁免 hold，低置信降级情景推演 |

**未落地/待验证**：regime_winrate 卡 kill_criteria 转正（shadow→active 观察期）；域校准注入升为可调工具的全面 A/B；Brier 校准闭环（概率对账已拦编造，定向校准待样本）。

---

# 附录

## A. 退役清单（勿再按其接线）

qd_agent.py（mimo 宿主）/ qd_plan.py（预选+域路由）/ kernel/（mimo 内核）/ breakers/（断路器链）/ domain_router.py / qd_run_state.py / trace_collector.py / message_queue.py（拆分）/ events.py / chain/skill_forge.py / cards/route / tools/knowledge/ —— 均归档 `del/legacy_removed_20261231/` 或此前批次。

## B. 开关速查（详表见 AGENT_FLOW_v3 §5.4）

`QD_SDK_SESSION_LIMIT`(400) / `QD_SDK_MAX_TURNS`(60) / `QD_SDK_TRIM_TOOL_OUTPUTS` / `QD_WEB_REF`(off) / `QD_CARD_PREDICTION`(active) / `QD_CARD_REGIME_WINRATE`(shadow) / `QD_RESOLVER`/`QD_RESOLVER_CLARIFY` / `QD_DELIVER_REPAIR` / `QD_TAIL_ASYNC` / `QD_SESSION_MAX` / `QD_JUDGMENT_EXTRACT_*`。

## C. 文档指针

| 文档 | 主题 |
|---|---|
| `AGENT_FLOW_v3.md`（本目录） | 全流程细节（2027-01-01 重建版，SDK 宿主） |
| `docs/archive/AGENT_DESIGN_v4_20261230.md` | 上一版（legacy 口径，2026-12-30） |
| `docs/archive/AGENT_FLOW_v2_20261230.md` | 上一版流程（legacy 口径） |
| 本目录 `AGENTS.md` | 架构现状审计锚点（以它为准） |
| 本目录 `约束.md` | 研发约束唯一权威 |
| `规划机制对齐方案.md` / `ToolSearch_渐进披露_方案_20261224.md` | 历史机制记录（已退役，历史参考） |
