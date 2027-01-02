# AGENT_FLOW — app/agent 全流程细节 v3（2027-01-01 重建版，OpenAI Agents SDK 宿主）

> **定位**：设计文档（本目录 `AGENT_DESIGN_v5.md`）描述"是什么"，本文描述"怎么走"——主流程、分支、子流程、外围、错误处理的逐环节细节。冲突以代码为准。
> **v3 架构变更（2026-12-31）**：自研 mimo 编排宿主（`qd_agent.py` / `qd_plan.py` / `kernel/` / `breakers/` / `domain_router.py` / `qd_run_state.py`）**整体退役**，归档至 `backend_api_python/del/legacy_removed_20261231/`；现网宿主 = `qd_sdk/agent.py::SDKBridgeAgent`（`build_sdk_agent()` 工厂），执行引擎 = **OpenAI Agents SDK**（`openai-agents==0.30.0`，`Runner.run_sync`）。工具分层激活、预选 LLM、域路由 LLM、断路器、回炉循环（plan↔execute）、预算/步数 wrap-up 合成均随之退役。
> **核验**：2027-01-01 逐段对过 qd_service / qd_sdk.agent（含 2027-01-01 内联的 cards/deliver_repair/model） / qd_sdk.tool_bridge / qd_sdk.tracing / cards.runtime / chain.run_status 源码。

---

## 1. 主流程：单次请求全链路

### 1.1 入口与装配

```
用户消息（Web SSE / CLI / cron → qd_queue）
  │
  ▼
agent.py::run_agent(message, session_id=None, timeout=300)   # 统一入口 Facade
  ├── qd_queue.submit(message, session_id) → worker 线程池 → agent.chat(message, session_id)
  └── chat → utils/async_run.run_coro_blocking(_run_sync)   # 协程交专用 daemon 线程自带 loop；
                                                            # 本线程只 join(timeout)，超时置停止位
```

**装配期事件**：
- `qd_sdk/agent.py::ensure_cards_loaded()` 启动期装载卡片（幂等，失败 fail-open）
- `domain_profiles` 启动急切装配（目录扫描全量卡片，不按 enabled 过滤）
- `SDKBridgeAgent.__init__`：`build_tool_registry()`（ToolBox）→ 逐工具 `to_function_tool`（挂 input guardrails）→ `actors.build_actor_tools`（SDK `Agent.as_tool`）→ `Agent(name="qd", instructions, tools, model, hooks)`
- `qd_sdk/tracing.py::install_trace_processor()`：`set_trace_processors` 替换 SDK 默认导出器（不向 OpenAI 平台导出）

### 1.2 QDAgentService._run_sync

```
_run_sync(message, session_id)
  ├── bind_run_session + ensure_run_id（队列入口沿用其 UUID，停止位/钩子同一身份）
  ├── 会话锁（threading.Lock；_acquire_session_lock 在 acquire 前登记在途，
  │     LRU 淘汰据此跳过活跃会话；超时拒绝"[会话繁忙]…"）
  ├── 等锁期间被停止 → 释放锁后直接返回 ""（D-A 修，防锁泄漏）
  │
  ├── 1. bridge.resolve(message)              # resolvers/bridge.py
  │     ├── clarify 非空 + clarify_enabled() → 直接返回反问，不进执行
  │     ├── 解析降级（degraded/degraded_domains）→ strict 域（finance）转 clarify 短路；
  │     │     未声明域降级继续；降级事实落 trace 诊断项
  │     └── 正常 → resolve_info（挂 agent.last_resolve_info）
  │
  ├── 2. agent = _get_agent(session_id)       # 唯一构造路径 build_sdk_agent；per-session LRU
  │     agent.last_user_query = message（预选绝不用 prefetch 增强后的 task）
  │
  ├── 3. agent.plan_prerun(message)           # SDK 宿主：无路由/无续问内联，仅落空域事实
  │     返回 {run_message: task}；域路由已删 ⇒ _qd_run_domains 恒 []
  │     （预跑异常兜底仍保留：reset + 空域 + emit plan_prerun_degraded，P0-6）
  │
  ├── 4. _prefetch(_run_message, session_id, resolve_info)
  │     ├── _memory_block / _rag_block / fragment_patch
  │     ├── 技能注入两路：① 显式点名扫描（整词、绕闸门）② BM25 auto 段（相关性达标即注入）
  │     │   [技能目录] 无条件常驻（执行型技能分发卡片已随 run_skill 退役，见 §3.3）
  │     └── task = 拼接后主任务；prefetch_report 落 trace（trace_prefetch）
  │
  ├── 5. skill_events.record_selection（prefetch 之后，候选快照 = skill_candidates，零 LLM）
  │     + mark_injected（选中与注入两个状态）
  │
  ├── 6. experience_capture + evaluation_store.record_exposure（fail-open）
  │
  └── 7. status, text = agent.run(task)        # SDKBridgeAgent.run（§1.3）
        ├── INTERRUPTED → 返回 ""（用户停止，安静收尾）
        ├── grounding_failed → 服务层兜底安全文案（"本轮结论未通过数字溯源校验…"）
        └── 正常 → memory 写入（best-effort，失败周期性重告警）→ 返回 text 或 ""
```

**`_run_sync` 错误处理**：bridge.resolve 异常 → fail-open 继续；plan_prerun 异常 → 降级重建（reset+空域+trace）；`_prefetch` 任一段异常 → 该段跳过；finally：释放会话锁 / `agent._plan_prerun=False` / unregister hooks / clear_stop_run。

### 1.3 SDKBridgeAgent.run()（单轮执行核）

```
run(task)
  ├── 重置轮内态（_steps_taken/tool_call_errors/_sdk_trace_ids/_qd_continuation_used/
  │     _qd_uncovered/_qd_delivery_acc/_qd_cards_active…）
  ├── pre_plan 卡片：_pblock（terminal block 只留日志不拼入文本）｜ pinj 拼进任务文本
  │     「【工作记忆注入】」（fewshot/memory_loop；必须改 text 而非 add_message——
  │     session 可用时 input 就是 text，add_message 写的投影模型看不到）
  ├── _dynamic_context_text(task)：[当前时间] + [本轮工具面·可直接调用]（全量非 code-only）+
  │     [可直接调用·工具说明] + code-only 目录（qd_tool_face._code_only_directory_summary）
  ├── 校准参考（chain.weight_hints.snapshot 的 domain_calib，本轮主域有值则注入）
  ├── collector = _aftercare._make_collector(task)；trace.run_start
  ├── Runner.run_sync(agent, text, context=self, run_config, max_turns, error_handlers, session)
  │     ├── session = SDK SQLiteSession（:memory:，跨轮上下文；不可用时 _host_input_items 兜底）
  │     ├── model = 线程本地 AsyncOpenAI（不能跨 loop 复用，每线程各建）
  │     ├── RunConfig：tracing_disabled=False + trace_id + workflow_name="qd_agent"；
  │     │     SessionSettings(limit=QD_SDK_SESSION_LIMIT 默认 400)；
  │     │     call_model_input_filter=ToolOutputTrimmer（QD_SDK_TRIM_TOOL_OUTPUTS 可关）
  │     ├── 每个 tool_call 先过 input guardrails：停止探针（on_llm_start 轮边界查停止位，
  │     │     命中抛 _SdkStopRequested）+ pre_action 卡片（make_pre_action_guardrail）
  │     └── 结果经 tools/_observe.py 观测（落盘+摘要+续读游标），tool 消息回写 messages
  ├── _capture_result / _note_usage（SDK usage → model.token_stats）
  ├── 游离   纠正（"上一次回复把工具调用写成了   文本"→ 至多 2 次重试；
  │     仍含且 Idle → status=empty）
  ├── delivery_check 覆盖度核对（§2.4）
  ├── 数字溯源门：_grounding._run_grounding_gate(status, message, run_rewrite=self._rewrite_round)
  │     （内部：概率对账先于比例门 → 数字溯源 → 合规 → 重写轮）
  ├── 证据审查（hold 只加标注；跳过状态同 legacy 口径）
  ├── 交付闸 apply_pre_deliver_gate（pre_deliver 卡片 + 定向修复→复验，§3.2）
  ├── claim 登记（仅 Idle，零 LLM 规则解析契约格式预测句）
  ├── post_deliver / on_trace 卡片
  ├── _flush_usage_to_model；collector.ingest_sdk_traces（SDK function span 并入轨迹树）
  ├── _aftercare._spawn_tail(message, status, trace) ← §1.5（恰好一次，fail-open）
  └── return (status, message)
```

### 1.4 SDK 单 ReAct 循环（Runner.run_sync 内）

```
loop：model 调用（OpenAIChatCompletionsModel；reasoning_signature 保链在 client.create 层）
  ├── 解析 tool_calls → FunctionTool 执行（input guardrails 先过）
  ├── 结果 append tool 消息（工具桥接回写宿主投影，_refresh_messages_projection）
  └── 终止：final output（Idle）/ max_turns（RunErrorHandlers 保留最后答复+收尾说明，
       不抛异常）/ 停止位（on_llm_start → _SdkStopRequested → INTERRUPTED）/ 异常 → ERROR
```

### 1.5 收尾 _spawn_tail（异步后台，由 run() 调，恰好一次）

```
_spawn_tail(message, status, trace=None)
  ├── 快照纪律：collector + message + status + usage 快照（后台不读宿主易变字段）
  ├── _collect()（后台）
  │   ├── snapshot() + collector.on_agent_finish + flush() → qd_agent_traces
  │   │   （SDK function span 经 ingest_sdk_traces 按 (name, 规范化入参) 去重并入）
  │   ├── _intake_accountability() → decisions + claims
  │   ├── trace.run_finish()
  │   ├── _c3p_pipeline()（claim 级五段）
  │   └── _record_case() → qd_agent_cases
  └── QD_TAIL_ASYNC=1（默认）异步；=0 同步
```

**收尾错误处理**：全程 fail-open（异常 warning 不冒泡）；run 仍返回正常 status。

---

## 2. 分支流程

### 2.1 澄清短路

```
bridge.resolve(message)
  ├── clarify 非空 + QD_RESOLVER_CLARIFY≠0 → 返回反问 → chat 直接返回，不进执行
  ├── 解析降级（degraded/degraded_domains）→ 失败域声明 policy.subject_resolve_strict
  │     （当前仅 finance）且问句带标代码形态 ⇒ 转 clarify 短路；其余降级继续
  └── clarify 空 → 正常执行
```

**错误处理**：resolve 异常 → fail-open（双保险兜一层）；降级事实落 trace（injected=False）。

### 2.2 工具面（SDK 宿主：全量直调 + code-only 隔离）

```
【legacy 已退役】分层激活（core/on_demand/search_resources/activate_tools 自动激活）
【现行】qd_sdk/tool_bridge.build_tools：
  ├── discover_all_tool_classes()：tools/<域>/ BaseTool 子类（code_call/bash/edit/glob/
  │     grep/write/ast_grep，插件式发现）
  ├── read / task 直接实例化（actor/compact 已随 SDK 路径退役；update_plan 已删）
  ├── ToolProvider 公开函数经 FnToolAdapter 挂载（域函数工具，code-only 走 code_call）
  ├── to_function_tool：schema 原样透传（strict_json_schema=False）
  └── is_tool_enabled：非 code-only **全量常驻**（省 activate_tools 往返）；
        code-only 域不直调（_code_only_names），requires_confirm 例外；
        QD_TOOL_CONNECT disabled 仍尊重；判定异常 fail-open 放行
```

**工具地图**（_dynamic_context_text）：[本轮工具面·可直接调用] 全量名单 + [可直接调用·工具说明] + code-only 目录（"仅代码调用"标注）。

**错误处理**：单工具桥接失败 → 跳过该工具（warning）；分层失败 → fail-open 全暴露。

### 2.3 技能注入（_prefetch 两路）

```
_prefetch（qd_service，run 前一次调用）
  ├── 技能注入两路（单一来源）：
  │   ① 显式点名扫描（消息文本出现技能目录完整名，词边界整词，绕过金融闸门）
  │   ② BM25 auto 段（相关性达标即注入正文，无域闸门二次过滤）
  │   [技能目录] 无条件常驻：未注入正文技能逐行「名字：一句话适用场景」；
  │     命中技能正文由 _prefetch 直接注入（渐进式：首段+大纲+路标），
  │     超大技能给「按需读」指针文案（read_skill 文案，工具未注册）
  │   （执行型技能分发卡片随 run_skill 于 2027-01-01 B 方案退役，本节仅存历史口径）
  └── 方法论型技能 → 使用场景 + [技能大纲] + [按需读取] 路标
```

**错误处理**：技能注入/补位异常 → fail-open；候选快照 skill_candidates 零 LLM。

### 2.4 交付核对（delivery_check，覆盖度续跑）

```
_delivery_verdicts(message)：问句确定性抽取期望交付物（六类：计数型/时序锚点型/多标的
  清单型/预测型/清单条数型/对比型软提醒），与最终文本对账 → uncovered 列表
  ├── 每次 Idle 落 delivery_check trace（续跑前后各一次）
  ├── uncovered 非空 且 未续跑过 且 delivery_check 开启 ⇒ 注入续跑指令再走一轮
  │     （每轮至多一次；_qd_continuation_used 防无限续跑）
  └── 泛问句抽取空 ⇒ 该轮不核对
```

**语义**：未覆盖不再整轮回炉（Idle 即成功），而是在本 run 内**注入续跑指令再跑一轮**补齐交付。

### 2.5 grounding 门（数字溯源 + 合规拦截 + 概率对账）

```
_run_grounding_gate(status, message, run_rewrite=self._rewrite_round)
  ├── 跳过状态：truncated / empty / budget_wrapped / step_wrapped / interrupted / error
  ├── 概率对账（check_probability_grounding，先于比例门）：契约格式概率必须能在
  │     观测语料/已登记 claims 溯源（chain.claims.probability_mentions 单一真源）
  ├── 数字溯源门：域门放行（_evidence_review_applies：code/方法论轮不查数字）
  │     ├── 空语料加严：零工具 + ≥2 数字 ⇒ 拦
  │     └── guide = _grounding_violation_timed(message, corpus)
  ├── 合规拦截：banned = _banned_violation(message)（承诺式表述，全域）
  ├── 循环：while (guide or banned) and retries < grounding_max_retries
  │     └── _rewrite_round(prompt)：Runner.run_sync 重写轮（复用主 run 的 session/model）
  └── 收口：仍存 → grounding_failed（服务层兜底安全文案）
```

**证据域口径**：只认子目录域（provider.get_domains()）；根目录公共域（shell/文件/code_call）不计；溯源门只在显式声明域生效（当前仅 finance 审）。

### 2.6 轮次触顶（max_turns）

```
max_turns = QD_SDK_MAX_TURNS > config.step_limit(>0) > 默认 60
触顶 → SDK RunErrorHandlers(max_turns)：保留最后答复 + 追加收尾说明（不抛异常）
⇒ 不再有 budget_wrapped / step_wrapped 一次性无工具合成路径（随 legacy 退役）
```

### 2.7 空结果 / 游离纠正

```
ReAct 循环空结果：final output 为空 → status=empty（带 run_key 文案）
游离   文本：
  ├── Idle 且含    → 注入纠正指令（"请改用标准工具调用"）→ 至多 2 次 Runner.run_sync 重试
  └── 仍含且 Idle → status=empty
```

---

## 3. 子流程

### 3.1 code_call 混合动作

```
code_call(code, language="python", ...)
  ├── job_runner.run_job() 启动子进程 tools/code/_code_call_runner.py，cwd = run 级工作区
  │     （runtime/workspace.py：run_<id>/workspace/{data,scripts,out}；QD_WORKSPACE 生效）
  │     ├── 注入 call_tool(name, **params)（不抛，回 {ok,payload,observation,out_file}）/
  │     │   parallel_call / tools.<name> 按需代理（抛异常可 try/except）+ dump(name,payload)
  │     └── 只走 ToolProvider 函数面；不开放 write/edit/bash；确认闸函数工具被拒绝
  ├── snippet/脚本/stdout/stderr/calls/result 全落 artifact（runtime/artifacts.py）
  ├── 观测：大结果完整落盘，父上下文收结构摘要 + head+tail 预览 + 续读游标；
  │     read_artifact 同参 180s 重复 → repeat 提示；json_paths 多段读取
  └── code_call_result 事件 → metrics_readout 算成功率
```

**错误处理**：墙钟/停滞异常 → 完整双路输出落盘，父上下文只收短错误原因 + head+tail 预览；Aftercare 从 calls.jsonl 补记嵌套调用；异常 fail-open。

### 3.2 能力卡钩子（cards/ 15 卡）

```
CardRuntime（cards/runtime.py，宿主钩子总线；qd_sdk/agent.py 内联薄适配复用）
  ├── 装载：registry.py 扫描 cards/<id>/card.yaml；scope.py card_applies 域过滤
  │     （domains 缺省=全域通用；非空=与 run 域集合有交集才加载；未知→通用 fail-open）
  ├── 卡状态：effective_status = env 开关 > manifest.status（draft/shadow/active/disabled）
  │     shadow 卡照跑但不应用 Effect（只落 card_shadow 观测）；active 才应用
  ├── Effect 六型：inject_context / block / advise / rewrite / annotate / metric（terminal 短路）
  ├── 钩子时机（SDK 宿主）：
  │     ├── pre_action : SDK input guardrail（make_pre_action_guardrail，每个工具调用前）
  │     ├── pre_plan   : run() 开头（注入文本 / terminal block 只留日志）
  │     ├── pre_deliver: 交付闸 apply_pre_deliver_gate（grounding/证据审查之后）
  │     ├── post_deliver / on_trace : 交付后（返回值丢弃）
  │     └── after_step : （预算熔断已随 legacy 退役；卡片 after_step 无宿主派发点）
  └── fail_mode：fail-open（卡异常不阻断主链）/ fail-closed（卡异常阻断）
```

**15 卡**：ledger / anti_pattern / num_linter / self_check / memory_loop / failure_mining / fewshot / calibration / eval_trio / prediction / termination / actionable_error / caliber / web_ref(默认 off) / regime_winrate(shadow, finance)

**prediction 卡五件套（pre_deliver，active，finance）**：对"已给多空判断"的交付确定性核对「方向/概率(条件件)/时间窗/证伪/动作」，缺件 block+metadata.repair → 定向修复（validate→repair→revalidate，修不好贴横幅，fail-open）；概率件按观测语料条件化（无合法概率源不逼数字，降级 if-then 情景推演）。

**错误处理**：卡异常 → debug/warning fail-open；卡装载失败跳过 + warning；shadow 卡效果必须按 status=="active" 过滤（否则溜进主链）。

### 3.3 技能执行（run_skill → 子进程）【已退役，2027-01-01 B 方案】

> run_skill 已退役（`_run_skill` 退出工具面注册）；`exec/skill_params.py` 与
> `scripts/skill_run.py`（`_run_skill` 子进程依赖）已归档至 `del/`。以下为历史口径。

```
run_skill(name, arguments)
  ├── 1. 执行型技能白名单（qd_service._EXECUTABLE_SKILLS_CACHE 自动映射，
  │     不再手工维护 skill_run.EXECUTABLE_SKILLS）2. fn 白名单 3. signature 未知参数拦截
  ├── 4. job_runner.run_job() 启动子进程 scripts/skill_run.py
  │     ├── 墙钟超时（600s）→ kill_tree；停滞看门狗；产物落 tmp/skill_output/jobs/<ts>_<name>/
  ├── 5. 回传 {ok, result(预览≤20k字符), full_path, elapsed_s}
  └── 6. 空结果 → 按「空结果纪律」收尾交付
```

**错误处理**：子进程崩溃隔离 / 超时击杀 / 主上下文只拿摘要；异常 fail-open 返回错误给模型。

### 3.4 SDK 追踪（qd_sdk/tracing.py）

```
QDTraceProcessor（set_trace_processors 替换 SDK 默认导出器，不向 OpenAI 平台导出）
  ├── 宿主 _run_config 必须 tracing_disabled=False + trace_id，否则 span 不产生
  ├── SDKTraceCollector：保留原 TraceCollector 对外契约（aftercare/claims/评估闭环消费）
  │     SDK function span 作为工具节点来源；hook 路径已登记调用按 (name, 规范化入参) 去重
  └── run 末 collector.ingest_sdk_traces(trace_ids) 并入 qd_agent_traces 轨迹树
      （有界 OrderedDict cap 32，按 trace_id 存，run 结束 pop 防泄漏）
```

**错误处理**：processor 只注册一次；span 采集/并入失败 fail-open。

### 3.5 子代理（qd_sdk/actors.py）

```
build_actor_tools(host, tools)：SDK Agent.as_tool 生成 actor_explore / actor_general 两个 FunctionTool
  ├── 角色提示与工具清单取自 subagent_presets.py（同一份资产，不重写）
  ├── operation.tools 显式白名单（explore 收缩只读预设；general 从父代理可用面选；禁嵌套）
  └── 子代理 model 每轮在 run() 里跟宿主线程 model 对齐
```

### 3.6 web_ref 回炉检索（默认 off）

```
retrieve/web_ref.py（唯一实现，cards/web_ref on_replan 薄壳）
  ├── QD_WEB_REF=off|shadow|active（默认 off，12-24 用户裁定关停）
  ├── 缓存：进程内 TTL（QD_WEB_REF_TTL=600s）
  └── 措辞：「非证据」声明，结尾显式禁止引用数字；只进规划输入
```

**错误处理**：检索失败 → text=""，fail-open。

---

## 4. 外围流程

### 4.1 盘后维护（chain/maintenance.run_post_market_maintenance）

```
EvalWorker（chain/evaluator，每天 17:10 等 post_market_done）
  └── run_post_market_maintenance(run_date)   # 单文件 runner，逐 job 独立 try（fail-soft）
       ├── auto_evaluate（daily）          ← §4.4
       ├── stat_mining（daily）            ← §4.3
       ├── v5_collection（daily）          # 情境帧 D1/D2，不可重建
       ├── skill_brew（daily）             ← §4.2
       ├── policy_brew（daily）            # LLM 迭代卡片策略 overlay
       └── card_judge（daily）             # 卡片裁判 correct 率定性，只降不升
```

**错误处理**：全 job 隔离（out[name].error），不抛、不影响其它 job。

### 4.2 技能酿造（skill_brewer.brew_skills）

```
brew_skills(min_runs=5)
  ├── 候选查询（qd_agent_traces 近 N run）→ prompts/skill_brew.txt → LLM 生成/修订 SKILL.md
  ├── 门禁（skill_state/skill_registry.validate_gates）
  ├── 发布：skill_registry.publish_skill_doc（原子写盘 + registry 登记）
  ├── 幂等：溯源注释含 chain=<name> 的技能已存在 → 跳过
  └── 收工前 refresh：refresh_skill_adapter（刷 skills 单例 + service 实例）
```

**错误处理**：酿造失败 fail-open；refresh 失败 → warning（下次启动生效）。

### 4.3 统计层挖掘（stat_mining.run）

```
stat_mining.run(horizon="T+1")
  ├── 读 experiment_config.json（approved 且 wired 才生效）
  ├── _fetch：outcomes LEFT JOIN 快照 condition_key（PIT）；verdict ∈ COUNTED_VERDICTS 判定
  ├── 切片算 hit / lift / Wilson CI → interpret → alerts
  └── 产物 tmp/statmining/slice_evidence_{horizon}_{run_date}.jsonl
```

**错误处理**：数据不足 → insufficient（不崩不编造）；异常不中断其它 job。

### 4.4 T+N 回评四步（auto_evaluate）

```
auto_evaluate(days_old=1, market="CNStock")
  ├── ① judgment.extract_pending()          # LLM 抽 code/verdict/expect（宽松契约）
  ├── ② evaluate_pending()                  # pnl 算术判对错（无 LLM）
  │     ├── 只认 factors.expect（up/down）；缺省 ⇒ correct=NULL 不进胜率
  │     └── 前置门：交易日历成熟门 + K 线窗口截断门
  ├── ③ resolve_due_claims(limit=200)       # 追责（无 LLM；claim 交付时已登记）
  └── ④ weight_feed.feed()                   # 喂权重（EMA 慢调）
```

**样本入库两条互斥来源**：技能逐票（技能脚本自写 qd_agent_traces）/ 对话批量（extract_pending；SQL 排除 stock_code 非空行）。反馈链分治：pairs/校准链/domain_calib 活链保留；qd_skill_feedback 影子链已下线。

### 4.5 队列与停止位（qd_queue + qd_hooks）

```
qd_queue.py：submit → queue → worker 线程池 → agent.chat（Flask/Cron/CLI 共用）
qd_hooks.py：run 级停止位 request_stop / request_stop_run / clear_stop_run /
  is_stop_requested_run / is_session_stop_requested（run_id 键，防邻居 run 误删）
SDK 侧停止：_SdkStopHooks.on_llm_start 在 LLM 轮边界查停止位，命中抛 _SdkStopRequested
⇒ Runner 中断本轮 → run() 收 interrupted → 服务层返回 ""
运行中插话：SDK 自身能力承载（不再有 message_queue 插话通道）
```

### 4.6 追踪与审计（audit/trace_adapter + qd_sdk/tracing）

```
TraceAdapter（audit/trace_adapter）：run_start / on_step / on_error / run_finish / emit
  ├── 落盘：utils.jsonl_io.append_jsonl（跨进程锁 + fsync + 原子追加）
  └── fail-soft + warn-once（各方法进程内按方法去重，失败只 warning 一次后丢弃事件）
SDK tracing：QDTraceProcessor 采集 agent/function/generation/guardrail span →
  SDKTraceCollector → ingest_sdk_traces 并入 qd_agent_traces（替代 trace_collector.py）
关键 trace 事件：prefetch / tool_face_ready / delivery_check / evidence_review /
  plan_prerun_degraded / run_exception / card_inject_rejected / tool_face_final / run_finish
```

---

## 5. 错误处理总表

### 5.1 fail-open / fail-closed 清单

| 组件 | fail 方向 | 说明 |
|---|---|---|
| bridge.resolve | 降级可闭 | 解析失败 → degraded；strict 域转 clarify 短路，其余降级继续 |
| plan_prerun（SDK 空实现） | fail-open + 降级重建 | 预跑异常 → reset + 空域 + trace |
| _prefetch 任一段 | fail-open | 该段跳过，其余照常 |
| 技能注入/补位 | fail-open | 失败不影响主流程 |
| 工具桥接（单工具） | fail-open | 跳过该工具（warning） |
| 工具分层（_sync_tool_tiers） | fail-open | 分层失败 → 全暴露 |
| is_tool_enabled 判定 | fail-open | 异常放行 |
| pre_action / pre_deliver 卡片 | fail-open | 卡异常不阻断主链 |
| grounding 门 | **fail-closed** | 溯源/合规多次不合规 → grounding_failed + 安全文案 |
| 概率对账 | fail-closed（拦编造概率） | 契约概率不可溯源 → 拦 |
| 证据审查 | fail-open | hold 只加标注 |
| delivery_check 续跑 | fail-open | 核对异常跳过 |
| _spawn_tail | fail-open | 收尾异常不冒泡 |
| web_ref 检索 | fail-open | 失败 → text="" |
| fragment_patch | fail-open | 补丁加载异常跳过 |
| 记忆写入 | fail-open | 失败周期性重告警（M6） |
| trace 落盘 | fail-soft | 失败只 warning 一次后丢弃事件 |
| Guard 交易确认 | **fail-closed** | 交易操作必须用户确认（硬闸） |
| 卡 block/rewrite Effect | **fail-closed** | terminal 短路语义 |
| SDK RunErrorHandlers(max_turns) | 保留答复 | 触顶不抛异常，附收尾说明 |

### 5.2 终态枚举（RunStatus，`chain/run_status.py`，9 值）

| 终态 | 语义 |
|---|---|
| `Idle` | 正常成功收尾 |
| `truncated` | （SDK 路径不再产生；枚举保留兼容） |
| `empty` | 模型未返回文字 / 游离   纠正后仍含 |
| `budget_wrapped` / `step_wrapped` | （随 legacy wrap-up 合成退役，枚举保留兼容） |
| `grounding_failed` | 数字溯源门 / 合规拦截（服务层兜底安全文案） |
| `LimitsExceeded` | （SDK 路径由 max_turns 触顶替代，枚举保留兼容） |
| `interrupted` | 用户停止 / on_llm_start 探针中断 |
| `error` | 异常穿透（收尾必达） |

### 5.3 告警去重

- trace：各方法**进程内按方法去重**，失败只 warning 一次后丢弃该事件
- fail-open：`utils/env_helpers._warn_once`（warn-once + degraded 累计计数，健康度落 tmp/health.json）
- 记忆写入：`_MEM_FAILS` 计数，每 100 次周期性重告警（M6）
- 跨进程锁 + fsync + 原子追加：`utils/jsonl_io.append_jsonl`

### 5.4 常量与开关速查

| 开关/常量 | 默认 | 作用 |
|---|---|---|
| `QD_SDK_SESSION_LIMIT` | 400 | SDK SessionSettings **历史条数**上限（限的是 item 数**不是轮数**：一轮可含多条 assistant/tool item，超限即静默丢弃最早的历史。<=0 = 不限） |
| `AGENT_LLM_TEMPERATURE` | （不设置） | **主循环**（SDK Runner.run_sync）采样温度。未设置 ⇒ 不注入 model_settings，行为与不配完全一致；非数值 ⇒ 忽略并告警。与 `audit/trace_adapter.py` 写进复现元数据的 temperature **同一个名字**，避免记录与实际不符 |
| `QD_LLM_THINKING` | （不设置） | 思考（reasoning）开关；off/0/false/disabled ⇒ 主循环经 `extra_body` 注入 `{"thinking":{"type":"disabled"}}`，与 `llm.complete()` 同判据（M15） |
| `QD_SDK_MAX_TURNS` | 60（>step_limit>默认） | Runner 单 run 最大轮次 |
| `QD_SDK_TRIM_TOOL_OUTPUTS` | 开 | ToolOutputTrimmer（旧轮超大 tool 输出→预览） |
| `QD_SDK_TRIM_RECENT_TURNS` / `_MAX_CHARS` / `_PREVIEW_CHARS` | 2 / 6000 / 1000 | 修剪窗口参数 |
| `QD_PLAN_ROUNDS` | （退役） | 回炉循环随 legacy 宿主退役，SDK 路径无回炉 |
| `QD_EVIDENCE_REVIEW` | 开 | 证据自审（0/off/false/no 关） |
| `QD_WEB_REF` | off | web_ref 回炉检索（off/shadow/active） |
| `QD_CARD_PREDICTION` | active | prediction 卡五件套 |
| `QD_CARD_REGIME_WINRATE` | shadow | regime_winrate 卡 |
| `QD_TOOL_DIRECTORY` | 1 | 工具目录（code-only 目录段） |
| `QD_SESSION_MAX` / `QD_SKILL_SEEN_MAX` | （默认） | 会话/技能去重 LRU 容量（淘汰有在途保护） |
| `QD_RESOLVER` / `QD_RESOLVER_CLARIFY` | 1 / 1 | 澄清整套 / 只解析不阻断 |
| `QD_JUDGMENT_EXTRACT_*` | 5/1000/240/1 | 回评抽取批量/扫描/预算/天数 |
| `QD_TAIL_ASYNC` | 1 | 收尾异步（0 回退同步） |
| `QD_DELIVER_REPAIR` | 开 | 交付定向修复（0/off/false/no 关） |

---

## 6. 流程图（Mermaid）

### 6.1 主流程（SDK 宿主）

```mermaid
graph TD
    A[用户消息 qd_queue] --> B[run_agent → chat → run_coro_blocking]
    B --> C[_run_sync]
    C --> D{bridge.resolve}
    D -->|clarify 非空| E[短路反问返回]
    D -->|降级+strict域| E
    D -->|正常/降级继续| F[_get_agent: build_sdk_agent]
    F --> G[plan_prerun 空实现 + _prefetch 技能两路]
    G --> H[SDKBridgeAgent.run]
    H --> I[pre_plan 卡 + 动态上下文 + 校准参考]
    I --> J[Runner.run_sync: SQLiteSession + FunctionTool]
    J --> K{停止位?}
    K -->|是| L[interrupted 返回空]
    K -->|否| M[游离 纠正 ≤2]
    M --> N{delivery_check 覆盖?}
    N -->|未覆盖| O[注入续跑指令再跑一轮]
    N -->|覆盖/续跑过| P[grounding 门: 概率对账+数字溯源+合规]
    O --> P
    P --> Q{grounding_failed?}
    Q -->|是| R[安全文案]
    Q -->|否| S[证据审查 → 交付闸 pre_deliver+修复 → claim 登记]
    S --> T[post_deliver/on_trace → ingest_sdk_traces → _spawn_tail]
    R --> T
    T --> U[返回 text]
```

### 6.2 单轮 run() 收尾顺序

```mermaid
graph TD
    A[Runner.run_sync 结果] --> B{含  游离?}
    B -->|是| C[纠正指令重跑 ≤2]
    B -->|否| D[delivery_check 核对]
    C --> D
    D --> E[_run_grounding_gate]
    E --> F{grounding_failed?}
    F -->|是| G[安全文案]
    F -->|否| H[证据审查 hold=标注]
    H --> I[apply_pre_deliver_gate]
    I --> J[claim 登记 仅Idle]
    J --> K[post_deliver/on_trace 卡]
    K --> L[flush usage + ingest_sdk_traces]
    L --> M[_spawn_tail 收尾]
```

### 6.3 盘后维护（EvalWorker → maintenance）

```mermaid
graph TD
    A[EvalWorker 17:10 post_market_done] --> B[run_post_market_maintenance]
    B --> C[auto_evaluate 四步]
    B --> D[stat_mining]
    B --> E[v5_collection]
    B --> F[skill_brew]
    B --> G[policy_brew 卡片策略 overlay]
    B --> H[card_judge 卡片裁判]
    C --> C1[extract_pending LLM]
    C1 --> C2[evaluate_pending pnl 算术]
    C2 --> C3[resolve_due_claims]
    C3 --> C4[weight_feed.feed]
```

---

> **维护约定**：代码改流程时同步本文对应节。**不要再按 legacy 口径写**（mimo 内核/预选/断路器/回炉循环/分层激活均已退役）；工具面增删走 `qd_sdk/tool_bridge.py` + `qd_tool_face`；宿主主链在 `qd_sdk/agent.py::SDKBridgeAgent.run()`。冲突以代码为准。
