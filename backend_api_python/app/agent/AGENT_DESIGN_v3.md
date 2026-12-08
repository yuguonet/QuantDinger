# QuantDinger Agent 设计文档 v3 —— 执行系统 × 条件化预测引擎（合并重写版）

> **📌 2026-10-13·P6 目录改名（读本文前先看这三条）**
> 1. **本包就是本文描述的执行系统**，现名 `app/agent/`（`app.agent.*`）。
>    它先后叫过：`app/agent` → `app/agent_legacy`（给新版让位）→ **P6 收回 `app/agent`**。
> 2. 文中**历史路径一律按现名读**：早年的 `app/agent/...` 指的就是本包；
>    期间的 `app/agent_legacy/...` 也已随 P6 改回 `app/agent/...`。
> 3. 那套新版骨架（v6）**已于 2026-10-13 P16 整体退役**：目录 `app/agentcore/`
>    归档到 `del/agentcore_retired_20261013/`，`/api/agent2/*` 路由同步摘除
>    （`app/routes/__init__.py` 原注册处刻意不做 try/except 兜底，摘目录必摘路由）。
>    前端对该前缀本就零调用。⚠️ 它走之前留下的 **LLM 出口已于 P15 先迁回本包**
>    （`app/agent/llm.py`）、**统计功效三件套**（`estimate_mde` /
>    `estimate_independent_clusters` / `required_days_for_mde`，本文 §10.2 的
>    唯一可执行实现）迁至 `app/utils/stat_power.py`。其余为该骨架自有的
>    工具/运行时实现，随目录归档，本文不再描述。

> **本文取代谁**
> - 取代 `backend_api_python/app/agent/AGENT_DESIGN_v2.md`（执行系统现状）
> - 取代 `agent扩展设计-v5.md`（条件化预测引擎）
> - 吸收 `agent扩展设计-v4.md`（测量学）的统计地基与实测数字，做成**自包含**
> - 取代后 v2 / v5 移入 `del/agent_design_pre_v3_20261013/` 归档；v3 / v4 保留作历史沿革（v4 是测量学原始论证，v3 只引结论）
>
> **本文的两编分界（读之前先看这一条）**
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

> 📌 **本文所有「实测」数字的时点与口径（2026-10-22 重测；2026-10-13 版留档见附录 Z）**
> - **窄口径（QD 自建工具面 = 工具 + 能力层，探针 `tmp/probe_design_drift_*.py` 可复现）**：
>   注册表 **93** 个（工具 **53** + 能力层 **40**）；必注入 **8** / 按需 **85**
>   （`CORE_TOOL_DOMAINS=("common","meta")` 域）。
> - **宽口径（叠加 mimo 原生工具）**：2026-10-17 快照 **101**（必注入 **15** / 按需 **86**）。
>   ⚠️ 10-17 曾把宽口径 101 与 10-13 窄口径 92 直接相比（"工具数 92→101"）、把宽口径
>   schema 75,299 与窄口径 49,507 相比 —— 均为**口径混用**（2026-10-18 订正，见附录 Z）。
>   同口径下 10-13 的 92 → 10-18 的 89，差在 finance 工具净减 4：`indicator_tools`
>   模块下线（并入 `technical_analysis`）、`backtest_tools` 两工具被 `agent_*` 系列替代，
>   `auto_bt_tools` 同批新增。**10-19 的 89 → 95**：`indicator_tools`/`backtest_tools`
>   两模块于 10-18 17:02 被**无记录恢复**（+6 工具）——详见**附录 AN**
>   （2026-10-19 用户裁定：保留恢复、正式登记）。
>   **10-21 的 95 → 96**：`tools/finance/analysis_tools.py` 新增 `get_price_stats`
>   （用户 10-20 补丁，**有记录**）——详见**附录 AO**。
>   **10-22 的 96 → 98**：v52 统一发现口 `tools/resource_catalog.py` 新增
>   `list_resources`/`search_resources` 两个 common 域工具（附录 AP2）。
>   **10-22 的 98 → 93**：旧 5 个发现动词（`list_tools`/`search_tools`/`list_skills`/
>   `list_capabilities`/`search_capabilities`）从 LLM 工具面**摘除**（实现保留为内部 API），
>   统一口 `list_resources`/`search_resources` 成为唯一发现入口（附录 AP.5）。
>   **10-18 起正文一律以窄口径为准，宽口径数仅作 10-17 留档。**
> - **schema 体积（窄口径 2026-10-22 实测，含能力层 93 工具）**：全量 **55,366 字符**、必注入 **3,570 字符**。
>   ⚠️ 2026-10-17 记的全量 75,299 / 必注入 11,281 是**宽口径**（含原生编码家族 schema），
>   不可与窄口径数相比。**体积口径以本行为准，历史数勿再引用。**
>   ⚠️ 10-19 的 55,977 → 10-21 的 57,252（+694）即 `get_price_stats` 的 schema；
>   10-22 的 +94 是 `run_skill` docstring 描述 skill_run 整条目裁剪+preview_note
>   （10-21 晚落地的真实功能，基线滞后非缺陷，见附录 AP）；
>   10-22 的 +993 是 v52 统一发现口两个新工具 schema（附录 AP2）；
>   10-22 的 −1,804 是旧 5 发现动词摘除（附录 AP.5）；
>   10-22 的 −1,169 是工具 docstring 开发元信息清理（附录 AP.6：20 个工具描述
>   删除日期/版本号/方案编号/事故叙述，纯语义契约保留）。
> - 工具变少而 schema 反而变大（P12 时就有此现象）：P12 恢复了 finance 的
>   自包含参数（如 kdj 的 m1/m2），单工具 schema 变胖；2026-10-17 又叠加描述增厚。
>   结论方向**不变且更强** —— 全量下发更不可行，分级与预选的必要性只增不减。

| 约束 | 后果 |
|---|---|
| 工具面 **93** 个、全量 schema **55,366 字符**（窄口径含能力层实测；宽口径 10-17 快照 101 / 75,299） | 全量下发不可行 ⇒ 必须分级，且必须每轮现算 |
| 结论里的数字必须可溯源 | 需要 grounding gate（数字溯源拦截） |
| 用户会问"你上次说的对不对" | 需要追责四表 + T+N 真值判定 + 反哺行为 |

### 1.2 设计原则

| 原则 | 落地形态 |
|---|---|
| **最小工具面** | 三级分级 + 预选 + lint；必注入层 **8** 个 / 全量 **93** 个（窄口径，见 §1.1） |
| **fail-open 优先** | 预选空手有域兜底、未激活直调就地激活、能力层补位；宁多不可断 |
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
│  cron 由 cron/cron_worker.start_cron_worker 在 app/__init__ 启动        │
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
│   1 _maybe_preselect_tools  ← 外置 plan + 确定性 lint + 域兜底           │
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
├── mimo_boot.py          # mimoagent 依赖引导
├── upstream_compat.py    # ★ mimoagent 内部契约唯一访问口(F15,2026-10-18)：token_stats/
│                         #   cache_read_tokens/_do_compact/MIMOCODE_CORE_TOOL_NAMES；
│                         #   缺失=None/False+WARNING(探测+记痕+问责,非兜底)
├── constants.py          # 全局常量单一事实源(AGENT_MAX_STEPS 等)
├── domain_registry.py    # 跨层分类学注册表（2026-10-14 精简：只留有消费方的 4 字段/4 API；
│                         #   数据域词典**单源**在 preselect/domain_state.py::DATA_DOMAINS
│                         #   ——2026-11-28 P7 后 tool_preselect 仅兼容 re-export）
├── log.py
│
├── tools/        [37 py]  工具层:顶层 13(含 __init__) + finance 21 + knowledge 3
│   ├── tool_discovery.py     # search_tools / list_tools / activate_tools(两级装载)
│   ├── skill_tools.py        # list_skills / read_skill / run_skill
│   ├── capability_tools.py   # search_capabilities / call_capability / list_capabilities
│   ├── memory_tools.py       # remember / recall
│   ├── format_utils.py       # 元工具 format_result(_MUST_HAVE,不进注册表)
│   ├── web_search_tools.py   # 元工具 web_search(博查/Tavily/baidusearch/SearXNG 四引擎降级)
│   ├── _base.py              # Tool ABC + ToolResult(含 metadata 槽,F16) + re-export(下划线=非工具)
│   ├── _provider.py          # ToolProvider 注册表(扫描/注册/查询/元数据；2026-11-28 P1 起
│   │                         #   注册期收集各模块 PRESELECT_META——预选元数据随工具声明)
│   ├── _preselect_meta.py    # PreselectMeta dataclass+校验(工具自声明的预选元数据:
│   │                         #   domains/序位/index_only/index_route/stock_only, P1)
│   ├── _schema_gen.py        # OpenAI schema + 「什么是工具函数」判据
│   ├── _serialize.py         # 结果序列化(TSV/紧凑 JSON/空值剥离)
│   ├── _fn_adapter.py        # FnToolAdapter:裸函数工具零改动适配 mimo BaseTool(F16:from_raw+metadata 合并)
│   ├── _availability.py      # 启动期工具可用性探测(进系统提示工具地图)
│   └── finance/(21) knowledge/(3)
│     ※ **扫描规则(2026-10-13 P10)**:文件名以 `_` 开头 = 非工具模块,
│       扫描器天然跳过。取代已删除的 `_SKIP_FILES` 名单(曾有两份且实测漂移:
│       mcp 侧漏登记 availability ⇒ 自检函数被暴露成 MCP 工具)。
│       finance/ 下同样适用:_em_utils / _screener_config / _analysis_utils。
│     ※ **非工具模块已于 P10 改 `_` 前缀**(base→_base、availability→_availability);
│       本清单早期版本把新旧两个名字并列(base.py 与 _base.py)且 tool_discovery
│       重复列两次,是文档笔误,现已按实际目录订正为 14 个(含 __init__.py);
│       2026-10-14 归档 _pagination.py 后为 **13 个**。
│     ※ 预选管线(tool_preselect / preselect_stats / preselect_cooc)已于 P9 迁出
│       本目录到 app/agent/preselect/ —— 它们不是工具,不该住在自发现目录里。
│     ※ mcp_bridge.py 于 P10 删除(从未接线:requirements 未声明 mcp、零启动入口)
│     ※ filesystem_tools.py 已退役;mimo 原生 lowercase 目录由基类注册
│     ※ **_pagination.py(444 行)于 2026-10-14 归档 del/deadcode_20261014/**
│        —— AST 复核(三形式 import + 全仓扫描 + 同名异物判定)确认全仓零引用。
│        目录树顶层随之 14 → 13。
│     ※ **finance/ 21 → 19（2026-10-16~18）**：`indicator_tools` 模块整体下线
│       （并入 `technical_analysis`，见 `_provider.py` 注释）、`backtest_tools`
│       两工具（run_backtest / get_backtest_history）被 `agent_*` 系列替代；
│       `auto_bt_tools` 同批新增（§5.3）⇒ 净 -4 工具、-2 文件。
│     ※ **finance/ 19 → 21（2026-10-19 登记）**：上述两模块于 2026-10-18 17:02
│       被**无记录恢复**（旧版原样回填，+6 工具）——证据见**附录 AN**；用户已裁定
│       **保留恢复、正式登记**（2026-10-19），目录树数字按现状同步，
│       `_provider.py`/`tool_preselect.py` 相关注释已改为正式状态说明。
│
├── capabilities/ [4 py]  三级能力层(admission.json 准入 **68** → 注册 40)
│     ※ **admission.json 就在工作副本里**(2026-10-13 订正:早期注「不在工作副本」
│       与事实相反)。实测 **71 条目 / 68 准入 / 3 排除 / 29 项让位域内 ⇒ 注册 39**(10-13 时点)。
│       (2026-10-13 晚 P14 又订正:此前写「69 准入 / 1 项导入失败」——那项
│       `app.market_cn.auto.store:get_signal_by_code` 是**幽灵条目**(函数从未存在),
│       已改 `admitted:false` + `recheck_note`,故排除数 2→3、准入 69→68。
│       **零行为变更**:注册数当时为 39,它从来没注册上。)
│       (2026-10-18 基线同步:注册 39→40,为 admission 增长后当前实测,探针 B3。)
│
├── chain/        [38 py] ★ 追责 + 评估 + 权重闭环 + 条件化预测引擎(下编)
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
│   ├── backtest_bridge.py    # ★ §5.3 回测桥(2026-10-18 随 auto-backtest 落地,含预算/钳制/落盘)
│   └── reset.py / schema.py / store.py / judge_stats.py / skill_brewer.py
│   └── skill_registry.py / skill_events.py  # ★ skill 治理改造(2026-10-19)：稳定身份+生命周期注册 / 反馈事件链(附录 AM 前置,见 §14 skill 改造系列)
│   ├── stat_mining.py        # ★ ②统计层切片挖掘(2026-12-06,只读)：三元组切片 hit/lift/CI,数据不足自报
│   ├── maintenance.py        # ★ 盘后维护 runner(2026-12-06)：JOBS 登记+门控,EvalWorker 每轮调一次
│   ├── skill_forge.py        # ★ 模式F锻造发布器(2026-12-08)：门禁→原子写盘→登记→收工前 refresh
│   └── experiment_config.json # ★ ②统计层预注册配置(approved+wired 才生效)
│
├── skills/       [7 目录]  market-screener / strategy-debug / auto-backtest(**含 run.py,可执行**)
│                           + market-prediction / stock-analyzer
│                           / auto-finance-query-stock / auto-agent
│                           （目录名 2026-11-30 按现状订正；P6 起 frontmatter `tools:`
│                             加载期对注册表合同校验，幽灵名 ⇒ 技能 unavailable）
├── exec/        [2 py]  ★ 子进程作业执行器（F26-D1，2026-10-18）：job_runner
│                         #   kill_tree(杀进程树)/run_job(墙钟+停滞看门狗)/touch_progress；
│                         #   bridge _kill_tree 已移交（留委托 seam），skill_run 经此出口
├── rag/          [7 py, 1314 行]  检索:BGE reranker + pgvector(PgVectorStore) + PG FTS + 聊天历史/关键词
│     消费方 3:agent.py(_build_retriever 四路线 / _build_reranker)、tools/knowledge/knowledge_tools.py:62、utils/case_memory.py:200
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
├── utils/        [12 py, 2686 行] 共用件:budget / calibration / case_memory / grounding / json_parser /
│                                 logger / mask / md_format / prescan / tracing / text_match
│     ※ text_match.py（28 行，2026-11-28 R3 清账）：names_in_text 统一单源
│       （词边界判据，preselect 两侧 re-export 原名）
│     消费方 28(**全包最大枢纽**):chain×4、qd_*×4、scripts×3、tools/finance×11、
│                                 tools/knowledge、trace_collector、tests×3
├── resolvers/    [6 py,  968 行] 实体/时间/复合解析 + 澄清优先(bridge 挂取数前,clarify 非空短路反问)
│     消费方 2:qd_service.py(296/451/454/467)、scripts/qd_smoke.py
├── cron/         [5 py, 1526 行] 定时任务:cron_tools(工具面) + cron_worker(执行) + guards
│     消费方 4 **全在包外**:app/__init__.py:423(启动 start_cron_worker)、routes/cron.py、
│                            routes/health.py、tests/test_v6_legacy_boundary.py
│     ⚠️ 即 D-2「被**旧系统**反向依赖」:摘旧路由会直接断掉定时任务启动
│     ⚠️ 10-21 同步（用户 10-19 补丁,附录 AO）:4 py/969 行 → 5 py/1581 行
│       （新增 cron/guards.py 守卫 + cron_worker 增补）
├── audit/        [2 py,  106 行] TraceAdapter 执行留痕(root/skill/tool 三层)
│     消费方 1:qd_agent.py:53 顶层导入,按 `trace_enabled` 实例化
└── preselect/    [12 py, 3679 行] 预选管线(P9 从 tools/ 迁出;2026-11-28 P7 按变更轴拆分):
      │   ├── tool_preselect.py   # 门禁?否→ 快路由/兜底/lint(**预选策略轴**) + 兼容 re-export 面
      │   │                       #   (552 行;1853 行拆分后外部调用面零变化,v9 基线逐键对拍即契约)
      │   ├── domain_state.py     # 域三表/装配/域识别/锚点/闸门(**文本识别轴**,387 行)
      │   ├── tool_index.py       # 倒排索引(纯叶子,94 行)
      │   ├── plan_io.py          # 提示词/plan 解析/消息装配(**提示词调优轴**,261 行)
      │   ├── catalog.py          # 目录呈现/缩目录/技能目录/分级(**token 治理轴**,635 行)
      │   ├── domain_builder.py   # PRESELECT_META → 域三表纯派生(69 行,P1)
      │   ├── domain_lexicon.py   # 域词典(93 行,P1)
      │   ├── candidate_index.py / preselect_cooc.py(共现权重 K) / preselect_stats.py
      │   ├── tool_groups.py      # T7 组注册表,2026-10-17(data 组成员从 DATA_DOMAIN_TOOLS 派生)
      │   └── __init__.py         # ★ 装配单点 _assemble_domain_tables(注册表就绪后派生域表,
      │                           #   fail-open:装配失败退回词典兜底,绝不补出未注册名)
      └─ 消费方 8:qd_preselect.py、qd_tool_face.py、qd_aftercare.py、scripts/qd_smoke.py、
                   tests/{_p9_preselect_baseline,test_preselect_cooc,test_v14_preselect_capability_catalog,
                   test_v9_preselect_pipeline,test_v17i_tool_groups,test_v17j_skill_preselect}.py
├── **qd_agent.py 的 P6 拆分产物**(执行核按职责拆开,不是散落的杂物):
│   ├── qd_tool_face.py       # 工具面 get_model_query_kwargs(每轮现算)/ 启动期预加载
│   ├── qd_preselect.py       # _maybe_preselect_tools(预选接线)
│   ├── qd_aftercare.py       # _spawn_tail(后台收尾)/ _intake_accountability / _record_case
│   ├── qd_budgeting.py       # _account_budget 成本记账
│   ├── qd_grounding.py       # grounding gate 数字溯源
│   ├── qd_guards.py          # 观测型守卫
│   ├── qd_hooks.py           # 生命周期钩子
│   ├── qd_config.py          # 配置与常量(CORE_TOOL_DOMAINS / _context_window)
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
│                 skill_revise.md / tool_preselect.yaml / wrapup_summary.md
│                 evidence_extract.md / verdict_judge.md / skill_engineer.yaml / func_overlap.yaml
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
| `qd_agent.py` | 执行核（**P6 已拆**） | `execute_action` 分层 fail-open 留在本文件；`get_model_query_kwargs` 拆到 `qd_tool_face.py`、`_maybe_preselect_tools` 拆到 `qd_preselect.py`、收尾三件拆到 `qd_aftercare.py`（落点见 §2.2） |
| `qd_tool_face.py` | 工具面 | ★ override `get_model_query_kwargs` **每轮现算**工具面 —— 整套分层的前提；工具面启动期预加载 |
| `qd_aftercare.py` | 收尾三件 | `_spawn_tail`（后台收尾总入口，QD_TAIL_ASYNC 异步）→ `_intake_accountability`（追责入库）→ `_c3p_pipeline` → `_record_case`（经验留痕） |
| `tools/_provider.py` | 工具注册与扫描 | 扫描判据：文件名以 `_` 开头即跳过（**P10 起**）。⚠️ 早期版本的 `_NOT_TOOLS` / `_SKIP_FILES` / `_ENTRY_NAME_DENY` 三套名单**均已删除**，不要再按旧文档把它们加回来。★ 2026-11-28 P1：注册期收集各模块 `PRESELECT_META`（陈旧声明告警丢弃，不静默） |
| `preselect/tool_preselect.py` | 预选策略轴 + 兼容面 | 加法先于减法；有补位则不得作废。★ 2026-10-17：新增 `build_skill_catalog` / `parse_skill_field`，`parse_plan` 加**关键字** `valid_skills`。★ **2026-11-28 P7 拆分**：1853 行 → 552 行（快路由/兜底/lint），域表/索引/plan 解析/目录分住 `domain_state` / `tool_index` / `plan_io` / `catalog`；本文件保留**兼容 re-export 面**（外部调用面零变化，v9 基线逐键对拍即契约） |
| `tools/_preselect_meta.py` + `preselect/domain_builder.py` | 预选元数据 → 域表派生 | ★ **2026-11-28 P1**：工具自声明 `PRESELECT_META`（domains/序位/index_only/index_route/stock_only），`ToolProvider` 注册期收集，`domain_builder` 纯函数派生域三表与指数治理名单；装配单点 `preselect/__init__`（fail-open，绝不补出未注册名）。**新增/改名工具不再碰中央大表** |
| `preselect/tool_groups.py` | T7 组注册表 | ★ 2026-10-17 新增：data 组成员**从 `DATA_DOMAIN_TOOLS` 派生**（单一事实源）；展开规则 = 单项优先、组间冲突 `disabled` 最严格胜出 |
| `tools/skill_tools.py` | 技能读写 + 执行分发 | `read_skill` 读方法论；`run_skill` 跑流水线（子进程） |
| `scripts/skill_run.py` | 执行型技能子进程入口 | 白名单注册表 + fn 白名单 + 参数校验 + 超时击杀 + 产物落盘 |
| `chain/claims.py` | 追责抽取 | 纯函数；闸门判不出来就拦（宁漏不脏） |
| `chain/label_spec.py` | 口径真源 | 持有期单位恒为**交易日**；`hold_days` 严格 / `resolve_hold_days` 宽松（全项目唯一兜底处） |
| `chain/weight_hints.py` | 权重消费 | TTL 600s 快照；**务必经此入口读权重** |
| `resolvers/bridge.py` | 澄清 / 实体解析 | 挂在取数**之前**；clarify 非空即短路反问 |
| `qd_service.py` | 会话与预取 | 技能渐进式注入 + 会话级去重 + 执行型技能分发卡片 |
| `utils/case_memory.py` | 案例记忆（CBR） | `record_case` 写入 / `retrieve_cases` 检索 / `backfill_by_root` 延迟回填；`incorrect` 硬排除、pending 降权 |
| `preselect/preselect_cooc.py` | 预选共现权重（K） | 缺数据/样本<50/异常一律退回原序（冷启动与纯启发式 bit 级一致）（P9 已从 `tools/` 迁出） |
| `scripts/qd_bench.py` | 能力级跑分（C） | coverage/grounding/claims/structure/human 五维确定性打分 |

---

## 3 逻辑结构

### 3.1 执行核：mimoagent

**事实（读安装包源码得出）**：

| 位置 | 行为 |
|---|---|
| `agents/default.py:102` | `self._tool_definitions = registry.get_function_definitions()` —— **init 算一次** |
| `agents/default.py:197` | `get_model_query_kwargs()` 每轮返回**同一份** + `tool_choice="auto"` |
| `agents/base.py:255` | `model.query(messages, **kwargs)` ⇒ tools 进请求体，**每轮重发** |
| `agents/default.py:189` | `get_tool_context()` 返回 `{"env","model","agent":self}` ⇒ `update_plan` 能把计划写回 agent |

- **框架不做任何工具筛选/预选/检索**，选谁完全交给模型。
- 包内无 tool search / 按需激活 / 延迟加载（我们自己在 `tools/tool_discovery.py` 补的）。
- **我们能做分层的关键**：override `get_model_query_kwargs` 改成每轮现算。

**继承链（实测，安装版 `mimoagent 0.1.0`）**：`BaseAgent → DefaultAgent → MimocodeAgent → QDAgent`。

- `BaseAgent`：循环骨架；`run() → (status, message)`；状态 `Idle / LimitsExceeded / ModelQueryError / InfraError`；**空回复也抛 `LimitsExceeded("Empty assistant response")`**；`self.messages` 跨 `run()` 复用（多轮）。
- `DefaultAgent`：**并行工具调用**（`tool_parallel_workers=8`）；**observation 中截断**（`max_observation_length`，`truncate_middle`）；`wrap_up_hint`（上下文预算催收）；`ActionInterceptor` 预派发钩子。
- `MimocodeAgent`（**本项目实际基类**）：MiMo-Code lowercase 目录（`bash/read/write/edit/grep/glob/task` + 可选 `actor`/`compact`）；`task` = 子代理（`step_limit=500`，登记进父 agent 的 `subagents`）；`actor` = 并行子代理；`compact` = **模型自触发压缩** + `<context_usage>` 页脚（上游默认窗口 **1,000,000**）；`AntiHackGuard` 以 interceptor 形态挂载（上游默认关）；`_parse_tool_call` 做**入参 schema 硬校验**；`step()` 检测 **stray `<tool_call>`** 转 `FormatError` 续跑。
- 框架其余：`agents/factory.py`、`models/`（chat / anthropic / responses 三原生协议 + `TokenStats`）、`environments/`、dataset / grader / rollout（`batch.py` / `ray_batch.py`）。

**框架给了、本项目用没用/改没改口径的原语**：

| 框架原语 | 本项目处置 | 依据 |
|---|---|---|
| `task` 子代理 / `actor` 并行子代理 | `task` 进必注入；`actor` 默认降级为按需 | `qd_agent.py` |
| `compact` + `<context_usage>` | 沿用；并把窗口从上游默认 **1M** 改回**真实窗口** | `qd_agent.py` |
| `wrap_up_hint` | **关**（避免与 `<context_usage>` 双重催收） | `qd_agent.py` |
| `AntiHackGuard` | **显式开启**（上游默认关） | `qd_agent.py` |
| `compaction_summary_prompt` | 换成金融域压缩纪律 `_QD_COMPACT_NOTES` | `qd_agent.py` |
| `max_observation_length` | 继承 Mimocode 的 `0`；项目另建 `tools/pagination.py` + `QD_MAX_OBSERVATION_CHARS` | `MimocodeAgentConfig` |
| `execute_action` | 项目**覆写**（探针 + 分层 fail-open） | `qd_agent.py` |
| dataset / grader / rollout | **未用**；评测走自建 `scripts/qd_bench.py` 三尺 | §3.13 |

⚠️ 因此旧口径「只保留 mimo 单 ReAct 循环 + 一个 `update_plan`」**低估了框架**：子代理 / 压缩 / 预算感知 / 反作弊 / schema 校验都是**上游原语**，本项目是「继承 + 域增强」而非"从零搭循环"。不写清会被后人当成自研件重复造。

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
| **二级 域内** | `tools/finance` + `tools/knowledge` | 域内优先于能力层 |
| **三级 能力层** | `capabilities/` 准入函数 | 准入 **68** → 注册 **40** |

- 注册表总量 **93**（必注入 **8** / 按需 **85**，窄口径）；宽口径（叠加 mimo 原生）10-17 快照为 **101**（必注入 15 / 按需 86）。与附录 Z 早期快照（92 / 21 / 71）的差异见该表。10-19 的 89 → 95 为附录 AN 无记录恢复事件（2026-10-19 用户裁定：保留恢复、正式登记）；**10-21 的 95 → 96 为附录 AO 的用户补丁（新增 `get_price_stats`，有记录）；10-22 的 96 → 98 为 v52 统一发现口新增两个 common 工具（附录 AP2）；10-22 的 98 → 93 为旧 5 发现动词从 LLM 工具面摘除（附录 AP.5，实现保留为内部 API）**。
- **T2 起的默认降级**：`QD_ON_DEMAND_TOOLS` 默认 **8 个**（`actor,run_skill,task,edit,read,write,glob,grep`）——
  mimo 原生编码家族实测 30 次工具调用里 0 次被业务用到，白付 9,673 tok/轮（占必注入体积 77.5%）。
- **"域内优先"的三处落实**：① `build_catalog_grouped` 目录分两段、能力层垫底；
  ② lint **R0 能力层让位**；③ `apply_lint(capability_names=)` 排序垫底。

> ✅ **① 已于 2026-10-13（P14）修回**。此前它是**代码缺陷**（非设计问题）：
> `qd_preselect.py` 调 `build_catalog_grouped(defs, dom_names, [])` **第三参传空**，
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
QD_TOOL_CONNECT 覆盖（组级条目先经 preselect/tool_groups.expand_overrides 展开）
能力层总闸       QD_CAPABILITIES=0 ⇒ 整个 capability 域 disabled
resident 既有规则 extra_core / 非 FnToolAdapter / CORE_TOOL_DOMAINS ⇒ core
```

- **四态**：`resident`（常驻）/ `deferred`（注册但延迟暴露）/ `disabled`（不注册、
  **直调回退仍放行**，见 `execute_action` fail-open）/ `capability`（第四态，专指能力层）。
- **组注册表单一事实源**：`preselect/tool_groups.py` 的 data 组成员**从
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

### 3.3 外部 plan（规划层）：外置 plan + 确定性 lint

> ✅ **2026-11-30 对齐代码（工具面预选解耦 P1~P7 落地，方案与实施记录见《工具面预选解耦方案_20261128.md》§一~§十二）**：
> ① **工具名只住工具自己的文件**——各工具模块以 `PRESELECT_META` 自声明 domains/序位/指数治理标记，注册期收集（新增/改名工具不再碰中央大表）；
> ② **域三表/指数治理名单/首选序全部派生**（`domain_builder` 纯函数 + 装配单点 `preselect/__init__`，fail-open；`check_domain_dict` 结构性为空——"补出不存在的名字"在机制上不可能）；
> ③ **P6 技能依赖合同**：SKILL.md frontmatter `tools:` 加载期对注册表强校验（§3.4）；
> ④ **P7 拆分**：`tool_preselect` 1853 行 → 552 行策略轴 + 4 个按变更轴拆的模块 + `utils/text_match` 单源，兼容 re-export 面零变化（v9 行为基线逐键对拍即契约，基线已于 2026-11-30 刷新，对拍 0 差异）。

**为什么不是"让 LLM 裸选工具"**：裸选会让天气问题被塞 8 个股票工具、token +136%、净收益≈0。真根因是**预选输入被 prefetch 污染**（用了含历史个股记忆的增强文本）。

```
0 域特征闸门 has_domain_hint()   -- 纯字符串,成本≈0,不命中才跳预选
1 分级计算 cap/dom               -- ★ 必须在闸门之前算,否则兜底拿不到候选
2 目录预过滤 shrink_catalog()    -- QD_PRESELECT_CATALOG_MAX=24;缩的只是**呈现**,
                                   合法点名集仍是全量按需层(目录外的名字照样能激活)
3 build_skill_catalog()          -- ★ 技能目录,**排在工具目录之前**(方法论先行)
4 build_catalog_grouped()        -- 域内段 + 能力层段(后者已组面折叠)
5 LLM 产出 plan {goal, deliverables, domains, tools, skill}
     (★ 2026-11-28 P5 起 domains=数据域数组,只从注册域选,无关空数组;
       域识别通道一吃 plan.domains 声明、通道二由点名工具反推,缺省退化纯词面)
6 parse_plan() → 7 lint_selection()(不调 LLM)
     R0 能力层让位(域内已覆盖则裁)
     R1 域词典覆盖补位(加法,高置信)
     R4 零相关裁剪(减法)  R4b 整体作废
     ⚠ 有补位则不得作废
8 _merge_skill_declared()        -- ★ 技能声明工具补位(加法/只补按需层合法名/有上限)
9 apply_lint()  -- 先加法后减法,清空则保留原面
10 _finish_preselect()  -- 空手时用 fallback_domain_tools 兜底
```

**技能进预选层（2026-10-17）**：预选这一次 LLM 调用**同时**产出「技能 + 工具」。
技能段由 `build_skill_catalog` 从 `skills.list_skills()` 派生（名 + 场景 + **frontmatter
声明的工具**），经模板 `{skills}` 槽贴在工具目录标题行**行首**（空串时与改造前逐字一致
⇒ v9 基线零登记）。三条接线：

1. `skill` 字段（幻觉名丢弃、显式 `null` 尊重、字段缺失才正文扫描兜底）；
2. 选中技能的**声明工具加法补位**（run8 实证：auto-agent 步骤 1 要 `agent_get_kline`，
   改造前预选看不见技能正文 ⇒ 该步骤被静默跳过）；上限
   `QD_PRESELECT_SKILL_TOOLS_MAX=4`（8+4=12=`QD_MAX_ACTIVE_TOOLS` ⇒ 不触发 FIFO 顶掉模型点名），
   陈旧声明（注册表里没有）进 `skill_declared_unknown` + WARNING，**fail-loud 不静默**；
3. 补位进来的工具进 lint `protected_names`——R4 的判据是"plan 正文提到过它"，
   而提到它的是**技能正文**（模型没读到）⇒ 不护住就补了等于没补。

> ⚠️ **run 顺序已变（2026-10-17）**：预选（含技能选择）**前移到 `_prefetch` 之前**——
> 技能要当强提示传进 `_prefetch` 覆盖关键词 top-1（§3.4），晚了就没效果；
> `reset_run_activation()` 跟着前移（必须先于预选），`_run_inner` 经一次性标记
> `_preselect_prerun_done()` 跳过重跑（它内部的 reset 会**清掉**预选激活成果），
> service 的 `finally` 清标记防跨 run 残留。详见 §4.1。

**实测收益（重任务）**：`stock_screen` 153,960 tok / 6 步 → 43,318 / 2 步（**-72%**）；
`trade_confirm` 100,150 / 6 步 → 34,976 / 2 步（**-65%**）。

> ✅ **「已注入执行型技能时能否跳过预选」A/B 结论（2026-10-14，问题=现在买什么股）**：**不能跳**。
> buy2（正常预选）4 步 / 64,159 tok / 200.9s / 4 次调用 ← 最优；
> buy3（跳过**域**预选、保留能力层）7 步 / 133,726 tok / 313.2s / 9 次；
> buy4（整段跳过预选）10 步 / 238,960 tok / 286.5s / 15 次（3×`search_tools` + `list_skills` + `read_skill` 的工具发现抖动）。
> 预选这次 LLM 调用**必要**：它预先激活正确的域工具；跳过省下的 token 会以「工具发现抖动」加倍还回去。
> 真正的收益来自 §3.4 的技能注入 bug 修复，与「跳预选」无关；实验分支代码已回退（净保留 `_canonical_skill_name` 修复与 `get_fund_flow_daily` 主备翻转）。

**域兜底（不许落回裸工具面）**：`fallback_domain_tools(query, available, limit=4)`（纯词典、零 LLM）补核心子集 —— 「帮我看看大盘」→ market 补 4 个；「今天北京天气」「写个跑马灯」→ **0 个**（命中不了不硬塞）。

> ★ **外部 plan（规划层）落地（2026-12-05 rename-first 归位；设计思路源《设计临时思路.md》）**：
> **演变**：工具预选 → 外部规划器。那次 run 前的 LLM 调用主体是**规划**（goal/deliverables/phases），工具选择是副产品——名字从「预选」归位为「规划」（`plan_io.py` 头注；steps 结构命名 **phases = 分阶段执行合同**，编排器未建前合同名不冒「编排」之名）。`QD_TOOL_PRESELECT` 仍是总开关，预选机制未退役、演化为规划的一部分。
> **责权边界**：plan 层 = 「有 skill 选 skill，没有 skill 做出 skill」——产出 skill 正文 + 主 agent 要引用的 tools + 领域 + **多轮循环控制**；**不写执行手册、不替主 agent 拆步骤**。主 agent = 执行器，只认产出的 skill——skill 给什么做什么；一轮不行就多轮（plan 层每轮产出一份新 skill）。
> **三模式契约**（提示词 `prompts/task_plan.yaml`，先判模式再选）：**S**=技能目录里有正好匹配（只输出「技能+交付物」，不写工具清单/执行流程——技能本身就是方法）；**F**=近似参考+能力缺口（输出「参考技能+缺口+交付物」，本轮锻造新技能、下一轮按它交付，§3.4）；**G**=无匹配/只是沾边（生成动态 skill 正文，此时才写工具清单+执行流程）。**匹配判据**：「相关但不同任务」不算命中（选股任务选到持仓诊断技能 = 全盘失焦），宁可 G 现场生成也不硬凑。
> **多轮循环控制**：`qd_agent.step()` 落 `delivery_check` trace（续跑前后各一次，第二次 = 续跑后最终状态）→ `utils/delivery_coverage` 交付覆盖核对 → **Idle 成功但交付未覆盖 ⇒ 回炉**（plan 层出新 skill 补交付）；**非 Idle（失败/截断）⇒ 带摘要回炉重新规划**。第 2 轮起只传回炉摘要（上一轮结论/未覆盖），防整 task 逐轮重追加。
> **机器校验**：`plan_io.parse_plan` 容错解析 + `plan_mode` 缺省 S（存量口径）+ `reference_skills` 逐名对 registry 查真（全假降级 G，幻觉先例防线）。

### 3.4 技能系统

> 📌 **兼容性契约（对外承诺，变更需评审）**：**Tool 完全兼容 OpenAI Function Calling 标准**（JSON Schema 参数描述）；**Skill 完全兼容 Anthropic SKILL 标准**（`<目录>/SKILL.md` + frontmatter：仅 `name`/`description` 置顶，`version`/`tags`/`tools` 收进 `metadata`）。真源：`app/agent/skills/__init__.py` 头注；酿造提示词 `prompts/skill_brew.txt` + 修订模板 `chain/skill_brewer._REVISE_TEMPLATE`（须与 `skills_adapter._validate_frontmatter` 同口径）。

> ✅ **依赖合同已合同化（P6，2026-11-28）**：frontmatter `tools:` **加载期**逐名对 `ToolProvider` 注册表校验（懒 import，校验本身 fail-open）——幽灵名 ⇒ 技能 `available=False` + `unavailable_reason` + 启动期 ERROR（fail-loud），**unavailable 技能不进模型目录**（等价降级：预选/酿造/评估零回归，`list_skills` 透出 available 供盘点）。另有 `lint_body_tool_refs` 对正文↔声明双向告警（只对注册表在册名报）。存量修复：auto-agent 的 `daily_live`/`get_dividend` 幽灵名已除名。**判死名不再靠人工纪律**（旧坑见 §7.2「声明 ≠ 存在」）。

| 环节 | 机制 |
|---|---|
| **选技能** | ✅ **2026-10-17 改为 LLM 语义选择**：预选器从技能目录里点名（`plan.skill`）⇒ 该名经 `skill_hint` **覆盖** `_rank_skills` 的关键词 top-1，且**绕过** `_SKILL_INJECT_MIN`（该阈值防的是**弱关键词**误注大正文，显式点名不属于它要防的情形）。非法/幻觉名 ⇒ 丢弃回落关键词（fail-open，不猜不静默）。`_rank_skills`（词典分 + 范围信号 + 意图信号 + `_FINANCE_GATE`）**降级为 fallback** 保留，未删 |
| **注入** | 渐进式（2026-10-20 起）：`_skill_block` = **使用场景（首个 `##` 段）** + `[技能大纲]`（小节清单）+ `[按需读取]` 路标；**不再盲截正文**。小技能（≤2200）仍全文。**执行型技能不注正文**：命中 `EXECUTABLE_SKILLS` 时改注**分发卡片** `_dispatch_card()`（≤600 字符门禁） |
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

**判定两阶段**：阶段 A 代码算数（取真实 K 线）；阶段 B LLM judge（默认关，`QD_CLAIM_JUDGE` 开）。

### 3.6 澄清优先（`resolvers/`）

`resolvers/bridge.py` 挂在 `_run_sync` 取数**之前**：`clarify_question` 非空 ⇒ **直接反问、不进执行**
（`QD_RESOLVER=0` 关整套；`QD_RESOLVER_CLARIFY=0` 退化为"只解析不阻断"）。解析出的标的/领域注入上下文，并供技能选择使用。

⚠️ 副作用需接受：非交易日问「今天买什么股票好」会被反问。

### 3.7 grounding gate

结论中的数字必须能在本轮工具输出（`_observation_corpus()`）里溯源；无法溯源的数字改写为"未获取"并说明缺失口径。
重试给**独立步数预算**（否则主轮耗尽后重试瞬死）。仍不过 → `status="grounding_failed"`。

### 3.8 计划质量轻校验（`_plan_lint`）

`update_plan` 的清单若收尾时仍留 `in_progress`/`pending`，通常是跑偏/被截断的信号。
`_plan_lint()` 在 run 收尾落 `plan_lint` trace 事件 + warning，**只告警不拦截**。
`current_plan` 是 **per-run** 的（与步数同生命周期，run 开头归 `None`）。
⚠️ **落点（2026-10-15 拆分后）**：`qd_aftercare.py::AftercareMixin._plan_lint`；`qd_agent.py` 只保留 run 主干与 `execute_action`（§2.3）。

### 3.9 观测计数器（只观测，不改行为）

| 模块 | 观测 | 阈值（写死在 docstring） |
|---|---|---|
| `preselect/preselect_stats.py` | 空域占比 | >2% 补域词典 → >5% 放宽 GATE → >10% 查 prompt/模型（P9 已从 `tools/` 迁出） |
| `chain/judge_stats.py` | judge vs 规则锚点分歧率 | <10% 且样本>100 ⇒ 永远别开；>20% ⇒ 建人工校准集 |

设计约束：只观测，不自动改判定行为；原因标签走 `_empty_route()` **稳定归类**（gate/no_pick/lint_void/call_error/unknown），不许存 `reason` 原文（改文案会断统计）；空域日志 keyword **`preselect-empty-face`**。

⚠️ 计数器是**进程内**的，重启归零（D-8）。

### 3.10 其余组件

| 组件 | 说明 |
|---|---|
| RAG (`rag/`) | BGE reranker + pgvector + PostgresFTS + 历史检索 |
| Memory (`memory/`) | 跨会话记忆（`remember`/`recall` 工具化） |
| LLM | **单文件 `app/agent/llm.py`（301 行，本包内）** —— **agent 链路的出口唯一**，对外给 `complete` / `acomplete` / `resolve_provider` / `LLMResponse` / `clear_model_cache`，底层是 `mimoagent.models.get_model`。<br>⚠️ **位置 2026-10-13 变过两次**：旧自建 `llm/` 子包（P2 删，7 个文件含 `LLMFactory` + `QDSkillAdapter`）→ `app.agentcore.llm`（P2~P15）→ **P15 迁回本包**。<br>⚠️ `QDSkillAdapter` **仍在**，但住在 `skills_adapter.py`（不在 `llm.py`）；`LLMFactory` 已随旧包消失，不要照旧文档找它。<br>★ **与 `app/services/llm.py` 的关系（2026-10-13 用户裁定：两套并存，各自用自己的，不合并）**：本文件管 agent 链路（`chain/`×3、`skills/base`、`capabilities/func_overlap`、`cli`、`market_cn/auto/chat_why`）；`app/services/llm.py`（723 行，`LLMService`，requests 直连）管旧分析/指标/策略链路（`routes/indicator`×2、`routes/settings`、`routes/strategy`、`services/experiment/runner`、`services/fast_analysis`×2、`services/polymarket_*`×2）。两者**不互调**：services 那套独有 JSON mode / 模型名归一化 / Gemini 原生协议 / fallback 链；本套独有 mimo tenacity 重试 / reasoning_signature 保链 / Model 缓存。**要复用对方能力须做能力平移，不要直接换出口**（换出口即回退自建轮子，属降智） |
| Capabilities (`capabilities/`) | 三级能力层，`admission.json` 准入 |
| Cron (`cron/`) | ⚠️ 被**旧系统**反向依赖（D-2） |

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

### 3.12 工具预选共现权重（`preselect/preselect_cooc.py`）

预选底座仍是启发式（token 倒排 + 域词典），此层给它加**可学习的排序权重**：

1. `preselect_stats.record_task_calls` 落盘「任务 → 实际调用工具」对（env `QD_PRESELECT_PAIRS_FILE`）；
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
  │       └ 产出 plan{goal, deliverables, tools, skill};skill 作 skill_hint 交给下一步
  ├── _prefetch(resolve_info, skill_hint) → (text, report):记忆/RAG/技能渐进式注入,report 落 trace
  │       └ skill_hint 覆盖关键词 top-1(非法名回落),执行型卡片点名的工具进 skill_force_tools
  ▼
QDAgent._run_inner()
  ├── _steps_taken = 0 / current_plan = None     (per-run,不跨请求累积)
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
| `auto_evaluate` | daily | 纯 T+N 评估：`evaluate_pending()`（写 `qd_agent_traces`）→ `resolve_due_claims(limit=200)` → `weight_feed.feed()` |
| `stat_mining` | daily | ②统计层切片挖掘（只读，§5.4） |
| `v5_collection` | daily | v5 盘后采集（情境帧 D1/D2，不可重建） |
| `skill_brew` | daily | 技能酿造（`skill_brewer.brew_skills`） |
| `plan_cooc` | weekly（ISO 周幂等 + DOW 门控） | 共现权重 `build_and_save_weights` |

各 job **独立 try（fail-soft，失败互不影响）**；`auto_evaluate` 失败仍 raise 回外层 except（保持 worker 健康计失败语义）。周幂等键记 `traces/maintenance_state.json`（比「today==周五」抗停摆；整周漏跑下周从全量历史重算，无实质损失）。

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
  → prefetch(记忆/RAG/技能/金例) → 预选(plan+lint+history_hint) → 激活工具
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
| **horizon 主口径** | **T+1 为主**（2026-12-07 用户拍板）；T+3 待真实 ck 样本成熟再评估 | T+3 需 3 个交易日，近期带真实 ck 的已判 outcome 全是 T+1 |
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

能力层（三级）供给链：
  capabilities/scanner 全仓扫公开函数（SCAN_TARGETS 显式列 auto 的 hub/store/registry）
    → admission.json 人工准入（68 项；auto 只放行只读函数）
    → loader 导入 + 写操作前缀二次硬拒 + 60s 超时 + >8000 字符落 tmp/capability_output/
    → 注册为 CAPABILITY_DOMAIN（planner 不可选域，只走按需激活）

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

实现落点见同目录 `backtest_bridge_plan.md`（TDD 先行）。代码落点：`app/agent/chain/backtest_bridge.py` ＋ `app/agent/tools/finance/auto_bt_tools.py`（**不**塞进现有 `backtest_tools.py`）＋ `skills/auto-backtest/` ＋ overlay 三行钩子 ＋ 守卫（桥不 import auto 写者、不碰四张表、作业目录不得位于 `strategies/`）。

> **施工回填（2026-10-15，双泳道已建成；署名：Trae agent / backtest_bridge_plan·Task 9 批次F）**：
> 上面的设计与缺口分析已全部落地（9 任务，批次A-E；施工中的计划修订 v2-v6 见 `backtest_bridge_plan.md` 文末；改进 A~N 逐条锚点见 `backtest_bridge_plan.md` §0）。设计者只需知道以下**与计划初稿不同的终态结构与不变量**：
> 1. **overlay 三钩子**（批次A）：`strategies/__init__.py` 的 `_resolve_yaml_path`（`_yaml_doc` 的路径解析统一走它）与 `_import_overlay_modules`（`autodiscover` 尾部，模块名 `qd_overlay_<stem>` 防撞 sys.modules；AST 静态预检 key 必须 `agentbt_` 前缀——不 exec 就能拒；exec 失败 `sys.modules.pop` 清残留，防"命中即永不重试"）；`evaluate.py::_overlay_yaml_path`（core 不反向 import strategies，自带薄实现——刻意的双份路径逻辑，非漂移）。
> 2. **桥核心 v4 修正**：existing 载体 key 单一事实源 = `carrier["key"]`（`strategy_key` 参数仅作回退，`carrier.get("key") or strategy_key`）；proposal 形状校验前移 Phase1（畸形入参不落任何盘）；`_assert_guards` 上移 **mkdir 前**（写域白名单先于任何写盘）；作业目录包含判断以 `os.sep` 锚定（`strategies_backup` 类兄弟目录不误拒）；`backtest_cli._build_report` 补 `meta` 纯字段透传（`report["meta"]` 回读 git_sha/effective_params 契约闭环）；`_manifest_is_stale` 判死超期 running（崩溃残留不锁桥）；posix `start_new_session` 杀树不误伤桥自己；scope=codes 空 codes 直接拒绝（堵 MAX_CODES 静默绕过）。
> 3. **载体规整单源**（批次C，v5 根修）：`backtest_bridge.parse_carrier` 是工具面/技能面共用的唯一入口——分发、days 归一、形状校验只此一份，技能 `run.py` 不再有降级副本（半③档不再静默路由成 existing）。失败形态统一 finance 域约定**裸 `{"error": ...}`**（`_fn_adapter._to_output` 单键判据才置 success=False；双键 `{"ok","error"}` 会把失败误标成功）。
> 4. **源码守卫单源**（批次D）：`tests/_ast_guard.py::_ast_violations(source, *, import_prefixes, call_names, package)`——import 前缀边界匹配 + 调用名（Attribute/Name）断言 + 相对 import 按 package 解析（解析不了 = fail-closed）；三静态 import 形态全闭环。svc CLI 守卫 3 个全部 AST 级（docstring 解释权恢复，改进 N 兑现）。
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
| **管线函数被注册成工具** | ✅ **已由 P10 根治（2026-10-13）**：非工具模块统一改 `_` 前缀（`_base` / `_provider` / `_em_utils` …），扫描器对 `startswith("_")` 天然跳过 ⇒ 目录名即契约。**不再需要任何名单**。⚠️ **旧文档让你"补 `_NOT_TOOLS`"（见 D-3 / O-11 / 附录 F D-6）—— 那是 P10 之前的方案，别照着做，加了等于回退**。新模块不是工具就直接改下划线前缀 |
| **模块导入失败 = 静默降级** | 只 warning 没人看 ⇒ 落 `_TOOL_MODULE_IMPORT_FAILURES`，由 smoke test_30 断言为空 |
| **聚合摘除 key 要抹顶层前缀** | `_SUPERSEDED_BY_MERGE` 的 key 用「子目录.模块名:函数名」，否则长名/短名周期命中不一致 |
| **★ 工具描述就是给 LLM 的契约** | docstring 首行承诺了实现不返回的字段 = 教模型承诺拿不到的数据（2026-10-17 实锤两例：`get_realtime_quote` 承诺换手率/量比/PE/PB/总市值、`get_order_book` 承诺换手率/PE/市值，返回里都没有）。**改实现必须同步描述**；撤承诺要**同时给出路**（该口径去哪个工具取），否则模型只能写"未获取"。守卫对着 `func_to_openai_schema(...)["function"]["description"]` 验 |
| **★ 声明 ≠ 存在：frontmatter 的 `tools:` 要对着"可调全集"核** | 技能声明的是 **agent 工具**；执行型技能的 `run.py` 导出函数（`why_strategy` 等）**不在注册表里**，声明它们等于制造幻觉。判"死名"要用**三来源并集**（agent 注册表 ∪ `ToolProvider.list_tools()` ∪ `capabilities.load_admitted()`）——⚠️ 单用注册表会因能力层挂载时序**单跑绿全量红**。✅ **2026-11-28 P6 已合同化**：加载期逐名强校验 + 正文 lint（§3.4），幽灵名技能直接 unavailable，不再依赖人工核对 |
| **★ 读上游内部契约会静默失效（F15）** | `getattr(model, "token_stats", None)` / `hasattr(agent, "_do_compact")` 这类访问，上游改名**不报错、只拿默认值** ⇒ cached 落库恒 NULL（F10）、轮界压缩静默不触发（F12），**无人知**。全部改走 `upstream_compat.py`（唯一入口，探测+记痕+问责）；守卫 `test_v36` 用 AST 禁生产码（`app/agent` 除 `scripts/`）出现这 5 个字段名的读取/导入。结构性 import（`MimocodeAgent` 等）会响亮 ImportError，**不在收口范围** |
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
| **`QD_PRESELECT_CATALOG_MAX`** | 24 | 预选**目录呈现**上限（`shrink_catalog`）。⚠️ 只缩"LLM 能看到什么"，**合法点名集仍是全量按需层**——目录外的名字从正文捞到照样能激活 |
| **`QD_PRESELECT_CAP_FOLD`** | 1 | 能力层目录**组面折叠**（代表 6 名 + 检索指针）；0 = 回退全列 |
| **`QD_PRESELECT_SKILL`** | 1 | 技能目录是否进预选。0 ⇒ 无技能段、无 `skill` 字段、无声明补位 ⇒ 与 2026-10-17 前逐位一致 |
| **`QD_PRESELECT_SKILL_TOOLS_MAX`** | 4 | 技能声明工具的补位上限（`8+4=12` 与激活上限对齐 ⇒ 不触发 FIFO 顶掉模型点名） |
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
| `QD_PROVIDER_MAP` / `QD_CODE_VERSION` | - / unknown | 供应商映射 / 版本标识 |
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
| 全量 `tests/` | ✅ **1627 passed / 4 skipped / 0 failed**（**2026-10-22 实测**，`pytest tests/ -q`；pytest.ini 已钉 `testpaths = tests`，裸 `pytest` 不会再递归进 `del/` 归档）。口径演变：716（2026-10-14 O-11）→ 1000+（2026-10-16 O1/O2）→ 1021（T7 接线 +21）→ 1045（skill 进预选 +16、契约修复 +8）→ 1102（批3 第一轮 F9/F10/F12/F13/F14/F17）→ 1135（批 4a/4b）→ 1169（批 4c F15/F16 +32、4c 收红 +2）→ 1184（批 4d F26 +15）→ 1241（批 4e：F18 qd_smoke 壳 44 + F19 qd_bench CLI 13）→ 1255（批 4f F21 blackbox 对照臂 +14）→ 1274（F22 A 口径对照 T1–T8 +19，见附录 AH）→ **1301**（EvalWorker 停摆自愈 B+C +27，见附录 AJ）→ **1374**（skill 阶段 3 Top-K，见附录 AK）→ **1408**（skill 阶段 4 反馈事件链，见附录 AL）→ **1423**（skill 阶段 5 软重排，见附录 AM）→ **1627**（v52 统一发现口 + 死代码清理/冗余收敛 + format_utils 移出同期增量，见附录 AP/AP.4）→ **1628**（旧 5 发现动词摘除后的守卫更新，见附录 AP.5）→ **1628**（工具三模块合并：执行层动词归并 + 旧 5 发现动词收拢为内部接口，见附录 AP.7；数字不变，结构收敛）→ **1627**（零名单改造：`test_v6_tools_base_split` 的 re-export 参数化用例移除 `_SUPERSEDED_BY_MERGE`，−1；见附录 AP.8） |
| 工具面 | 注册表 **93**（窄口径：工具 **53** + 能力层 **40**；宽口径叠加 mimo 原生为 10-17 快照 **101**）；必注入 **8** / 按需 **85**。⚠️ 10-19 的 89 → 95 为附录 AN 无记录恢复事件（2026-10-19 用户裁定：保留恢复、正式登记）；**10-21 的 95 → 96 为附录 AO 用户补丁（新增 `get_price_stats`，有记录）；10-22 的 96 → 98 为 v52 统一发现口新增两个 common 工具（附录 AP2）；10-22 的 98 → 93 为旧 5 发现动词摘除（附录 AP.5）；10-22 的 AP.8 零名单改造不改数字（18 个旧工具函数 `_` 前缀私有化，本就不在注册表）** |
| 技能 | **7** 个目录，其中可执行 **3** 个（`market-screener`/`strategy-debug`/`auto-backtest`） |
| `formatters/` | 不在生产包内（已归档 `del/agent_formatters_20261001/`） |
| **解耦包验收（2026-11-30）** | P1~P7 落地核验：验收批 **105 passed**（基线 78 + 新增 27），失败/ERROR 清单与改造前逐字一致（全为 `mimoagent`/`apscheduler`/`psycopg2`/`lightgbm` 缺失的环境存量）；派生表实测 16 域候选全 ⊆ 注册表、`check_domain_dict` 空；p9 行为基线已 `--save` 刷新（对拍 **0 差异**；裸对拍曾有 27 处差异 = 18 messages 前缀豁免 + 9 `parse_plan.*.domains` 登记，零超范围漂移）。⚠️ 本机 dev 环境缺上述模块 ⇒ 全量套件 13 文件收集 ERROR + 188 failed 均为环境类，非回归；market-screener 技能相关失败属 entry_check 独立工作线（用户裁定不在解耦线评估） |

⚠️ smoke 输出里的 Traceback 多来自 `chain/store.py save_tree` 在无 `DATABASE_URL` 时的 fail-open ERROR（smoke 不加载 `.env`）—— 已知、非故障，别误判。

**跑法**：`cd backend_api_python && python app/agent/scripts/qd_smoke.py`（**不要用 `-m`**，原因见 §7.1）。
**全量 pytest**：`python -m pytest -q --ignore=del`。⚠️ ① 不加 `--ignore=del` 会收集归档目录并因
`app.agentcore` 已退役而 collection error（`Interrupted`，易误判"全崩"）；② **跑全量期间不要改源文件**
——`inspect.getsource` 类守卫会读到半新半旧的文件而假红（2026-10-17 实踩：单跑绿、全量红）。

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
p_base  = 冻结基线模型的概率（不用经验）        # app/watchlist/predict.predict_next_day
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
    "prompt_sha": "...",                     // 与 utils.tracing._repro_meta 同一口径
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

`p_base` 来自 `app/watchlist/predict.py::predict_next_day` —— 手写 logistic，系数由离线脚本拟合后冻结（样本 3200、AUC 0.6126、`SCORE_VERSION=3`）。

三个理由：
1. **确定性**：同一输入永远同一输出 ⇒ `p_base` 可以事后补算，`Δp` 可复现；
2. **零成本**：不消耗 token，天然对照臂成立；
3. **不与经验互喂**：它读不到 `qd_agent_weights` ⇒ 两腿独立性天然成立。

> **红线 R2：`p_base` 路径禁止接入任何来自 `qd_agent_weights` / `exp_*` 的信号。**
> 若有人把 `qd_agent_weights` 接进 `pred_weights.json`，基线就不再独立，`Δp` 会退化成自证。
> 守卫：静态扫描断言 `app/watchlist/` 不得 import `app.agent.chain`。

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
| P1-4 `prompt_sha` | ✅ 已落地 | `tests/test_v5_prompt_sha.py`；`utils/tracing._repro_meta` 同口径 |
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

# 附录

## 附录 A：改进路线 A~M 收口记录

> 来源：`agent差距与改进路线.md`（2026-10-02 立档 · 2026-10-11 收口），原件已移入 `del/agent_roadmap_20261011/`。
> 状态：✅ 完成 · 🟨 部分落地/待验 · ⬜ 未做 · 🔒 裁定不做。

| # | 项 | 状态 | 一句话收口 |
|---|---|---|---|
| A | 规划质量无代码强保证 | ✅ | `_plan_lint` 轻校验 + prompt 规划 5 题 |
| B | 执行型技能子 agent 分发通道 | 🟨 | 机制全齐；成本比 0.889 未达标（D-18） |
| C | 能力级评测体系 | 🟨 | 标尺已立并首跑 71.7；真实样本与双人标注未铺开 |
| D | 会话上下文跨进程持久化 | 🔒 | 裁定不做、转观察（附录 B.1） |
| E | Few-shot 金例注入 | 🟨 | 链路通，首轮 +2.4；embedder 已接线 |
| F | 参数精调 | ⬜ | 5 参数无扫描 |
| G | 胜率反哺 → 排序权重 | ✅ | 乘子化 + smoke 五断言，冷启动 bit 级一致 |
| H | 成本/时延 SLO | 🟨 | token/工具/累计步数三线已接线；**日配额仍未接线** |
| I | 超大技能 TL;DR 头部 | 🟨 | market-screener 有、strategy-debug 部分、auto-* 四个未写 |
| J | 发布工程收尾 | ✅ | `--with-env` 落地；入库两项裁定不做 |
| K | 工具预选可学习 | 🟨 | 机制落地、冷启动一致；真实召回 ≥95% 待跑批 |
| L | 备选路线 B（MiMo-Code 大脑） | 🟨 | 存档未采纳，重启条件见附录 B.3 |
| M | 多轮递进会话闭环结构化 | ⬜ | 方案已定（三件）未施工 |

**C 能力评测**：`qd_bench` 25 题五类各 5；打分 coverage 30 / grounding 25 / claims 20 / structure 15 / human 10，全确定性机检。首跑 **71.7**（分类均分：个股 81.5 / 选股 66.8 / 复盘 48.6 / 交易 81.6 / 问答 81.7；强弱答案区分度 Δ72.5）。
遗留：seed 种子题需用 `import-traces` 换成 20~50 条真实任务；两人各标一轮验 agreement ≥80%。

**B 分发 A/B**：首跑 dispatch 163,980 tok / 7 步 / 314.6s / q86.7 vs inline 184,557 / 7 / 231.1s / 86.2 ⇒ **成本比 0.8885 ✗（验收 ≤0.40）· 质量Δ +0.5 ✓**。根因：`run_skill` 返回空结果（盘后无候选）→ 模型回退主对话硬跑。空结果纪律已接线，**待重跑验成本比**。

**验收数据索引**（`app/agent/` 下）：`scripts/prompt_eval/round{1,2,3}.json`、`bench_20261010_real_first.json`、`bench/dispatch_ab/dispatch_ab_20261010_210328.json`、`scripts/bench/preds_E_*.jsonl`。
项目根 `del/`：`tools_returns_contract_20261010/`、`agent_formatters_20261001/`、`agent_roadmap_20261011/`。

---

## 附录 B：关键裁定记录（忘掉会返工）

### B.1 D 裁定（2026-10-10）：会话上下文不做裸跨进程恢复

原方案（messages 全量快照落 PG、重启恢复）**暂不做**，转观察。理由两条：

1. **污染闭环问责**：恢复旧消息会突破证据边界 —— `_observation_corpus()` 从 `self.messages` 收 grounding 语料 ⇒ 旧轮工具输出里的**过期数字**把"本轮没取到的数"洗成可溯源 → 陈旧结论过溯源门 → `record_decision` 抽出被污染的 claim → T+N 判定归因进 `weight_feed` EMA ⇒ **闭环学到"用旧数据也能对"的伪规律**；
2. **需求已被受控通道覆盖**：完整问答三处落存储（`qd_agent_messages`、`qd_agent_traces`、chain intake）—— **问责链数据零损失**；跨进程连续性已有受控通道（PostgresMemory 记忆近史：`_relevance≥2` 闸门 + 200 字/行截断 + 6 条上限）。

- **观察指标**：真实端点上因进程重启 / 多 worker 路由导致的会话断片次数、用户重问率。
- **若到做那一天（预案）**：只做最小受控续承 —— 恢复"指代指针"，走记忆近史同款闸门注入，且代码层硬隔离（恢复块不进 `_observation_corpus`、不参与 claims 提取）。

### B.2 J 裁定（2026-10-11）：本地即运行，不做 git 入库

代码源起远程服务器，现为**本地运行模式**：本地工作副本即唯一事实源，agent 工作流**不含任何 git 指令**。

- 推论：入库两项（admission.json / del 归档）**不做**；"干净 clone + 无 PG → smoke 全绿"由 `--with-env` skip 机制天然满足。
- ⚠️ 已知副作用：`del/tools_returns_contract_20261010` 与 `del/agent_formatters_20261001` **当前磁盘上都不存在** ⇒ 文档中「已归档、可回滚」的承诺**当前失效**（活路径 `.py` 源文件干净，防回流意图仍满足）。

### B.3 L 存档：MiMo-Code 大脑（备选路线 B）

已评估**未采纳**（路线 A = white-box）：MiMo-Code 本体有持久记忆 / 上下文重建 / dream，但金融工具需 MCP 化、行为偏软件工程。

> 澄清两条 MiMo-Code 通道：① **native** `MimocodeAgent` —— **已是本届执行核基类**（§3.1）；② **blackbox** `agents/blackbox/mimocode.py`（容器里驱动真 MiMo-Code CLI）—— **这才是路线 B 的集成路径**。

- **重启条件**：出现"长程编码类子代理"需求（策略代码生成 / 回测工程化），或路线 A 的规划/记忆短板（A/D）修完仍不达标。

### B.4 分发/加载两层分工（2026-10-10）

知识型技能 → 注方法论正文（渐进式加载）；执行型技能 → 注**分发卡片**（`run_skill` 派活）。两层正交不冗余；执行型注正文 = 真冗余 + 行为风险。

### B.5 两腿分离（v4 §19.3，v3 沿用）

**量化臂与经验臂对比而非加权平均** —— 反向案例是最有价值的资产，平均掉等于扔掉。参数不共享、不互相调参、两账本不互写。
`p_final = p_base + Δlogit` 是**在 Δlogit 层相加的合成**，不是融合（§11.4）。

---

## 附录 C：口径统一记（`label_spec` ls2）

> 2026-10-13 完成。记录一次**原判断被推翻**的经过，防止后人改回去。

**原判断（错）**：「`evaluator._TIMEFRAME_DAYS`（1M=22，自然月口径）与新增 `HOLD_LABELS`（1M=20，交易日口径）语义不同，**故意并存**，强行统一会静默改掉旧链路判据。」

**推翻它的三条证据**：

1. **消费端按交易日解释**：`_maturity_days` 的 docstring 原文「hold_days 按交易日计（_TIMEFRAME_DAYS）」，且 `_get_actual_return` 用 `base_idx + hold_days` 偏移的是 **K 线根数**，不是日历日；
2. **22×12 = 264 > `1Y`=252**，自身不自洽；
3. **影响面实测为零**：`qd_agent_traces` 根节点 **1256 条 timeframe 全空**（恒走默认 3）⇒ 22/66/252 从未被消费（死值）；`qd_agent_claims` 128 条中 `1M` 仅 3 条，且 `status=pending`、`due_date` 未到期、`resolution=0` ⇒ **无需重算**。

**统一结果**：`chain/label_spec.py` 一张 `HOLDS` 表，单位恒为**交易日**：

```python
HOLDS = {"T+1":1, "T+3":3, "T+5":5, "1W":5, "2W":10,
         "1M":21, "3M":63, "1Y":252, "n/a":0}
```

- 反查表 `HOLD_LABELS` 用**先到先得**（不是后覆盖）：`T+5` 与 `1W` 同为 5 天，用 `{v:k for k,v in HOLDS.items()}` 会被 `1W` 覆盖 ⇒ `hold_label(5)` 静默变 `"1W"`。
- `hold_days()` 严格（未知返回 `None`）；`resolve_hold_days()` 宽松（**全项目唯一的兜底处**）。
- 旧名 `CLAIM_HOLDS` / `TRACE_HOLDS` / `CLAIM_LABELS` / `TRACE_HOLD_DEFAULT` 及对应函数**全部删除、不留别名**（留别名 = 给分裂留复活入口）。
- 防复活守卫 3 条（`tests/test_v5_label_spec.py`）：真源唯一性、长周期自洽（`1M×12==1Y`、`3M×4==1Y`、`2W==2×1W`）、`chain/*.py` 不得**定义**旧名（允许注释提及溯源）。
- 变异检验 **8/8 全被抓到**；回归 v5 单测 120 passed / 1 skipped、全量 511 passed / 4 skipped、`compileall` rc=0 —— 零回归。
- `bar_freq()` 读 `QD_BAR_FREQ`（默认 `1d`），为分钟线预留但**暂不开库**（§10.5 / 边界第 8 条）。

---

## 附录 D：缺陷与缺口总表

### D.1 执行系统缺陷（D-1~D-21）

| # | 问题 | 影响 | 现状 |
|---|---|---|---|
| **D-1** | 因子层未闭环：`get_factor_weights` 恒返回空 | 权重闭环只到 domain | 🟨 **2026-10-14 复核（审计 A-05）拆成两种截然不同的情况，别再一刀切**：① **样本层**：`qd_agent_weights WHERE layer='factor'` **实测 0 行**（`tmp/probe_factor_weights_20261014.py`）⇒ 两个消费方当前都走回退常量，这层随样本自愈，**getter 实现是对的**（不是"恒空的实现问题"）。② **键名层**：`technical_analysis` **键自洽**（产出的 factors 名 = 趋势/指标/量价/形态/筹码/流通盘，与自己的权重键同名）⇒ 攒够样本自动命中；`bull_bear_research` **2026-10-14 已对齐**（外层 factors 名改为 ma/macd/rsi/boll/kdj，与 `_BB_DEFAULT_WEIGHTS` 键**同名**，多空论据仍保留在 output_data.bull_case/bear_case）⇒ **键名层已闭环**，只剩样本层 0 行随样本自愈。已落：两侧代码注释改准确 + 守卫 `tests/test_v9_factor_weight_keys_20261014.py`（TA 键双向对称断言 / BB 五维键双向对称断言 / store 逐处查 layer='factor'，变异 4/4 有 bite）；BB 旧 `xfail(strict=True)` 台账已于对齐当日转为**真实断言**（XPASS 风险消除） |
| **D-2** | `cron/` 被**旧系统**反向依赖 | 删旧系统会断掉定时任务 | ✅ **已收口（2026-10-14，O-11）**：复核结论是**方向本身不是缺陷，是契约没被记录**。外部 → `app.agent.cron` 正是"方案代码只在 app/agent"的预期形态（agent 是能力提供方）；风险只在**反向**（cron → `app.routes`/`app.services`）会与消费方成环。已做三件事：① `app/agent/cron/__init__.py` 写明对外能力出口契约（三个消费方 `app/__init__.py`(启动) / `app/routes/cron.py` / `app/routes/health.py` + 迁移指引 + 已知历史包袱：routes 借用 `_execute_prompt_job`/`_execute_function_job` 两个私有名）；② 守卫 `tests/test_v6_cron_boundary.py`（导出名 8 个 / cron 不得反向 import Web·服务层 / 全 agent 不得 import `app.routes` / 契约注释不得删），**相对 import 按包解析**已覆盖（变异 5/5 有 bite）；③ 例外已登记：`tools/finance/*` 依赖 `app.services.*`（筹码唯一内核在服务层）是"不造轮子"的既定产物，故"禁 services"**只作用于 cron 子包** |
| **D-3** | ~~`preselect_stats.py` `_NOT_TOOLS` 只登记 2 个新名~~ | ✅ **已由 P10 根治（2026-10-13）**：非工具模块统一改 `_` 前缀，扫描器对 `startswith("_")` 天然跳过 ⇒ 名单方案（含 `_NOT_TOOLS`/`_SKIP_FILES`/`_ENTRY_NAME_DENY` 三套）整体删除，管线函数根本不会被扫进注册表。**不要再按本条去"补名单"** | ✅ 已解决 |
| **D-4** | 会话上下文不跨进程持久化 | 重启即失忆 | 🔒 **裁定不做**（附录 B.1） |
| **D-5** | 能力评测样本与人工基线未铺开 | 标尺可信度不足 | 🟨 标尺已立；缺真实样本 + 双人标注 |
| **D-6** | `agents/` 死代码 | 0 引用 | ✅ 已清 |
| **D-7** | `tracing.py` 读 3 个已删 prompt ⇒ `prompt_sha` 恒 missing | 复盘时对不上版本 | ✅ **已修（2026-10-13，与 G10 同源）**：`_repro_meta` 由硬编码 5 个文件名改为**扫描 `app/agent/prompts/` 目录**（`_PROMPT_SUFFIXES` + `QD_PROMPT_SHA_FILES` 收窄），结构上不可能再恒 missing。⚠️ 本行旧写「⬜ 未做（O-2 顺手解决）」与附录 D.2 的 G10「✅ 已修」**自相矛盾**，2026-10-13 复核后统一为已修 |
| **D-8** | 观测计数器进程内，重启归零 | 拿不到长期趋势 | ⬜ 未做（→ O-7） |
| **D-9** | `admission.json` 的 `doc` 字段全空 | `func_overlap` 分支永不命中 | ⬜ **doc 仍全空（实测 71/71 条为空，2026-10-13 复核）**；⚠️ 旧注「本地文件不在工作副本」**已过期** —— 该文件就在 `app/agent/capabilities/admission.json`（24 KB，未被 .gitignore 忽略，P13 已订正过一次），缺的是**内容**不是文件 |
| **D-10** | 发布工程：归档/准入件不在版本控制 | 干净 clone 缺件 | ✅ 收口（裁定不入库） |
| **D-11** | `run_skill` 白名单硬编码 | 违反"规则不在代码里" | 🟨 **2026-10-13 复核：原指控的"硬编码名单"已不存在** —— 执行型技能由各 skill 模块自行导出 `EXECUTABLE_SKILLS`（`qd_service._executable_skills()` 动态读取），按需工具开关也已是 env（`QD_ON_DEMAND_TOOLS`）。**残余项已于 2026-10-14 收口（O-11）**：① `skill_brewer` 的元工具名单由硬编码集合下沉为 `QD_META_TOOLS`（默认沿用原 6 个；空 env 回落默认而非空集）—— 之所以只能配置不能"从 provider 推导"，是因为 `list_tools`/`search_tools`/`final_answer`/`python_interpreter` 是框架内置、**不进 ToolProvider 注册表**，`get_meta_names()` 盖不全；② `_executable_skills()` 由 `spec_from_file_location` 按文件路径加载改为**包内相对导入**（按路径加载会造出第二个模块实例，与 P5 根治的"双模块实例"同类）。守卫 `tests/test_v6_d11_whitelist_knobs.py`（变异 4/4 有 bite）。⚠️ `EXECUTABLE_SKILLS` 本体仍留在 `skill_run.py`：它的取值是**模块路径 + 函数名**（代码契约），塞进 env 只会更易错，不属"阈值/口径"红线范围 |
| **D-12** | `_skill_seen` 无 LRU 淘汰 | 长跑内存增长点 | ✅ **已做（2026-10-14，O-11）**：`qd_service._skill_seen` 改为带容量上限的 LRU（`OrderedDict` + `move_to_end`，容量 `QD_SKILL_SEEN_MAX` 默认 512，脏值/非正值夹紧 ≥1）；写入与淘汰**唯一入口** `_skill_seen_for(session_id)`（键仍严格 `str(session_id)`，与 `_get_agent` 同口径）。淘汰只影响"正文 vs 一行指针"⇒ 被淘汰会话下次重注一次正文，正确性不变（fail-open 方向天然安全）。守卫 `tests/test_v6_skill_seen_lru.py`（含 AST 守卫禁止绕过助手直接 `setdefault`，变异 6/6 有 bite） |
| **D-13** | `app/agent/utils` 与 `app/utils` 同名 | ⚠️ **前提已被 P5 根治**（2026-10-13 复核）：P5 起 `app/agent/` 不进 `sys.path`、全包统一 `app.agent.*`，活代码裸名 `import utils` **0 处** ⇒ 「sys.path 顺序雷」**已不存在**。残余风险只是**人读混淆**（同名目录，grep / IDE 检索易串） | 🟨 顺序雷已消；改名属可读性改善（→ O-8 降级） |
| **D-14** | `weight_feed` EMA 参数未经真实样本校准 | 慢调强度是拍的 | ⬜ 待攒样本 |
| **D-15** | judge 未校准；LLM 网关可用性未端到端验证 | 阶段 B 不敢开 | 🟨 **网关可用性已实测（2026-10-13 晚）**：`logs/app.log` 单日 `APITimeoutError` **129 次** / `APIConnectionError` **8 次**（端点 `api.g2claw.com`；详见 §8 的 `QD_C3P_*` 超时条目与 §7.5 TYPE 标签陷阱）⇒ 状态不是"未验证"，而是**已验证为不达标**；judge 校准仍 ⬜ |
| **D-16** | 工具预选底座仍是启发式 | 同义问法召回差 | 🟨 K 共现权重已落地；召回 ≥95% 待跑批 |
| **D-17** | 超大技能靠字数截断出首段 | 首段未必最该看 | ⬜ 未做（TL;DR） |
| **D-18** | 分发降本未达标：成本比 0.889 > 0.40 | 重活分发只省 11% | 🟨 空结果纪律已接线，**待重跑** |
| **D-19** | 多轮**递进**会话按平面进闭环 | 权重层系统性污染 | ⬜ M 方案已定未施工 |
| **D-20** | 金例不"金"：低分不淘汰、词面回退 | few-shot 增益不稳 | 🟨 embedder 已接线；待高分选例 + 低分淘汰 |
| **D-21** | 关键参数全是拍脑袋初值 | 调优无依据 | 🟨 token/工具/累计步数三线已接线；日配额未接线 |

### D.2 条件化引擎缺口（G0~G23，v5 视角下的活跃项）

| 编号 | 缺口 | 性质 | 处置 |
|---|---|---|---|
| **G3** | C 类情境档案未开始记录 | 工程 | ✅ **已落地**（`context_frame.py` + 已接线） |
| **G5** | 成分股前视未量化 | 只读分析 | ⬜ 第 0 批 |
| **G7** | 无对照臂（原需 20–30 只/日） | 设计 | ✅ **天然关闭**（`p_base` 顺手算，零成本） |
| **G9** | 日配额 `add_day_usage` 未接线 | 工程 | ⬜（→ O-9） |
| **G10** | `prompt_sha` 恒 missing | 工程 | ✅ **已修**（`_repro_meta` 同口径） |
| **G15** | `evidence_class` 未入数据模型 | 数据模型 | 🟨 已入 EV-1 provenance；**但取值语义与 §10.7 不一致**，见附录 F B-3 |
| **G17** | 可成交口径四处不一致 | 工程 | ⬜ 接入前收敛成一份 |
| **G18** | `delisted` 未继承 ⇒ 幸存者偏差 | 工程 | ✅ **已落地**（P0-1 + P0-2） |
| **G19** | 🔴 **`ρ_pair` 未实测** | 只读分析（**可测**） | P2 接线后第 4 周估 `corr(p_base, p_final)`；**<0.2 则 §11.3 增益表作废** |
| **G20** | **Δp≈0 常态化 / 证据与基线共线** | 设计（可预注册检测） | 三项监控：每格报 `median(|Δp|)` 与 `P(|Δp|<0.01)`；每周算 `corr(eⱼ, p_base)`；**`P(|Δp|<0.01)>0.7` 的格冻结，降级为分组变量** |
| **G21** | **判定取价走实时行情源、历史日期取到当下价格** | 工程（小） | ✅ **已落地（2026-10-13）** —— `_get_actual_return` 已改按交易日历取足够长窗口 + 本地日线。剩余项见 O-3（基准价冻结，属加固不属修复） |
| **G22** | `p_base` 冻结模型漂移无监控 | 工程（监控，便宜） | 按季出 Brier / 校准曲线；**基线恶化超阈值触发重拟合评审**（*不许*自动重拟合） |
| **G23** | 条件格预注册台账尚未存在 | 工程（流程，小） | 建 `exp_cond_registry`；**未登记格一律不进判定** |

---

## 附录 E：文档沿革与归档索引

| 版本 | 文件 | 角色 | 状态 |
|---|---|---|---|
| v2 | `backend_api_python/app/agent/AGENT_DESIGN_v2.md` | 执行系统现状（877 行） | **已被本文取代** → 归档 `del/agent_design_pre_v3_20261013/` |
| v3（旧） | `agent扩展设计-v3.md` | 经验机制设计（1416 行） | 保留作历史；其 §20.5/§20.6/§20.7 三项已捡回（§19） |
| v4 | `agent扩展设计-v4.md` | **测量学**（2043 行） | 保留作原始论证；统计结论已吸收进本文 §10，**以本文为准** |
| v5 | `agent扩展设计-v5.md` | 预测力学（955 行） | **已被本文取代** → 归档 `del/agent_design_pre_v3_20261013/` |
| — | `agent扩展设计-v5-实施计划.md` | 施工日志（只增量追加） | **继续保留**，本文不并它 |
| **v3（本）** | `backend_api_python/app/agent/AGENT_DESIGN_v3.md` | **单一权威设计文档** | 现行 |

**修订记录**

- 2026-10-13 **合并重写（第一版）**：v2（执行系统）+ v5（条件化预测引擎）合并为单一权威文档；吸收 v4 统计地基（§10）做成自包含；新增 §22 优化分析（不考虑兼容性，13 项）；附录 C 记口径统一；附录 F 记代码偏差。
  - 一并落定的三处口径修正：① 聚类口径改以 `date` 为主（§14.4，依据 v4 §28 同题材 ρ̄ 仅 +0.0226）；② T+3 窗口重叠相关统一为 **0.667**（`=(N−1)/N`；v5 §1 C3 原文的 0.638 为笔误）；③ 条件格「12 」是**上限不是目标**，年 1 先开 ≤3 格。
- 引用纪律：**行号只作线索，函数名才是锚**；未实测参数一律标注「未实测」（典型：§11.3 的 `ρ_pair`）。
- 本文不含代码改动：施工按 §21 批次 + §22 优化顺序另行立项；**P2 的接线是当前最高优先级**（§21.2）。
- 同日补 **附录 F（代码 × 设计偏差核对表）**：全量核（v2 架构 + v5 设计），五类标注。
- 2026-10-13 晚 **设计文档回写（P13，代码 × 设计机检后订正）**
  - 机检方式：把本文拆成可判定条款逐条对代码验真，探针 `tmp/probe_design_drift_20261013.py`
    （可复跑，结果落 `tmp/design_drift_result_20261013.json`）。
    **可判定 90 项 / 通过 76 / 偏离 14 / 偏离率 15.6%**；归因：**12 条是文档滞后，仅 2 条是代码缺陷**。
  - ① **§2.2 目录结构**：删 `llm/` 目录（原 7 个文件，P2 已整目录删除，出口唯一化到 `app.agent.llm`）；
    补 P6 拆分产物 9 个模块（`qd_tool_face` / `qd_preselect` / `qd_aftercare` / `qd_budgeting` /
    `qd_grounding` / `qd_guards` / `qd_hooks` / `qd_config` / `skills_adapter`）；
    修 tools 清单（删 P10 改名前的旧名 `base.py` / `availability.py` 与重复列出的
    `tool_discovery.py`）；chain 19→22；能力层 40→39（含 1 项导入失败）；
    订正 `admission.json`「不在工作副本里」这一与事实相反的描述。
  - ② **数字统一到实测并在 §1.1 固定口径与时点**：工具面 102→**92**、必注入 22→**21**、
    全量 schema 32,703→**49,507**、全量 tests 529→**761 passed**、§22.4 工具面 58→**53**
    （成本表按新参数重算，节省率结论不变）。⚠️ 早期版本四个数字分属不同时点且口径不一，现全部作废。
  - ②b **能力层准入 69→68**：2026-10-13 晚复核发现 `app.market_cn.auto.store:get_signal_by_code`
    是**幽灵条目**——函数从未存在（store.py 19 个公开函数无此名），已按 admission 既有范式
    （参照 `signal_row`）改为 `admitted:false` 并留 `recheck_note`。**零行为变更**：能力层
    注册数始终为 39（它从来没注册上），只是不再每轮报"1 项未注册"。缺口已如实记入
    `recheck_note`：同模块 `list_signals` 无 `code` 参数，"按代码查单票信号"当前无实现。
  - ③ **`_NOT_TOOLS` 标注为「已由 P10 根治」** —— 涉及 §2.3 / §7.2 / §22.1 O-11 /
    附录 D D-3 / 附录 F D-6 共 **5 处**，并写明「别照旧文档补名单，加了等于回退」。
    **这是本次最高优先级的一条**：否则后人会按缺陷表去"修复"一个已被根治的问题。
  - ④ **§3.2「域内优先」① 标注为代码未落实**（`qd_preselect.py` 调
    `build_catalog_grouped(defs, dom_names, [])` 第三参传空 ⇒ 能力层不进目录）。
    **保留设计断言、不因代码暂时没做到就降低要求**，修回动作归 P11。
  - ④b **上一条已于同日 P14 修回**：`qd_preselect.py` 第三参改回 `cap_names`，末尾
    计数指针行删除（能力层已列进目录第二段，指针既冗余且与 `PRESELECT_SYSTEM`
    「目录找不到就删交付要素」冲突）。§3.2 已改标 ✅ 并记入代价实测（+2,802 字符）。
  - ⑤ 修 **§3.13 与 §9 的内部矛盾**（smoke 项数 248 vs 256，统一为 **256**）。
  - 📌 **本次订正立下的纪律**：本文中的「实测」数字**必须标时点与口径**；
    改代码批次（P2/P6/P9/P10/P12）后**必须回写本文全文的相关引用**，而不只是补自己改的那一段。
- 2026-10-13 深夜 **二次审核订正（superpowers + 架构气味视角，机检 99 项全 OK / 偏离率 0.0%）**
  本次专查「文档自身可优化处」，主攻**过时事实**与**内部不一致**，不改任何规范性断言。
  - 🔴 **C-1 §7.1 整节描述的是 P5 之前的世界**（本次最高价值发现）：该节自称「导入与路径，
    本包统一**裸名**，最容易踩」，但实测**活代码裸名 import 0 处**（仅 `tmp/*.bak` 残留）、
    `ensure_path_order()` **全仓 0 命中**、`app/__init__.py` 头注明载 P5 已统一为 `app.agent.*`
    （M-1 双模块实例病根已消失）。**读者照它去调 sys.path 顺序、或去"同时 patch 两条路径"，
    等于按已根治的旧坑施工**。处置：节标题改为「P5 起统一 `app.agent.*`」，7 条逐条标
    ✅ 已根治（保留历史教训）/ ⚠️ 仍有效，并补第 7 条「扫 import 要覆盖三种形式」。
  - 🔴 **C-2 连带 D-13 / O-8 前提失效**：「`app/agent/utils` 与 `app/utils` 同名 = sys.path
    顺序雷」随 P5 已消（裸名 `import utils` 0 处）⇒ D-13 改记「顺序雷已消，残余只是人读混淆」，
    **O-8 改名从"排雷"降级为可选**（不必抢在 O-1 前后做）。
  - 🔴 **C-3 守卫缺口**：P5 的红线守卫 `tests/test_v6_import_modernize.py`（零裸名/零 sys.path/
    零断裂引用）已随 **P16 归档**进 `del/agentcore_retired_20261013/tests/` ⇒ **现无守卫**，
    重新引入裸名 import 不会 FAIL。已在 §7.1 记明，建议取回该守卫（它守的是 P5 契约，
    与 agentcore 退役无关）。
  - **C-4 数字与口径统一**：§9 全量 tests 761 → 记 **652 passed / 4 skipped**（P16 后实测，
    归档 6 个 `test_v6_*` 所致，业务测试一条未少，761 留作 P12 时点沿革）；
    smoke 项数 **256 → 257**（§2.2 / §3.13 / §9 / 附录 F C-14 四处统一，实测 255/257）；
    §2.2 能力层 **准入 69 → 68**（幽灵条目改 `admitted:false` 后排除 2→3，注册数恒 39）。
  - **C-5 文内自相矛盾**：§1.3「金融域工具面（**102**）」与 §1.1「102 已作废」冲突 ⇒ 改 92 并留痕。
  - **M 排版**：§1.1 三行约束表被 📌 引文块**从中间截断**（渲染成两个断表）⇒ 引文块移到表前；
    §3.5「表分层」整段中文被误包进 ASCII 图代码块 ⇒ 移出代码块。
  - **机检探针自身两处假检测**（`tmp/probe_design_drift_20261013.py` 已修）：
    ① D20 把注释/文档里的**沿革叙述**当残留引用，恒报假偏离 ⇒ 改只认**活 import** 行；
    ② F4 把结论**硬编码成实参**（恒输出"§3.13 写248 / §9 写256"），根本没读文档 ⇒
    改为真解析两处数字比对。修后 **可判定 99 项 / OK 99 / DRIFT 0 / 偏离率 0.0%**。
  - ✅ **P18-b §2.2 目录树补「消费方」（用户裁定"修补吧"，2026-10-13 21:35）**：
    `rag/ memory/ utils/ resolvers/ cron/ audit/ preselect/` 七目录原被压成一行、
    只有一句功能说明，**没写谁在消费** —— `rag/`（1230 行）因此一度被误判死代码。
    现逐行展开为「目录 + 规模 + 职责 + **真实消费方**（文件:行号）」，并把易错点标进树里：
    · `rag/` 消费方全用**相对 import**（`.rag.X`），只扫绝对形式会漏成零引用；
    · `utils/` 是全包最大枢纽（**28 个消费方**：chain×4 / qd_*×4 / scripts×3 /
      tools/finance×11 / tools/knowledge / trace_collector / tests×3）；
    · `cron/` 消费方**全在包外**（`app/__init__.py:423` 启动 + `routes/cron.py` +
      `routes/health.py`）⇒ 这正是 D-2「被旧系统反向依赖」的实证；
    · `audit/` 仅 `qd_agent.py:53` 一处消费，`preselect/` 8 处。
    数据来源：`tmp/probe_agent_consumers_20261013.py`（三形式 import 解析，
    扫描范围**全仓**——初版只扫 `app/agent/` 会把 cron 的包外消费方漏成"仅自引用"）。
    机检复跑 **99 项全 OK / 偏离率 0.0%**，不变。
- 2026-10-14 **P3 条件校准接线（附录 F A-6 关闭，孤岛清零）**
  - 🔴 **动了什么**：`chain/calibration.py` 此前是**唯一还断着的孤岛**（`fit_with_pooling()`
    只被自身 `calibration_report()` 调用）⇒ 生产链路 `aggregate(coefs=None)` ⇒ **Δp 恒为 0**。
    新建 **喂数层 `chain/calib_feed.py`**（与 `weight_feed` 同范式：IO 与纯算法分家），
    `c3p._c3p_pipeline` 的 `coefs` 实参改由 `calib_feed.coefs_for(ck)` 供给。
  - **新增模块 `chain/calib_feed.py`**（`build_samples` / `build_cells` / `coefs_for` /
    `build_report`）；`chain/calibration.py` **一行未改**（保持纯函数、零 IO）。
  - **顺带收敛的重复**：verdict 计分此前只有 `weight_feed._VERDICT_SCORE` 一份，
    P3 是第二个消费方 ⇒ **上移到 `chain/schema.py`**（`VERDICT_SCORE` / `COUNTED_VERDICTS`），
    `weight_feed` 保留原私有别名做引用（不是抄一份）。守卫：
    `test_v5_calib_feed.py::test_verdict_score_has_single_source` 断言二者是**同一个对象**
    （2026-10-13 踩过「改了计分漏了 SQL 白名单」的分叉坑，见附录 F C-2）。
  - **新增查询** `account_store.load_latest_resolutions()`（PG 侧 `DISTINCT ON (claim_id)`，
    一 claim 一票 G24）；`weight_feed` **未改**（它有守卫在守，改动收益 < 风险，
    已在函数 docstring 记明「同一条纪律两个实现，将来应收敛到本函数」）。
  - **口径 decisions**（详见新增 §21.4）：JOIN 键 = `claim_id`；只收与 `p_base`
    同口径的 horizon（默认 `T+1`，`QD_CALIB_HORIZON`）；`n_clusters` 走
    `stat_power.estimate_independent_clusters` 折算（**不用名义样本数**）；
    样本不足 ⇒ `coefs_for()` 返回 `None`（P3-3 禁进判定），**不编系数**。
  - **τ 为什么必须落盘**：若每次冷启动都重拟合，`fitted_at` 恒为 now ⇒ τ（季度重估）
    形同虚设 ⇒ 系数落 `data/calib/coefs_cal1.json`，τ 内跨进程复用（有单测守）。
  - **守卫与验证**：AST 级接线守卫 `test_v5_c3p.py::test_aggregate_coefs_is_not_constant_none`
    （全文匹配会被注释里的 `coefs=None` 骗过去 ⇒ 用 AST 只认真实调用点）；
    **变异检验 4/4 全被抓到**（`tmp/mutate_p3_guard_20261014.py`：
    coefs 回退常量 None / 取第一条留痕 / 用名义样本冒充簇 / 落盘失效）。
  - **回归**：全量 `tests/` **652 → 676 passed / 4 skipped**；v5 单测
    **138 → 162 passed / 1 skipped**（14 个文件）；`qd_smoke` **255/257 / 0 failed** 不变。
  - ⚠️ **别误判**：接线后 **Δp 仍然恒为 0**，因为样本还没攒够（当前 2 条 pair、0 条判定
    ⇒ 全部只出先验）。这是**设计行为**，不是回退。看接线生效与否请用
    `calib_feed.build_report()`（每格的 n_obs / n_clusters / β₀ / source_level）与接线守卫。

- **2026-10-14 晚 · O-11 小项打包（D-11 残留 / D-12 LRU / D-2）+ 死代码复核归档**
  - **D-11 残留**：`chain/skill_brewer` 的元工具名单由硬编码集合下沉为
    `QD_META_TOOLS`（默认沿用原 6 个；空 env 回落默认**而非空集**）。**为什么只能配置**：
    `list_tools`/`search_tools`/`final_answer`/`python_interpreter` 是框架内置、
    不进 `ToolProvider` 注册表 ⇒ `get_meta_names()` 盖不全，不能假装"零配置推导"。
    另：`qd_service._executable_skills()` 由 `spec_from_file_location` **按文件路径加载**
    改为**包内相对导入** —— 按路径加载会造出第二个模块实例（与 P5 根治的"双模块实例"
    同类）；P5 后 `app/agent` 不进 sys.path，"防顶层 scripts/ 抢解析"的前提已不成立。
    ⚠ 源码守卫用 **AST 找调用**，不能用 `in src`：docstring 里写了
    "spec_from_file_location" 解释为什么废弃它 ⇒ 全文匹配恒红（P3 同款陷阱的反面）。
  - **D-12**：`_skill_seen` 改为带容量上限的 LRU（`OrderedDict` + `move_to_end`，
    `QD_SKILL_SEEN_MAX` 默认 512，脏值/非正值夹紧 ≥1）。写入与淘汰**唯一入口**
    `_skill_seen_for()`，AST 守卫禁止绕过助手直接 `setdefault`。
    淘汰只影响"正文 vs 一行指针" ⇒ 被淘汰会话下次重注一次正文，正确性不变。
  - **D-2**：判定为「**对外能力出口契约未记录**」而非缺陷 —— 外部 → `app.agent.cron`
    正是"方案代码只在 app/agent"的预期形态；风险只在反向（cron → `app.routes`/
    `app.services`）会成环。已把契约写进 `cron/__init__.py` docstring（三个消费方 +
    迁移指引 + 已知历史包袱：routes 借用两个私有名），并用
    `test_v6_cron_boundary.py` 钉住导出名与方向红线（**相对 import 也解析**）。
    例外登记：`tools/finance/*` 依赖 `app.services.*`（筹码唯一内核在服务层，
    "不造轮子"的既定产物）⇒ "禁 services" 只作用于 cron 子包，不下到全 agent。
  - **死代码**：`tools/_pagination.py`(444) 经 `tmp/probe_deadcode_refs_20261014.py`
    复核（三形式 import + 全仓扫描 + **同名异物判定**）确认零引用 ⇒ 归档
    `del/deadcode_20261014/`（含 README：回滚方式与基线回改点）。
    **函数级只出清单不动活代码**；其中 `budget.add_day_usage` 等是**设计 O-9 的
    待接线点**、不是死代码（外部审查报告只做引用扫描、没对照设计文档 ⇒ 报告的问题）。
  - ⚠️ **`memory/redis_memory.py` 同批被误判并归档、当日回滚**：探针的相对 import
    解析在 `__init__.py` 上**少剥一层** ⇒ 漏掉 `memory/__init__.py:8` 的
    `from .redis_memory import RedisMemory` ⇒ 判成"零引用"。归档后
    `import app.agent.memory` 报 ModuleNotFoundError —— **由导入冒烟抓到，
    全量 pytest 没抓到**（无单测 import 该包）。事实是 `RedisMemory` 在
    `memory/__init__.py` 的 `__all__` 里 = **包的公开导出**，不属于死代码。
    **教训已固化**：判"零引用"前必须做导入冒烟，静态扫描的口径 bug 会以
    "假零引用"的形式吃掉活代码（这是本仓第三次同类事故，前两次是 P17-b / P18-b）。
  - **变异检验**：D-12 6/6、D-11 4/4、D-2 5/5，全部有 bite
    （`tmp/mutate_d12_lru_20261014.py` / `mutate_d11_knobs_20261014.py` /
    `mutate_d2_cron_20261014.py`）。
  - **回归**：全量 `tests/` **676 → 716 passed / 4 skipped**；设计机检
    **100/100 OK / 偏离率 0.0%**（新增 A21/A22 守"这两个文件应已归档"）。
- 2026-10-15 **§5.7 回测桥数据流复核**：立项稿的 `proposal.apply` / 活 `strategies/` 落盘 / 同进程 `run_all` 违反「不污染其它回测链路」。改为子进程 `backtest_cli` + 作业目录 overlay；全盘走技能（能力层 60s 不够）；工具不塞进现有 `backtest_tools.py`。施工清单：`backtest_bridge_plan.md`。
- 2026-10-15 **§5.7 回测桥施工回填（终态）**：双泳道 9 任务建成（批次A-E；施工中计划修订 v2-v6 见 `backtest_bridge_plan.md` 文末，与初稿差异的终态细节见 §5.7 末「施工回填」块）。要点：overlay 三钩子（`_resolve_yaml_path`/`_import_overlay_modules`/`_overlay_yaml_path`，exec 失败清 sys.modules、fail-closed AST 预检 `agentbt_` 前缀）；桥核心 v4 修正（existing 读 `carrier["key"]`、proposal 形状校验前移、`_assert_guards` 上移 mkdir 前、`os.sep` 锚定、`_build_report` 补 meta 透传、`_manifest_is_stale` 判死、posix start_new_session、空 codes 拒 scope=codes）；`parse_carrier` 载体规整单源（工具/技能两面收敛）+ 失败形态统一裸 `{"error"}`（finance 域 `_fn_adapter` 单键判据）；AST 守卫单源 `tests/_ast_guard.py::_ast_violations`（import_prefixes/call_names/package，相对导入解析 + fail-closed，svc CLI 守卫 3 个全 AST 级）；svc 泳道（manifest `lane` 字段/`_spawn_and_wait` 共用/`backtest_svc_cli.py` 零落库/工具 `agent_backtest_svc`）+ market 枚举单源 `data_sources/factory.py::SUPPORTED_MARKETS`（7 市场，不硬编码）+ `cost_model` 口径标注（显式 0=零费率毛收益 vs None=引擎默认）+ svc 结论「探索性参考」+ user_id 全链透传。不变量：`services/backtest.py` 零改动；测试 `test_backtest_bridge.py` 23 例 / `test_auto_bt_tools.py` 24 例 / `test_auto_overlay_hooks.py` 8 例各自独立全绿。署名：Trae agent / backtest_bridge_plan·Task 9（批次F）。

---

## 附录 F：代码 × 设计偏差核对表（2026-10-13 全量核）

> 核对方式：逐条拿设计断言去代码里找**消费方 / 常量 / 取值**，不是看文档有没有写。
> 分类：**① 已落地** · **② 部分落地** · **③ 未落地** · **④ 代码超前于设计** · **⑤ 设计与代码冲突**。
> 引用纪律：行号只作线索，函数名才是锚。

### F.1 五类汇总

> **核对时点**：初核 2026-10-13（合并 v3 时）；**复核 2026-10-13 晚（P2 接线完成后）**。
> 复核把 A 组的 5 条「未接线」变成了 4 条「已接线」，下表已更新为复核后状态。

| 类 | 条数 | 代表项 |
|---|---|---|
| ① 已落地 | **19** | `delisted` 单列、`label_spec` ls2、情境帧、分层配额、双窗口、`prompt_sha`、判定取价修复、**C3P ②③ 段接线**、**R2 守卫**、**EV-1 写侧** |
| ② 部分落地 | **3** | D-18、D-20、G15（`evidence_class` 语义） |
| ③ 未落地 | **5** | **P3 校准未接线**、`exp_*` 三表、G23 台账、`ρ_pair` 实测、日配额 |
| ④ 代码超前于设计 | **2** | 判定取价修复（设计还写着"未落地"）、`sample_layer` 分层记账 |
| ⑤ 设计与代码冲突 | **3** | `evidence_class` 语义、`ev_ver` 取值、条件键默认维度与聚类口径 |

### F.2 逐条明细

#### 🔴 A 组：C3P 流水线的接线缺口（**P2 接线已解决 4 条**）

| # | 设计断言 | 代码事实 | 类 |
|---|---|---|---|
| **A-1** | §12 段②：LLM 推理产出 `EvidenceVector` | ✅ **已接线**（2026-10-13 晚）：`chain/c3p.py::extract_evidence` 调 `evidence.build_evidence()` + `append_evidence()`。取数方式 = **收尾一次轻量 LLM**（已拍板方案，见 §21.2 注） | ① |
| **A-2** | §15 段③：聚合器产出 `p_final` | ✅ **已接线**：`c3p.run_for_decision()` 调 `aggregator.aggregate()` | ① |
| **A-3** | §16 段④：一次推理落三条，`Δp` 进判定 | ✅ **已接线**：`c3p` 按 **claim_id** 调 `aggregator.record_pair()`，落 `p_base`/`p_final`/`delta_p`；`exp_pair` 表未建（落 JSONL，符合"先落 JSONL"决策） | ① |
| **A-4** | §13：EV-1 随案例入库（P1-2） | ✅ **写侧已通**：`qd_agent._record_case()` 传 `evidence=`（值来自 `_c3p_pipeline`）。守卫 `qd_smoke` test_40 ③ 断言实参**不是常量** `None`（变异检验 M6 证明该判据有 bite） | ① |
| **A-5** | §15.2：`p_base` 复用 `predict_next_day` | ✅ **已接线**：`c3p.p_base_of()` → `chain/kline_feed.py` → `predict_next_day`；`_MIN_BARS` 与 `predict.MIN_BARS` 有守卫测试绑死（防两边漂移） | ① |
| **A-6** | §17.3：层级池化产出 β | ✅ **已接线（2026-10-14 P3）**：`chain/calib_feed.py` 把 pairs × resolutions 喂成 cells，`fit_with_pooling` 由此进生产链路（`c3p._c3p_pipeline` 的 `coefs` 实参）。⚠️ **冷启动期仍返回 None**（簇数不足只出先验）—— 这是设计行为，不是回退；判别看 `build_report()` 与接线守卫 | ③ |
| **A-7** | §21.2：采集链 | ✅ 采集链：`evaluator` → `collector.run_daily_collection()` → `context_frame.build_frame()` + `sampler.pick_daily_universe()`；`data/context_frames/context_frames_2026-10.jsonl`（1 帧）、`data/daily_universe/daily_universe_2026-10.jsonl` 均已落盘 | ① |

> **P2 接线的接线点与形态**（2026-10-13 晚）
> ```
> qd_agent._finish_collector
>   → _intake_accountability   # 产出 decision_id / claim_ids / claims
>   → ★ _c3p_pipeline          # 新增：chain/c3p.py 编排，claim 级
>   → _record_case             # 拿到 evidence，落 outcome.evidence
> ```
> 新增模块：`chain/c3p.py`（编排）、`chain/kline_feed.py`（K 线统一取数，收敛了第 3 处重复）。
> 新增 env：`QD_C3P_ENABLED`(1) / `QD_C3P_MAX_CLAIMS`(2) / `QD_C3P_LLM_MODEL`("") /
> `QD_C3P_LLM_TIMEOUT`(20s) / `QD_C3P_BARS`(120)。
> 变异检验 **7/7 全被抓到**；回归：v5 全量 138 passed/1 skipped、全量 tests 529 passed/4 skipped、
> smoke 254/256（0 failed / 2 skipped）—— 零回归。

#### 🟡 B 组：语义冲突（设计要写清楚，否则后人按错的那个改）

| # | 设计断言 | 代码事实 | 类 | 处置 |
|---|---|---|---|---|
| **B-1** | §10.7 `evidence_class ∈ {live, rule, replay}`（**污染等级**，决定能不能对外报数） | `evidence.py::_evidence_class()` 返回 **`weak/medium/strong`**（按有无 `falsifiers`/`discriminators` 判，=**证据强度**）；全仓 `live/rule/replay` **零命中** | ⑤ | 两者**都需要**但不能互相顶替：建议 `provenance.evidence_class` 用 `live/rule/replay`，新增 `evidence_strength` 承载 `weak/medium/strong`（`evidence_strength` 当前已是 0.2~1.0 的连续值，可并存） |
| **B-2** | §13 `ev_ver: "EV-1"` | `evidence.py:EV_VER = "ev1"`、`PRODUCER_VER = "ev1-producer"`；`aggregator.AGG_VER = "agg1"`；`sampler._SCHEMA_VER = "smp1"`；`context_frame` 帧内 `"schema_ver": "cf1"` | ⑤（命名） | 值域统一即可，**不要**改成带连字符（已是 5 个模块的一致风格）；§13 的示例按实际值更正 |
| **B-3** | §14.4 聚类以 `date` 为主（v3 新裁定） | `evidence._DEFAULT_DIMS = ("regime","vol_bucket")`，**不含 theme** ⇒ 与裁定一致 ✅；但 v5 §7.2 原文「按 `date×theme` 折算」与代码口径不一致 | ⑤（文档内部） | §14.4 已统一为 `date`；v5 原文作废 |
| **B-4** | §14.2 `max_cells=12` | `evidence.max_cells()` 默认 12、`cell_count()` = 3×3 = **9**、`assert_cell_budget()` 超预算 warning 不崩 ✅ | ① | — |

#### 🟢 C 组：已落地项（核对通过，列此防回退）

| # | 设计断言 | 代码证据 |
|---|---|---|
| **C-1** | P0-1 `delisted` 单列 | `chain/resolver.py:386` `verdict="delisted"`、`verdict_score=0.0`、`attribution="delisted"` |
| **C-2** | P0-2 `_VERDICT_SCORE` 补 `delisted` | `chain/weight_feed.py:55` `_COUNTED_VERDICTS` 含 `delisted`；`:59` `_VERDICT_SCORE["delisted"]=0.0`；`:68` `_BUCKET` 含 `delisted`。⚠️ 源码注释记了一次教训：只改 `_VERDICT_SCORE` 而漏 SQL 的 `IN` 列表 ⇒ 进了分但进不了账 |
| **C-3** | P0-3 判定取价本地化（G21） | `chain/evaluator.py` `_get_actual_return`：按 `trading_calendar.trading_days_count` 算真实跨度取 K 线（`QD_EVAL_KLINE_MAX` 上限 500），走 `CNStockDataSource().get_kline(...,"1D",...)`。源码注释含实测反例 |
| **C-4** | P1-1 口径单一真源 | `chain/label_spec.py` `HOLDS`（1M=21/3M=63/1Y=252）；`evaluator` 委派 `_TIMEFRAME_DAYS = _ls.HOLDS`；旧名零定义（守卫 `tests/test_v5_label_spec.py`）。见附录 C |
| **C-5** | D1 情境帧 | `chain/context_frame.py`（392 行）；实测帧 `{"schema_ver":"cf1","as_of":"2026-10-12","market_closed":true,"regime":"down","theme_heat":"cold","vol_bucket":"low","index_ret":-0.43,"limit_up_cnt":46,"turnover":7.15e11,"index_code":"000001","missing":{}}` |
| **C-6** | D2 分层配额 + 分层记账 | `chain/sampler.py`：`sample_layer` 进 items；`LAYERS`/`_quota()` 按层强制。产物 `data/daily_universe/daily_universe_2026-10.jsonl` |
| **C-7** | D3 双窗口 | 同条 resolution 挂 T+1/T+3；`_get_actual_return(extra_holds=[1])` 一次取数出多窗口，`windows` 键为**天数字符串** |
| **C-8** | P1-3 注入块升级 | `case_memory.py:446/472-476` 读 `outcome.evidence` 的 `condition_key`/`discriminators`/`falsifiers` |
| **C-9** | P1-4 `prompt_sha` | `utils/tracing.py:285-298` 注释记录原「3/5 恒 missing」根因并修；`evidence._prompt_sha()` 复用同一口径 |
| **C-10** | 红线 R1 双道拦截 | `evidence._strip_llm_probability`（生成侧）+ `aggregator._scan_r1`（聚合侧），`_P_KEYS` 覆盖 11 个中英键 |
| **C-11** | 红线 R2（当前未被违反） | `app/watchlist/` **未** import `app.agent.chain`；`predict.py` 只吃 `pred_weights.json`，该文件无经验回写方 |
| **C-12** | §15.1 聚合器三条硬设计 | `aggregator.logit()` 夹紧 `(1e-6, 1-1e-6)`；`clipped=True` 留痕；`_coef()` 非数字**抛错走 fail-open**（不是静默当 0） |
| **C-13** | 金例压缩存活（§3.11） | `tests/test_v5_compaction_guard.py` 存在；`_QD_COMPACT_NOTES` 已加保护指令 |
| **C-14** | 回归基线 | `qd_smoke.py` **40 个 test 函数**（P2 后 +1：`test_40_c3p_wiring_and_r2_guard`）；对外口径 **257 项**（255 pass / 2 skip，**2026-10-13 晚实测**；P2 时点曾记 256 项 / 254 pass，现以 §9 为准）。v5 单测 **13 个文件**（`test_v5_aggregator / c3p / calibration / case_injection / collector / compaction_guard / context_frame / dual_window / evidence / label_spec / p0_closure / prompt_sha / sampler`） |
| **C-15** | P2 接线 | `chain/c3p.py`（编排）+ `chain/kline_feed.py`（K 线统一取数）；`qd_agent._c3p_pipeline` 挂在 `_finish_collector` 中、夹在 intake 与 record_case **之间**（顺序由 smoke test_40 ② 守着） |

#### ⚪ D 组：仍未落地（清单，不再展开论证）

> ⚠️ **编号空间提示**：本组的 `D-1~D-9` 是**附录 F 自己的序号**，与附录 D 的
> `D-1~D-21`（执行系统缺陷）**不是同一套编号**。引用时请写明「附录 F D-6」/
> 「附录 D D-3」，否则极易张冠李戴（这两个编号下恰好都躺着 `_NOT_TOOLS` 这一项）。

| # | 项 | 证据 |
|---|---|---|
| **D-1** | P2-4 R2 静态守卫 | `qd_smoke.py` 全文**无** `watchlist` 扫描断言（红线当前未被违反，但无守卫 ⇒ 将来有人接上不会 FAIL） |
| **D-2** | `exp_pair` / `exp_cond_calib` / `exp_cond_registry` 三表 | `migrations/` 全量 grep **零命中**（符合「先落 JSONL、不建表」决策）。🟨 **2026-10-14 部分缓解**：P3 接线已不依赖这三表 —— `calib_feed` 用「pairs JSONL × resolutions（PG 侧 `DISTINCT ON`）」在 Python 侧 JOIN，系数落 `data/calib/coefs_cal1.json`。**按格 JOIN 的能力仍缺**（O-4 批次，不阻塞 P3 已接线） |
| **D-3** | G23 条件格预注册台账 | 无 |
| **D-4** | G19 `ρ_pair` 实测 | 一条 Δp 都没有 ⇒ 无从估 |
| **D-5** | G9 日配额 `add_day_usage` | 零调用方（**注意：是设计 O-9 的待接线点，不是死代码** —— 外部审查报告据此列进"死代码清单"属误判，勿删） |
| **D-6** | ~~D-3 `preselect_stats._NOT_TOOLS` 只登记 2 个~~（原证据：`_NOT_TOOLS = {"record_task_calls","pairs_path"}`，而公开函数有 7 个 ⇒ 5 个管线函数被误注册） | ✅ **已由 P10 根治**：预选管线已于 P9 迁出 `tools/` 到 `app/agent/preselect/`，且 P10 起非工具模块走 `_` 前缀、名单机制删除 ⇒ 双重不再成立。工具面实测 common 由 16 降为 **11**（消失的 5 个即这些误注册函数） | ✅ 已解决 |
| **D-7** | D-11 `run_skill` 白名单硬编码 | `scripts/skill_run.py::EXECUTABLE_SKILLS` 仍是字典 —— **2026-10-14 裁定保留**：它的取值是模块路径+函数名（代码契约，非阈值/口径），搬进 env 更易错。`qd_service._executable_skills()` 把它当**单一真源**读取并缓存（2026-10-14 起改为**包内相对导入**，不再是按文件路径加载 ⇒ 消除第二个模块实例） |
| **D-8** | D-7 `prompt_sha` 的**旧链路**残留 | `tracing.py` 已修；但 D-7 原文指向的「读已删 prompt」问题随 O-2（traces 退役）一并消失 |
| **D-9** | D-8 观测计数器进程内 | `preselect_stats` / `judge_stats` 均为模块级字典 |

#### 🔵 E 组：代码超前于设计（设计文档已滞后，本文已补）

| # | 事实 | 本文处置 |
|---|---|---|
| **E-1** | P0-3 判定取价 **已修**（2026-10-13），而 v5 §14 P0-3 / §16 G21 仍写「未做」 | §21.2 + 附录 D G21 已改 ✅；O-3 降级为「加固」 |
| **E-2** | `sample_layer` 分层记账已落代码，且 `context_frame` 已实测出 `regime=down / theme_heat=cold / vol_bucket=low` 三值齐备 | §21.3 已写明；§14.1 维度表按实测值对齐 |
| **E-3** | `predict_next_day` 在 `market-screener` 里**已经在用**（设计只说「P2 要复用它」） | §21.2 A-5 标注为「旁路有、主链无」，并把 O-5 的接线路径指向它 |
| **E-4** | `weight_feed` 的 SQL `IN` 列表坑已被注释固化（只改 `_VERDICT_SCORE` 不够） | 附录 F C-2 记录，防回退 |

### F.3 一张图看懂当前接线状态

```
✅ 已通:   evaluator ──► collector ──► context_frame ──► data/context_frames/*.jsonl
                              └──────► sampler      ──► data/daily_universe/*.jsonl
           evaluator ──► resolver(含 delisted) ──► weight_feed ──► qd_agent_weights
           qd_agent  ──► intake ──► decisions/claims ──► (T+N) ──► resolutions
           qd_agent  ──► ★ _c3p_pipeline ──► evidence ──► build_evidence ──► data/evidence/*.jsonl
                                        ├──► kline_feed ──► predict_next_day ──► p_base
                                        ├──► calib_feed ──► calibration.fit_with_pooling ──► β₀  ★P3(2026-10-14)
                                        ├──► aggregate(p_base, ev, ck, coefs=β₀) ──► p_final
                                        ├──► record_pair() ──► data/pairs/*.jsonl
                                        └──► evidence ──► case_memory(outcome.evidence)

✅ 孤岛清零(2026-10-14 复核): 四个孤岛(evidence / aggregator / P1-2 写侧 / calibration)
   全部接通 —— 最后一个 `calibration` 由新增的 `chain/calib_feed.py` 接上。

⇒ 结论(复核后): 采集在跑、标签在判、权重在喂、系数在算,
   「经验 → 概率位移」主链 **端到端已通**。
   ⚠️ 但 Δp **仍然恒为 0** —— 不是没接线,而是**样本还没攒够**:
      独立簇 < min_clusters(默认 30) ⇒ 只出先验 ⇒ coefs=None ⇒ p_final == p_base。
      判别接线是否生效: 看 `calib_feed.build_report()` 的格子/簇数,不是看 Δp。
```

**复核说明（2026-10-13 晚）**：初核时 A 组 5 条「未接线」中有 4 条在 P2 接线后转为「已接线」；
`chain/kline_feed.py` 是本次为收敛「K 线取数」第 3 处重复而新建的统一接口
（另两处：`evaluator._get_actual_return` 内联、`skills/market-screener/common.py::fetch_kline`）。
`evaluator` 的迁移**未在本批做**（它刚在 P0-3 修过、有守卫在守，动它风险大于收益），记为遗留项。

---

## 附录 Z · 工具面口径漂移登记（2026-10-17，只登记不改正文）

> 署名: QuantDinger 会话 · 2026-10-17
> 出处: `tmp/v3_toolface_vs_t7_comparison_20261017.md` §七（T7 选型对账时实测）。
> 纪律: 本文正文的历史数字**不擅改**（那是各轮改造时的实测快照）；漂移在此
> 登记，代码现状以本节 + 探针实测为准。

| 项 | 正文数字（历史快照） | 代码现状（2026-10-17 实测） | 漂移原因 |
|---|---|---|---|
| `QD_ON_DEMAND_TOOLS` 默认 | `actor,run_skill`（§3.2/§8，2 个） | `actor,run_skill,task,edit,read,write,glob,grep`（`qd_config.py:47`，8 个） | T2 编码工具移出必注入后扩了默认名单，文档未同步 |
| 必注入层工具数 | 21（§3.2） | 15（探针 `tool_face_ready.core_count`，run6） | mimo 原生工具集与注册表口径随版本收敛 |
| 注册表总量 | 92（§1.1，工具 53 + 能力层 39） | 101（同一次快照 `connect_state_counts` 之和：93 resident + 8 deferred） | 能力层准入名单随本地 admission.json 增长 + 原生工具计入 |

**同步动作（本轮已做）**：`qd_config.tool_connect()` 的 on-demand 派生改调
`_tool_connect_defaults()`（消灭读口与 `QDAgentConfig.default_factory` 的
None-vs-"" 双语义）；`trace_collector.tool_face_snapshot` 新增
`connect_state_counts / disabled_count / deferred_count / connect_invalid`
四字段（§8.6 口径唯一验收），归档可直接还原当轮生效态。

**教训归类**：本文 §7.4「prompt 与代码会漂移」的又一实例——三处漂移全部
发生在"改造成功但文档数字是旧快照"的模式上。处置惯例即本条：**追加登记，
不回改历史数字**。

**✅ 2026-10-17 13:50 更新：本表三项已在正文对齐**（用户裁定"更新设计文档对齐代码"）。
§3.2 表、§8 `QD_ON_DEMAND_TOOLS` 默认值（8 个）、§9 工具面口径（101 / 15 / 86）
全部改为当日实测；**本表保留为历史快照与漂移原因记录**（含"不回改历史数字"的
纪律说明本身——该纪律适用于"实验结论"，不适用于"可实测的当前口径"）。

**✅ 2026-10-18 更新：窄/宽口径分流 + 设计机检全量对账**（探针
`tmp/probe_design_drift_20261013.py` 实跑 99 项：86 OK / 13 DRIFT ⇒ 逐项对账后
探针基线与正文同步，复跑 0 DRIFT）：

- **口径分流（本表最大的一条）**：10-17 对齐时把**宽口径 101**
  （`connect_state_counts` = 93 resident + 8 deferred，含 mimo 原生工具）与 10-13
  **窄口径 92** 直接相比并归因"工具数 92→101"，schema 49,507→75,299 同病 ——
  均为口径混用。10-18 起正文（§1.1/§3.2/§9）以**窄口径**为准（探针可复现）：
  **89 = 工具 49 + 能力层 40；必注入 11 / 按需 78；schema 51,572 / 4,315**。
  宽口径数（101/15/86、75,299/11,281）留档为 10-17 快照。
- **chain/ 23 → 24 py**：`backtest_bridge.py`（§5.3 回测桥，随 auto-backtest 落地）——
  §2.2 目录树漏记该文件，已补。
- **skills 6 → 7 目录**：`auto-backtest/`；可执行技能 **2 → 3**（`EXECUTABLE_SKILLS`
  第三键，`skills.auto-backtest.run`）。
- **finance 工具 41 → 37、tools/finance 21 → 19 py**：`indicator_tools` 模块整体下线
  （并入 `technical_analysis`）、`backtest_tools` 两工具被 `agent_*` 系列替代；
  `auto_bt_tools` 新增。tools/ 总 py 37 → 35（§2.2 树头"顶层 14"与注释"13"的
  自相矛盾一并订正为 13）。
- **能力层注册 39 → 40**：admission 增长后的当前实测（探针 B3）。
- **`_plan_lint` 落点 qd_agent.py → qd_aftercare.py**（2026-10-15 拆分）：探针 D10
  断言随迁；§3.8 已补落点注。
- **smoke 项数文内不一致**（§9 写 258 / §3.13 写 257）：统一为 **258**
  （2026-10-18 实测 258/260 passed · 0 failed · 2 skipped）。

---

## 附录 AA · 2026-10-17 三轮改造的正文对齐清单（skill 进预选 + 契约修复）

> 署名: QuantDinger 会话 · 2026-10-17
> 出处: `tmp/skill_in_preselect_impl_20261017.md`、`tmp/llm_io_content_analysis_run8_20261017.md` §七
> 性质: 记录**改了哪些章节、为什么**，便于日后核对"文档说的"与"代码做的"。

| 章节 | 变更 | 触发 |
|---|---|---|
| §3.2 | 表与计数改实测（15/86/101/能力层 40）；新增 **T7 四态推导链**小节（覆盖层、组表、fail-loud、热生效、口径唯一）；`QD_ON_DEMAND_TOOLS` 默认 8 个；补能力层**组面折叠**说明 | T7 接线（P0/P1） |
| §3.3 | 流程图重排（0-10 步）：加**目录预过滤**、**技能目录前置**、**声明工具补位**；`plan` 契约加 `skill`；补 run 顺序变更警示 | skill 进预选 |
| §3.4 | 「选技能」行改为 **LLM 语义选择 + `_rank_skills` 降级 fallback**；新增 frontmatter 声明语义警示（声明 agent 工具 ≠ 子进程导出函数） | skill 进预选 |
| §4.1 | 流程图重排：`_prefetch` 之前插入 `preselect_prerun()`；`_run_inner` 第 1 步改为条件跳过 | skill 进预选 |
| §5.6 | ①必注入 15、能力层 40；②预选链补两环；技能 vs 工具分界补"**在预选层合流，技能是工具面的上游约束**" | skill 进预选 |
| §7.2 | 新增两条坑：**工具描述即给 LLM 的契约**（撤承诺须给出路）、**声明 ⊆ 可调全集须用三来源** | 契约修复 |
| §8 | 新增 5 个 env：`QD_TOOL_CONNECT` / `QD_PRESELECT_CATALOG_MAX` / `QD_PRESELECT_CAP_FOLD` / `QD_PRESELECT_SKILL` / `QD_PRESELECT_SKILL_TOOLS_MAX` | T7 + skill |
| §9 | 基线刷新（全量 **1045/4**、smoke **257/259**、工具面 101/15/86、技能 7 目录/3 可执行）；补全量跑法两条坑（`--ignore=del`、跑批期间不改文件） | 本轮实测 |

**未进正文但已登记的残留**：skill 目录 1,584 字符未压缩；LLM 技能选择未进 evaluator
权重回路（L2，`_rank_skills` 保留 fallback）；执行型技能 force_tools 补丁与声明
补位两条激活路径待合并；`get_capital_summary` 表格单位标注与数值不符（输出侧）。

---

## 附录 AB · F20 收口：能力层 doc 派生 + 导入红线守卫取回（2026-10-17，只登记不改正文）

> 署名: opencode · big-pickle（QuantDinger 会话）· 2026-10-17
> 出处: `tmp/agent_优化合并总账与修复方案_20261017.md`（F20）、`tmp/tool_layer_analysis_20261017.md`
> 纪律: 同附录 Z —— 正文历史数字**不擅改**（那是各轮改造时的实测快照），收口/漂移在此登记。

本附录关闭 / 变更正文三处（正文原文一律保留）：

| 正文位置 | 原文口径 | 2026-10-17 现状 |
|---|---|---|
| **D-9**（`:1921`：doc 全空 → `func_overlap` 分支永不命中） | ⬜ doc 仍全空（71/71） | ✅ **已收口（F20-①）** |
| **C-3**（`:2014`：P5 导入红线守卫随 P16 归档、现无守卫） | 🔴 现无守卫，重引裸名不会 FAIL | ✅ **守卫已取回（F20-⑤）** |
| **O-14** 触发条件（`:1724` / `:1791`） | 「工具面**破 120 个**时启动」 | ⚠️ **触发量纲已改（F14）**：由"工具**个数**"改为"schema **总字符数**" |

**① D-9 收口（能力层 doc 派生 · 单一事实源）**
`admission.json` 的 `doc` 字段从不手填（实测 0/68 条非空），而 `func_overlap.code_judge_pair`
的「文档共同词」分支要求 cap doc 非空 ⇒ 68 条能力该分支**永不命中**，域内让位只能靠名字清单
（不是语义）。修法 **不复制文本**（两份文本必然各自漂移）：`loader.load_admitted_meta` 新增
`_doc_from_entry`，显式 `doc` 优先、否则由人工 `review_note` 派生（截断 160，与工具侧 `_doc_first` 同口径）。
配套三件：① `fingerprint_inventory` 能力条目哈希**纳入 doc**（否则 `overlap_cache.json` 命中会掩盖修复）；
② 新增 `func_overlap.summarize_report` 问责摘要（`doc_missing` / `by_reason`），`load_or_build` 在
`doc_missing>0` 时 `logger.warning` ——「无描述」不再伪装成「无重合」（G4 问责半边）；
③ `admission.json` 顶层 `note` **append** 口径核对（entries=71 / admitted=68；历史「70 项」按纪律不擅改）。
守卫：`tests/test_v34_capability_overlap_unlock_20261017.py`（8 例）。

**② C-3 守卫取回（P5 导入红线）**
从 `del/agentcore_retired_20261013/tests/test_v6_import_modernize.py` 取回 **R2 / R3 / R5 / R6(+R6b)**
+ 行为回归（`chain.context_frame._default_sources()` / `chain.sampler._default_sources()`），
落在当前 `app/agent` 结构上：零裸名导入 / 零 sys.path 注入（白名单唯 `mimo_boot.py`）/ 单一 module
实例 / `modpath` 动态名解析规则。**丢弃 R1**（守已退役的 `app.agentcore`，目录不存在）
**与 R4**（legacy 目录不在 sys.path —— 已由 `test_v6_app_dir_syspath.py` 以子进程级覆盖，不重复造轮子）。
守卫：`tests/test_v35_import_redlines_20261017.py`（7 例，扫 145 个源文件）。

**③ O-14 触发条件量纲变更（F14 已落地，正文不动）**
正文 `:1724` / `:1791` 写「触发条件：工具面破 120 个」。F14 已把分级展开做进预选
（`preselect/tool_preselect.py`：`schema_chars_of` / `_preselect_tier_chars` / `tier_catalog_enabled`，
env `QD_PRESELECT_TIER_CHARS` 默认 60000，0/负=恒触发），触发判据由"工具**个数**"改判
"预选目录 schema **总字符数**"。理由（源码注释已固化）：成本真变量是字符数（token），与工具个数只是
弱相关（描述厚度差异大）—— ⚠️ 2026-10-18 订正：此处「工具 92→101」是**窄口径 92 对宽口径 101 的口径混用**，同口径下为 92→89；schema 49,507→75,299 同为口径混用（窄口径现为 51,572，见 §1.1 口径注）。
「工具没涨、描述涨胖」正是按个数触发的盲区。

---

## 附录 AC · 4c 收口：F15 上游契约收口 + F16 ToolResult 契约（2026-10-18）

> 署名: WorkBuddy 会话（ex_D2J9tfz2tgUO）· 2026-10-18
> 出处: `tmp/agent_优化合并总账与修复方案_20261017.md`（F15/F16）、`tmp/批4_剩余项实施总方案_20261017.md` §4
> 说明: 4c 代码 2026-10-18 00:23–01:04 由前一会话落地但**零登记**；本附录补登记 + 收红（2 个红测根因修复）。
> 纪律: 同附录 Z —— 正文历史数字不擅改；本附录登记的新结构（新文件/新字段）已同步进正文（§2 拓扑 / §7.2 / §9）。

**① F15-A 入口死代码（低风险）**
`run.py` 原「插 `app/` 目录 + nanobot 影子注释」已除（`app/nanobot/` 目录早已不存在，与 `app/__init__.py`
「本文件不得把任何目录塞进 sys.path」自相矛盾）；`gunicorn_config.py` 无任何 sys.path 操作；
`run.py` 仅剩「插自身目录（backend 根）」且注释已更正。守卫 `test_v36` 两例（入口不插 app/、不引用已删 nanobot）。

**② F15-B 上游契约收口（`upstream_compat.py`，135 行，零 app 内部 import）**
对 mimoagent 内部实现的访问原本散落 10+ 处、绝大多数 `getattr(obj, "字段", 默认)` 形态 —— 上游改名
**不报错、只拿默认值**（两个已踩实例：F10 cached 落库恒 NULL、F12 轮界压缩静默不触发）。
收口 5 类：`token_stats` / `cache_read_tokens` / `_do_compact` / `MIMOCODE_CORE_TOOL_NAMES` /
（`compaction_threshold_tokens` 是我方 config 字段，不属上游契约）。语义 = **探测 + 记痕 + 问责**：
缺失返 `None`/`False`/`()` + `_warn_once` WARNING + `contract_warnings()` 审计口 —— 不是兜底。
生产链已全改走：`llm.py:346`、`qd_aftercare.py:257/380`、`qd_budgeting.py:50`（`invoke_compaction`）、
`preselect_cooc.py`/`qd_config.py`（`core_tool_names()`）。守卫 `test_v36`（9 例）：AST 双形态
（`getattr/hasattr` 字符串字段 + 属性 Load）扫 `app/agent/**` 除 `scripts/`（探针脚本不在生产链）；
结构性 import（`MimocodeAgent`/`ToolOutput` 等）会响亮 ImportError，**不在收口范围**（写在守卫 docstring）。

**③ F16 ToolResult 契约（`metadata` 槽 + `from_raw` 工厂）**
`ToolResult` 原三字段（success/output/error），`output: Any` 同时承载结构化数据与模型文本
（`to_str()` 同字段转换）⇒ trace 记的 ≠ 模型拿到的。现：`metadata: dict = field(default_factory=dict)`；
`to_str()` **不序列化 metadata**；`_fn_adapter.py:108` 改走 `ToolResult.from_raw(result).to_str()`
并把 `result.metadata` 合并进 `ToolOutput.metadata`（上游侧本就分栏，我方跟上）。
守卫 `test_v37`（11 函数 / 23 例）：含 **13 样本逐字等价 oracle**（改造前后 `to_str()` 文本一致）——
动 101 个工具唯一执行出口的前提；另钉 tracing 两 stream 分工与 `trace_collector` 误称修复
（`AgentTracer` → 真实类名 `AgentTraceRecorder`）。

**④ 4c 收红：`test_v35` R3 守卫三机制恢复（2026-10-18，根因修复非兜底）**
4c 收尾重写 v35 时丢了三样（对照归档原件 `test_v6_import_modernize` R3 实证），把 10 个**正当**的
直跑引导误报为违规：① `_is_entry_script` 豁免（原件 `:203`）—— 8 个 `scripts/*.py` 恢复豁免；
② `__main__` 块**体语句**全收（原件 `ast.walk(node)`）—— `skill_brewer.py:734`（就在 `__main__` 里）恢复；
③ 「被 `__main__` 调用的函数体同属入口语义」（原件 `:210-219`，注释原话即 scanner 的
`_bootstrap_path()`）—— `scanner.py:50` 恢复。生产代码**零改动**（根因在守卫不在代码）。
另修 v35 docstring 归档引用带 `.py` 触发通用幻觉引用守卫（4b 踩坑项被 reintroduce；引用改不带 `.py`）。
新增 2 例钉死三机制（`test_main_block_ids_covers_three_entry_semantics` / `test_syspath_guard_exempts_entry_scripts`）。

**⑤ 回归基线（2026-10-18 实测）**
全量 pytest **1169 passed / 4 skipped / 0 failed**（1135@4b + v36 9 + v37 23 + 收红 2，计数闭合）；
qd_smoke **258/260 · 0 failed · 2 skipped**（`_fn_adapter` 改动零回归）。§9 已同步。

---

## 附录 AD · 批 4d：F26 执行范式统一（D1 抽 job_runner + D2 skill_run 作业目录）（2026-10-18）

> 署名: WorkBuddy 会话（ex_D2J9tfz2tgUO）· 2026-10-18
> 出处: `tmp/agent_优化合并总账与修复方案_20261017.md`（F26）、`tmp/批4_剩余项实施总方案_20261017.md` §5
> 用户裁定（总账附录 D）：F26 **只做 D1+D2**（D3「bridge 接看门狗」不做——bridge 是 2026-10-15 终态）。

**① D1：`app/agent/exec/job_runner.py`（新目录，单一事实源）**
- `kill_tree(proc)`：从 `chain/backtest_bridge.py` **原样移交**（Windows `taskkill /T /F`，
  posix `killpg`，失败回落 `proc.kill()`——回落理由见源码注释）。bridge 只留**委托 seam**
  `_kill_tree → kill_tree`：`tests/test_backtest_bridge.py` monkeypatch `B._kill_tree` 的接缝不变，
  删函数会让那个替身静默失效。
- `run_job(cmd, *, job_dir, timeout_s, stall_s, env, cwd, poll_s, check_rc)`：Popen（Windows
  `CREATE_NEW_PROCESS_GROUP` / posix `start_new_session`）→ 墙钟超时杀树抛 `TimeoutExpired`；
  停滞看门狗（新增）：作业目录**任何文件 mtime** 算进度信号（manifest 也是），超 `stall_s`
  未更新判死杀树抛 `JobStalled`；**空目录 = 无信号 ⇒ 明示退回墙钟**（logger.info，不静默）。
  返回 `(stdout, stderr, returncode)`；`check_rc=True`（缺省）时非 0 退出抛 `RuntimeError`；
  `check_rc=False` 把 rc 交还调用方 —— 供 **stdout 结构化错误通道**型子进程用。
  ⚠ 冒烟 B② 实锤的回归：skill_run 的 rc≠0 路径 stdout 仍是给模型的 ok=False JSON
  （"未知参数"带 `hint`/`report_guide` 重试指引），父进程必须照常解析；若由 run_job
  统一抛错，指引被吞成一句"启动失败" = 降智。run_skill 因此传 `check_rc=False`。
- env `QD_JOB_STALL_SECONDS`：全局提前杀旋钮，**缺省沿用调用方 timeout**（= 改造前墙钟语义）。
  ⚠ 单产物长作业设小了会误杀（模块头已警告）。
- skill_run 路径由此**首次获得杀树能力**——此前 `subprocess.run(timeout=600)` 超时只杀
  直接子进程，孙进程残留（TDX 心跳线程史）。

**② D2：`skill_run` 作业目录 + manifest（对齐 bridge 范式）**
- 父进程（`tools/skill_tools.py::run_skill`）：建 `tmp/skill_output/jobs/<ts>_<name>_<rand>/`
  + `manifest.json`（state=running、ts、timeout_s）→ 经 `run_job` 派活（env 传
  `QD_SKILL_JOB_DIR`）→ 终态回写 manifest（done/failed/timeout/stalled，ts 保持起始时刻）。
- 子进程（`scripts/skill_run.py`）：`touch_progress` 在**调用前后**各留一次进度戳；
  全量结果写 `<job>/result.json`（预览截断不影响全量）；`full_path` 指向它。
- 人工直跑（无 `QD_SKILL_JOB_DIR`）保持旧扁平输出 `tmp/skill_output/<ts>_<name>.json`
  —— 文档化直跑用法，不是兜底。
- `QD_SKILL_RUN_TIMEOUT`（缺省 600）替换原硬编码；返回字典新增 `job_dir` 键（可观测）。

**③ 未做（明示）**：bridge 侧不接看门狗（D3 用户裁定不做）；skill 作业**无 GC/TTL**
（旧扁平输出同样无 GC，非回归；bridge 的 `gc_jobs` 是长寿命审计件，语义不同，不硬搬）。

**④ 守卫**：`tests/test_v38_job_runner_20261018.py`（15 例）：kill_tree 委托+实现移交 AST、
停滞判死/不误杀、**真子进程**超时杀树（孙进程 finally 不执行 = 真被杀）、无信号明示退回墙钟、
bridge 结构六件未动、非 0 退出抛错 / `check_rc=False` 交还 rc、stall env 三态、
run_skill 建目录+三终态 manifest、**结构化错误通道透传**（冒烟 B② 回归防护）、
child 写 result.json/last_progress、无 env 回落扁平输出。

## 附录 AE · 批 4e：F18 qd_smoke 迁 pytest + F19 qd_bench CLI（2026-10-18）

> 署名: WorkBuddy 会话（ex_D2J9tfz2tgUO）· 2026-10-18
> 出处: `tmp/agent_优化合并总账与修复方案_20261017.md` 附录 G、`tmp/批4_剩余项实施总方案_20261017.md` §6

**① F18：qd_smoke 40 个函数级用例进 pytest（壳测试，一行不改 qd_smoke）**
- 新增 `pytest.ini`（markers：`slow`=qd_smoke 套件必须串行 / `integration`）。
- `tests/test_v30_qd_smoke_suite.py`：模块自省 `test_\d+_*` 清单（qd_smoke 新增 test_41
  自动跟上，无第二份名单）；PASS 切片拦截（`check()` 结果里有 False 即红，`[FAIL]` 明细
  随 captured output 呈现）；异常不吞；module 级 fixture 复刻 `__main__` 的 trace 自清。
- `tests/test_v31_qd_smoke_wrapper_20261018.py`（4 例）：marker 注册 / 壳覆盖全部模块用例 /
  注入 FAIL 壳变红 / 真子进程 `-m` 过滤（exit 5 vs 收集到）。
- ⚠️ **进程全局判据与外来污染**（全量首跑 2 红定位出的真问题，详见总账附录 G）：
  test_29①/test_30③ 是进程全局断言（脚本直跑 fresh 恒真）；pytest 全量里排前的文件
  （test_v9 函数内 import `exp_grind`、v32 收集期 import `qd_bench`）按 R3 入口脚本豁免
  把 `app/agent` 插进 sys.path。壳的处置：**导入期差集断言**（qd_smoke 自身链引入 legacy
  目录 ⇒ 收集期报错，P5 真回归绕不过）+ **每例前摘除外来条目**（还原 fresh 前提，
  广播一次）+ v32 改 fixture 延迟导入。生产代码零改动；掩盖面两条路都响
  （① 收集期断言 / 包内非入口模块插入走 test_v35 R3 全仓 AST 扫描）；脚本直跑仍是更严口径。
  **遗留**：6 个入口脚本（exp_grind/qd_bench/qd_prompt_eval/qd_dispatch_ab/weekly_panel/
  llm_probe）的 AGENT_DIR 模块级插入建议按 qd_smoke P5 同款清理——R3 豁免使其合法，
  故不属回归，列为下批候选。

**② F19：qd_bench CLI 扩展**
- `selftest` 子命令：内置 fixture（好/坏/缺项三档答案 + 标注对）六项判据——可分辨性 /
  确定性 / must 逐条可判（缺一项精确减 1）/ agreement 自比 100% / 容差内外可判 /
  无交集 n=0。零网络零外部依赖（改评分函数后先跑它；红了 = 标尺自己坏了）。
- `run --num-rollouts N`：`_max_rollouts()` 上限闸门（`QD_BENCH_MAX_ROLLOUTS` 缺省 5，
  非正/非法告警回落；N 超限**触服务前** exit 2 拒跑——fail-loud 防烧钱）；
  `_aggregate_rollouts` 总体/分项/逐任务三层 mean±std（单次分差先和噪声比）；
  逐轮各落一个 run（`_r{i}` 后缀，trend/diff/agreement 直接消费），聚合记录另存
  `runs/rollouts/`（trend/diff 不读：统计记录 ≠ 可比 run）。
- 纯函数 `agreement_rate(a,b,tol)->(rate,mad,agree,n)` 从 cmd_agreement 抽出（输出逐字不变）。
- 守卫 `tests/test_v32_qd_bench_cli_20261018.py`（13 例，覆盖方案 6.2 五条验收）。

**③ 回归（2026-10-18 实测）**：全量 pytest **1241 passed / 4 skipped / 0 failed**
（1184@4d + 44 + 13，计数闭合）；qd_smoke 脚本直跑 **258/260 · 0 failed · 2 skipped**（逐字基线）。

## 附录 AF · 批 4f：F21 标准对照臂 blackbox_runner（2026-10-18）

> 署名: WorkBuddy 会话（ex_D2J9tfz2tgUO）· 2026-10-18
> 出处: `tmp/agent_优化合并总账与修复方案_20261017.md` 附录 H、`tmp/批4_剩余项实施总方案_20261017.md` §7.1

**① 定位**：`backend_api_python/scripts/blackbox_runner.py`（scripts 侧跑批工具，**不进 CI**）。
把同一批能力任务分别喂给外部 blackbox 编码 agent（opencode/claude_code/codex CLI）与
主链 QD agent，用**同一把尺**（qd_bench.score_answer）打质量分——qd_dispatch_ab 回答
"分发通道值不值"（内生对照），本工具回答"我们和外部通用编码 agent 差多少"（外部基线）。

**② 复用不重写**（测试 `is` 断言钉死同一函数对象）：`qd_bench.load_tasks/score_answer`
（尺）、`qd_dispatch_ab._verdict`（判定）、`_build_service`/`_run_arm`（主链臂装配与
token delta 口径）。报告 schema 与 qd_dispatch_ab 同构；records 双臂槽位语义一致——
**dispatch 槽 = 被测方（外部 CLI），inline 槽 = 基线（主链 QD）**；质量Δ = blackbox - qd。

**③ 成本维明示不判**（`thresholds.cost_judged=false`）：CLI 不暴露 token ⇒ blackbox 臂
无 tokens 字段 ⇒ `_verdict` 成本比恒 0.0（`float(x or 0)` 机械结果，非"零消耗"）；
打印与报告一律「—（CLI 无计量）」。成本对照请用 qd_dispatch_ab。

**④ 输出**：preds JSONL（qd_bench preds 格式 ⇒ `qd_bench score --preds` 落 run ⇒
`diff`/`agreement` 消费）+ 报告 JSON（qd_dispatch_ab 同构，`--rejudge` 换阈值复判）。
缺后端（PATH 无可执行）⇒ [SKIP] + exit 2 明示，不是失败。

**⑤ 环境事实（2026-10-18 实测）**：Windows npm shim 是 `.CMD`，`shutil.which` 解析出
带扩展名全路径，而 subprocess 列表形式不过 PATHEXT ⇒ argv[0] 必须用 `which()` 返回值
（裸名 WinError 2）。本机 opencode 1.19.3 已装但无 provider 认证会挂起 ⇒ 按
`QD_BLACKBOX_TIMEOUT`（缺省 300）超时记臂失败（设计行为）。命令模板可 env 覆写
（`QD_BLACKBOX_CMD_<BACKEND>`，`{query}` 占位）。

**⑥ 遗留**：`TraceAdapter.emit` 写全局共享文件 `app/agent/traces/qd_agent_runs.jsonl`
无跨进程/半写保护——4f 开发期一个被杀的冒烟进程留下撕裂行，毒化 test_5/test_20 的
全量读取（数据已修复，生产码未动）。候选修法：O_APPEND 单 `os.write` 原子追加 /
按 run 分文件 / 读者容忍尾部撕裂。属审计路径结构性项，留待专门批次。

**⑦ 守卫与回归**：`tests/test_v39_blackbox_arm_20261018.py`（14 例）；全量 pytest
**1255 passed / 4 skipped / 0 failed**；qd_smoke 258/260 · 0 failed · 2 skipped。

## 附录 AG · 批 4g：F22 harness 口径对照方案 + 设计机检对账（2026-10-18）

> 署名: WorkBuddy 会话（ex_D2J9tfz2tgUO）· 2026-10-18
> 出处: `tmp/F22_harness口径对照方案_20261018.md`、`tmp/probe_design_drift_20261013.py`

**① F22 定位（只出方案不动码）**：上游 mimoagent 的 harness 三函数
（`save_traj` / `_fold_usage` / `rubric_judge`）经全仓检索**本仓零命中** ⇒ 不存在
"悄悄分叉"，只有"将来要对齐时按哪张口径表对齐"的问题。方案文档给出三张对照表
（token 统计 / 轨迹序列化 / 评分）与选型建议 **A（口径对照）**：把上游口径写成本仓
可复现的断言清单（T1–T8），逐条落地，而非搬函数或预埋适配层。B（搬函数）/C（预埋
适配层）不推荐的理由见方案 §5。

**② 已一致免对部分**：EvalNode 的 `total_tokens`/`cached_tokens` 含在内口径、to_dict
树、`VERDICT_SCORE`/`COUNTED_VERDICTS` 计分真源（`chain/schema.py`）与上游 reward
公式结构同构；差异集中在 usage 键名（claude_code 的 `cache_read_input_tokens`/
`cache_creation_input_tokens` vs codex 的 `cached_input_tokens` 且无 cache_creation）
与轨迹落盘形态，均已逐行登记出处（2026-10-18 实测）。

**③ 三个待裁点（转用户裁定，方案 §6）**：① 选 A 还是 F22 整体挂起；
② T8（EvalNode 增加 `schema_version`/`trajectory_format` 字段）是否同批做；
③ 上游 `_fold_usage` 的按后端 usage 键名差异，仅登记还是预埋适配层（方案建议仅登记）。

**④ 附带：设计机检全量对账（本附录登记，探针属 tmp/ 一次性工具）**：
`tmp/probe_design_drift_20261013.py` 实跑 99 项 **86 OK / 13 DRIFT** ⇒ 逐项对账
（chain 24 py、skills 7 目录、可执行技能 3、tools 35/finance 19、注册表 89=49+40、
必注入 11/按需 78、schema 51,572/4,315、`_plan_lint` 落点 qd_aftercare.py、
smoke 项数文内统一 258）后同步正文（§1.1/§2.2/§3.2/§3.4/§3.8/§3.13/§9 + 附录 Z
10-18 更新块）与探针硬编码基线，复跑 **99 OK / 0 DRIFT**。最大一条发现：2026-10-17
附录 Z 对齐时把**宽口径 101**（connect_state_counts，含 mimo 原生）与**窄口径 92**
直接相比，属口径混用；10-18 起正文一律以窄口径（探针可复现）为准，宽口径数留档。

## 附录 AH · F22 A 口径对照落地 + T8 序列化锚点（2026-10-18）

> 用户裁定（2026-10-18）：附录 AG 三个待裁点中的 ①②——选 **A 口径对照**、
> **T8 同批做**；③（上游 `_fold_usage` 按后端 usage 键名差异）按方案建议
> **仅登记**，不预埋适配层（零消费方的预埋 = 死代码）。

**F22 A = `tests/test_v40_harness_contract_20261018.py`（新文件，19 例）**
按 `tmp/F22_harness口径对照方案_20261018.md` §3 逐条落地 T1–T8 一致性断言：
T1 `cached_tokens ≤ total_tokens` / T2 缓存率 ∈ [0,1] / T3 非负 + None≠0 /
T4 `to_dict→from_dict` round-trip 幂等 / T5 取值域（timeframe 域唯一定源
`chain/label_spec.HOLDS`，不硬编码）/ T6 `score_answer` 与 `agreement_rate`
尺度 / T7 `VERDICT_SCORE` 值域 + 白名单（键集断言与 `test_v5_calib_feed`
合并，本文件补值域）/ T8 格式锚点。纯本地零网络；函数内延迟导入（4e 的
sys.path 污染教训）。**T1–T7 现网即绿**——口径不变量本就成立，本批是把
它们钉成断言（对照表的价值一半在"免对"，一半在"错了会红"）。

**T8 = `chain/schema.py` 序列化锚点（本批唯一生产码改动）**
- 新增格式级常量 `TRAJECTORY_FORMAT = "quantdinger-evalnode"` /
  `SCHEMA_VERSION = 1`（对齐上游 `save_traj` 的 `trajectory_format` 口径；
  取常量而非实例字段：同一进程所有节点共享同一形状）。
- `to_dict` 发射两键（`to_json` 同一出口）；`from_dict`：缺键 = T8 以前的
  dump，按当前版解析（向后兼容）；外来 `trajectory_format` / 更高
  `schema_version` / 非 int version 一律 **ValueError fail-loud**
  （禁兜底，同 `upstream_compat` 纪律）。
- **DB 层零影响**：`store.save_tree` 走显式列映射（UPDATE/INSERT 各约 40 个
  占位符），从不消费 `to_dict` ⇒ 无迁移、无 DDL 变更；两键只进序列化出口。

**附带根因修：`pytest.ini` 补 `testpaths = tests`**
落地时裸 `pytest` 从 rootdir 递归，把 `del/agentcore_retired_20261013/tests/`
（import 已退役的 `app.agentcore`）拖进收集 ⇒ 4 个 collection error 直接
Interrupted，酷似"全崩"。钉死收集范围后裸跑与 `pytest tests/` 同数
（1274，两种命令实测一致）；显式传路径时本项不生效，既有用法不受影响。

**回归**：全量 pytest **1274 passed / 4 skipped / 0 failed**（1255 + 19）；
qd_smoke **258/260 · 0 failed · 2 skipped**；设计机检 **99 OK / 0 DRIFT**。

## 附录 AI · F23 取数收口登记：agent 内部统一 + 专用并行（2026-10-18，用户裁定）

> 用户裁定（2026-10-18）：① **不加 AST 守卫钉死取数收口**——系统现状乱，
> `get_kline` 与读库各有优缺点，将来再调整；当前只做「**agent 系统内部统一**」。
> ② `market_cn/auto` 已有专用取数实现 ⇒ **自己写自己**，不强行融合，以后优化。

**§1 agent 系统内部取数盘点（2026-10-18 实测）**

| 链路 | 取数方式 | 复权 | 状态 |
|---|---|---|---|
| 追责判定 `resolver → evaluator._get_actual_return` | `CNStockDataSource().get_kline("1D", _need)`（窗口按交易日历算，`QD_EVAL_KLINE_MAX=500` 上限） | 门面出口 qfq | ✅ 门面 |
| C3P `p_base` | `chain/kline_feed.daily_bars`（v5 P2 收口模块，同发 `t` 日期串 + `time` 时间戳双键） | 门面出口 qfq | ✅ 门面 |
| 工具面 `agent_get_kline` / `_analysis_utils` | 门面 | 门面出口 qfq | ✅ 门面 |
| `skills/market-screener.fetch_kline` | **2026-10-18 已收口**：改走 `CNStockDataSource().get_kline("1D", limit=days)`（F23 改造，原直连 `db_market` writer + 自调 `unadj_to_qfq`）。`days`=根数契约直传 limit；返回 `time` 日期串形状不变（门面 int 时间戳在函数内显式转北京时区串）。对拍：tmp/fetch_kline_baseline_20261018.json + compare 脚本，8 股 × 2 窗口 **ohlcv 零差异**、行数 59→60/119→120（根数语义精确化，只增不减） | 门面出口 qfq | ✅ 门面 |
| 大盘 K 线 | `watchlist.predict.load_market_klines`（int 时间戳口径） | — | 独立口径（kline_feed docstring 已警示勿重复取） |

⇒ **T+N 回测/回评链（追责 + C3P）已统一走门面**；market-screener 直读库是
skill 全市场批量扫描的专用场景（`limit=0` 无截断 + 任意时间窗），与
`market_cn/auto` 同性质，按本次裁定暂列「自己写自己」，不并入门面。

> **2026-10-18 晚更新**：用户复议「500 只无压力 ⇒ agent 的所有 K 线调用接
> get_kline 没问题」，market-screener 的 `fetch_kline` **已收口**（改造与
> 对拍见上表该行与附录 AI §2b）。⇒ 至此 **`app/agent` 内部 K 线取数全部走
> 门面**，无例外；`market_cn/auto` 与 `app/watchlist`（大盘线）仍按裁定
> 各自专用，不融合。500 只压力账见 §2b（无结构性压力；扩展瓶颈 =
> 单标接口×N 次往返，批量接口属「将来再调整」）。

**§2 `get_kline` 历史段落能力实测（修正「取不到任意历史段落」的前提）**
`get_kline(symbol, tf, limit, before_time, after_time)` **支持时间窗**，且
1D/1W 内部收口保证「先按时间窗过滤、再按 limit 截断」（否则旧区间会被
截断掉）。限制仅在：`limit` 必配（缺省 300）、`limit=0` 全量不支持。
⇒ 「读库的优点」精确落在 **limit=0 全量扫描** 与**窗口自由**两点；
单标的带窗口的取数门面已覆盖。此差异登记，待将来架构调整时再统一。

**§2b `get_kline` 数据源与 500 只压力实测（2026-10-18）**
取数是**混合架构、DB 优先**：主路径 `_read_db` 读 `kline_1D_2026`（不复权
原始价，每只 limit=10000 全量）→ 盘中从 `realtime_snapshot` 拼当日 lastbar
（非交易日/盘后零查询）→ **仅当 DB 不够新**（缺最新交易日）才走远端 HTTP
慢路径，合并后写回 DB；出口统一 `unadj_to_qfq`（因子 `_mem` 缓存 5225 只，
命中零 IO）。⇒ 平时（盘后+库新）**纯本地**，只有数据缺口碰远端。
500 只盘后压力账（对账 market-screener 现状）：DB 查询同级（都是单标 ×500
次循环，**两边均无批量接口**——「读库优点=批量」不成立，实际优点是窗口自由）、
因子同函数同缓存、snapshot 盘后零查询；真差异仅三处且均非量级问题：
① `_read_db` 拉全量 vs market-screener 的 start/end 窗口（单只行数多）；
② 盘中多 500 次 snapshot 点查（轻）；③ 缺数据股触发远端补满+写库
（500 只中少数，fail-soft）——唯一能拉长墙钟的路径。⇒ **500 只规模无
结构性压力**；扩展瓶颈是「单标接口×N 次往返」，上到 5000 只/分钟级才需
`get_klines(codes[])` 批量接口，属「将来再调整」范畴。

**§3 复权口径（不变）**
门面双收口（1D/1W→`_finalize_1d`→`unadj_to_qfq`；分钟线→`_get_kline_intraday`
→`unadj_to_qfq`）；market-screener 直读后自调同一 `unadj_to_qfq` ⇒ 两条路
复权口径未漂。库表三层（kline_1D/1m/snapshot）为不复权原始价，禁当复权源用。

**§4 挂起不预埋（纪律）**
- 取数架构统一（门面 vs 读库的能力并集）：**将来再调整**，当前不预埋适配层。
- `market_cn/auto` 专用实现融合：**以后优化**，当前不动。
- 「用今天因子重算历史 T+N」类需求：立 as_of 因子时点口径后才可做
  （`unadj_to_qfq` 只有「当前因子」单口径；追责一判终态 + actual 快照随
  resolution 落库，已免疫因子日更）。

---

## 附录 AJ · EvalWorker 停摆自愈（B）+ 健康探针（C）（2026-10-18，用户裁定 B+C）

> 用户裁定（2026-10-18）：「回到 EvalWorker 线中，确认走 B+C 方式」。A/B/C
> 选项出处为本会话方案比选：A 运维层常驻（零代码）/ **B A+停摆自愈补丁** /
> **C B+health 探针**。用户选 B+C。

### 1 根因复核（先查证再动码）

- **EvalWorker 线已完整接线**（用户方案三部分全部验证成立）：scheduler
  `_post_market_batch`（TASKS，15:30）串行 backfill 1m→日档→龙虎榜/北向→
  1D→板块→自选股标签，末尾 `post_market_done.set()`；EvalWorker 线程
  （evaluator.py）等事件后 `auto_evaluate`（resolve_due_claims + weight_feed
  + report）→ `run_v5_collection` → `brew_skills`。cron_worker「残疾」证实
  （`qd_agent_cron_jobs` 零行），不用管。
- **真缺口①（B）**：flask 在 15:30 之后才起（宿主机几天没开/重启）时，
  scheduler **主循环**（`_scheduler_loop` 10s tick，scheduler.py:833-881）
  会照常补跑当日 `post_market_batch`（启动补跑路径刻意跳过它只为避开与
  mq-worker 的启动期导入竞争，主循环不跳过）；但 EvalWorker 按
  `_seconds_until_post_market()` 睡到**次日 15:30** ⇒ 事件被错过、当日闭环
  静默顺延，v5 情境帧（C 类不可重建）**永久丢失**。
- **真缺口②（B'，顺带根治）**：`post_market_done` 历史上**从不 clear** ⇒
  长跑进程从第 2 天起「等待盘后数据同步完成」恒跳过，15:30 评估与 backfill
  赛跑（靠 resolver 视界门② + 重试治理兜底不烧 claim，但违背设计意图）。
- **真缺口③（C）**：`_worker_health` 只在进程内 ⇒ 宿主不起时外部无从得知
  （10-16 15:54 后停摆 2 天无任何外部症状）。

### 2 落地内容（生产码：evaluator.py + tracing.py，零 scheduler 改动）

| 件 | 内容 |
|---|---|
| `_post_market_catchup_plan(now=None)` | 停摆自愈判定：`wait`（已过 15:30+交易日+批次未完成）/ `run_now`（批次完成但评估今日未成功、**且有历史成功证据**）/ `none`。证据门：无健康落盘或 `total_successes=0` ⇒ 不敢补评（`weight_feed` 是 EMA 慢调，双跑双步进；漏诊交给 C 探针暴露，不错算） |
| `_wait_post_market_done(timeout)` | 等事件 + **消费即清**（B'）。清在消费侧而非 batch 起始侧：后者与 15:30 准点 wake 有竞态。导入失败 ⇒ 按旧语义返回 True 继续并记 warning（C-1 事故纪律） |
| `_worker()` 循环 | 启动时判一次 plan：`wait` ⇒ 等事件（≤`QD_EVAL_WAIT_POST_MARKET_SECONDS`，默认 3600）替代睡到明日；`run_now` ⇒ 直接评估；自愈只生效一次后回归正常节拍 |
| `_persist_worker_health(extra)` | 每事件一行 JSONL 落 `traces/eval_worker_health.jsonl`（`AGENT_EVAL_HEALTH_FILE` 可改）；fail-soft，观测不成为新故障源 |
| `probe_worker_health(now=None)` | 只读 staleness 探针：上次成功 → 下一交易日 15:30 + `QD_EVAL_STALL_GRACE_HOURS`（默认 2h）仍无新成功 ⇒ `stalled`；从未成功按最后一条线日期同理（当天宽限前 `pending`）；文件缺失 `no_data`、无可解析行 `unreadable`；**容忍尾撕裂行**（对齐 TraceAdapter 遗留项的读者侧防护） |
| `get_worker_health()` | 合并探针字段（`stalled`/`health_status`/`health_detail`/`health_file`/`last_persisted_success_at`）；既有字段（含 smoke 判据 `last_accountability`）不回归 |
| `main()` CLI | `python -m app.agent.chain.evaluator --health`（stalled/unreadable ⇒ exit 1，宿主 down 可外部判活）/ `--catchup-plan`（自愈判定预演，只读） |
| `tracing.anchored_path(env, default)` | 路径锚定收口（第三处复用：trace/eval_dump/health 共用）；`_trace_file_path`/`_eval_dump_path` 改为委托，行为不变 |

**未做（有意）**：① EvalWorker **不自己跑** `_post_market_batch`——批次执行
权归 scheduler 主循环（用户要求「scheduler.py 中只有一个触发点」），自愈只
改「等不等」不改「谁跑」；② scheduler.py 零改动（主循环补跑行为已满足 B 的
前提，代码走查 + 逐行 trace 证实）；③ 启动补跑路径对 post_market_batch 的
跳过保持原样（避开启动期导入竞争是 C-1 同源风险，不该在本批动）。

### 3 测试与变异检验

- 新文件 `tests/test_v41_eval_worker_selfheal_20261018.py`（**27 例**，全函数内
  延迟导入）：B 判定 8 例（wait/边界 15:30:00/未到时刻/非交易日/今日已完成/
  run_now/无证据 none/从未成功 none）+ B' 4 例（置位即消费且清/超时返回 False
  不冒充就绪/等待期间被 set/导入失败按旧语义）+ C 13 例（落盘形状/fail-soft/
  探针 ok/stalled/pending/从未成功/尾撕裂/no_data/unreadable）+ 接线守卫 +
  进程内视图合并 + CLI exit 码 + anchored_path 2 例。
- **变异检验 4/4 有咬合**：① 触发时刻 `<`→`<=`（边界例红）；② 去掉消费即清
  （2 例红）；③ 去掉 run_now 证据门（2 例红）；④ 探针停判据反转（7 例红）。
- **回归**：全量 pytest **1301 passed / 4 skipped / 0 failed**（1274+27 闭合）；
  qd_smoke **258/260 · 0 failed · 2 skipped**（逐字基线，未改一行）；
  设计机检 **99 OK / 0 DRIFT**。

### 4 遗留（登记不动）

- **宿主常驻仍属运维层**（A 的议题）：B+C 让「起了之后」自愈且可见，但
  「根本不起」只能靠外部监控消费 `--health`（exit 1）或进程守护。
- 6 个入口脚本 AGENT_DIR 模块级插入清理；TraceAdapter.emit 跨进程/半写保护
  （本批只在读者侧容忍，写入侧原子追加仍未做）。

### 5 配套复核结论（2026-10-18，用户追问 P1/P2）

连真库复核脚本见 `tmp/verify_two_problems_20261018.py`：

- **P1（auto 策略 + agent 链路完整且正常）：成立。** 接线点全部就位——
  `reconcile_startup`（app/__init__.py:467-468）、`start_eval_worker`（:475）、
  链节点 auto_evaluate/run_v5_collection/resolve_due_claims/weight_feed.feed/
  calib_feed 均可导入；本附录 B+C 自愈钩子 `_post_market_catchup_plan()` 判定
  正确（12:13 早于 15:30 ⇒ `mode=none`）。「运行正常」依赖宿主常驻（运维层，
  见 §4 遗留①），B+C 已让起后自愈 + 外部可见。
- **P2（CalibFeed Δp=0）：根因已修，Δp=0 本身非故障，勿误读为「经验库无效」。**
  真库现状 resolutions=188 / pending=205 / decisions=209；校准 n_samples=20、
  n_clusters_total=8、门槛 30 ⇒ 0 格达门槛、全出先验、Δp=0。结论：
  1. Δp≡0（簇<30 只出先验）是 calibration.py / aggregator.py 头注 / §817 明定的
     **冷启动设计行为**，把噪声当信号才是灾难——故「经验库无效」是误判。
  2. 数据管道未断：pair 由 `c3p.py:437` 推理时调 `record_pair()` 每日生成，
     `data/pairs/pairs_2026-10.jsonl` 已 128 条（10-13→10-18 连续）。
  3. 128 条 pair **全部 condition_key=`down|low`**（9 格校准空间仅 1 格填充，
     regime×vol_bucket 条件化所致，余格待市场轮动）；即便该格仅 8 簇 < 30。
  4. pending=205 但 resolver 跑出 due:0 属正常：`query_due_claims` 还要
     `due_date<=今天`（T+N 交易日未走完），claim 逐日成熟。
  5. 闭环：B+C 根治「宿主停摆→resolver 断更」；Δp 转非零只需 `down|low` 跨 30
     簇，约 1-2 周每日驱动（B+C 保驱动）即自愈，非代码缺陷。
- **附带修正**（防误判死代码）：qd_smoke:2446 旧注「`aggregator.record_pair()`
  生产零调用方」已过时（c3p.py:437 在调）→ 改为标注过时；test_40 重跑 1 passed。

### 6 待办（用户裁定暂缓，2026-10-18）：skill 权重硬反馈未落地

复核发现（连真库）：问责闭环产出的权重分两层，效果相反——
- **domain 层**（闭环直接产物，finance）：已被 `weight_feed.feed()` 真实慢调
  （weight=0.4074、win_rate=0.4091、sample_count=110、last_updated 2026-10-16，
  10-16 后随宿主停摆中断，B+C 已自愈）→ 但其**唯一调用方是 `weight_hints.hint_text`**
  （软提示文本），全仓**无** `weight_of("domain",...)` 的硬乘子调用；
- **skill 层**（硬乘子 `qd_service._rank_skills` 的 `sc×(0.5+0.5×w)`）：真库 5 行**全 1.0**
  （写侧纪律 `n<10` 恒 1.0，样本未攒够）→ 硬反馈暂未生效，排序纯靠词典分。
- **文档/代码偏差**：`weight_feed.py:12` 与 `evaluator.py:968` 注释称 domain 权重
  「供技能排序」，但代码里 `_rank_skills` 只吃 `layer='skill'`，domain 根本没进硬排序。
- **裁定**：该问题暂缓，先记录；skill 还有更大的"闭环无限生成 skill 拖垮预选"问题
  优先处理（见后续讨论 / 待落实施计划）。本 § 仅留痕，不在此批动码。

---

## 附录 AK · 阶段 3：技能 Top-K 渐进披露 + 可见性兜底 + 单一字符预算 + 受限探索位（2026-10-19）

> 出处：`tmp/skill_system_rework_implementation_plan_20261018.md` §5/§14.1/§14.2/§14.4/§15.2
> （该方案由用户裁定「无人值守完整实施」；阶段 0/1/2 报告见
> `tmp/skill_rework_phase0_baseline_20261019.md` 与本批总账）
> 实施报告：`tmp/skill_rework_phase3_topk_20261019.md`

### 1 根因（阶段 0 实测）

技能目录进预选（2026-10-17）后**全量序列化**：7 技能 1678 字符、每技能 +94c
线性增长；自动酿造可持续增长（容量治理阶段 1 已建）⇒ 目录成本无上界。
同期实锤旧 `layer='skill'` 排序链已死（权重全 1.0 且 n=0、键名错配）——本阶段
只摘**候选排序消费**的前提因此低风险（§14.3）。

### 2 落地（生产码）

| 件 | 内容 |
|---|---|
| `preselect/candidate_index.py` | `QD_PRESELECT_SKILL_TOPK`（默认 4）统一旋钮；`rank_skills_scored`（eligible 排序真源，`rank_pools` 委托）；探索位机制 `explore_ttl_days`/`_EXPOSURE`(OrderedDict+锁)/`select_explore` |
| `preselect/tool_preselect.py` | `_SKILL_CATALOG_HEAD` 共用段头；`_SKILL_POINTER`（§14.1 兜底：计数 + list_skills()/read_skill() 路径 + 禁编造，不列名）；`build_skill_catalog_topk` **单一入口**（k≤0 内部委托旧 `build_skill_catalog`，回退逐位一致）；`preselect_catalog_chars` + `_PRESELECT_FIXED_CHARS`（§14.4 单一预算）；F14 三函数 docstring 补口径边界 |
| `qd_preselect.py` | `_maybe_preselect_tools` 接单一入口；`report["skill_catalog"]` 记 `mode/topk/total/size/shown/regular/hidden/chars/explore/funnel`；新增 `report["preselect_chars"]` 影子观测 |
| `chain/skill_registry.py` | `recent_published_skill_ids(days)`：探索资格真源（`qd_skill_registry.created_at` 口径，修订不刷新资格；参数化天数；DB 不可用 ⇒ None ⇒ fail-closed） |

### 3 行为契约（测试钉死，18 例 + 变异 7/7）

1. **Top-K 封顶**：K=4 = 3 常规位 + 1 探索位；段内技能行数恒定，与技能总数
   脱钩（治 +94c/技能）。真实数据探针：分析600519 1678→1143（−32%）、
   跑回测 1678→403（−76%），四查语义首位全对（`tmp/skill_rework_phase3_topk_20261019.md` §3）。
2. **可见性兜底（P14/§14.1）**：截断后指针告知「另有 N 个可用技能」+ 发现路径
   + 禁编造；`list_skills()` 全集不缩；未展示技能不得出现在段内（防照抄幻觉）。
3. **单一字符预算（§14.4）**：`preselect_catalog_chars(工具目录, 技能段)` =
   两者 + 固定模板骨架（system + user 空槽）；**不含量身加载的技能正文**；
   不新增平行技能字符阈值，`QD_PRESELECT_TIER_CHARS` 仍是唯一阈值 env；
   `schema_chars_of` 保持工具 schema 专用口径（F14 冻结），二者分工写进 docstring。
4. **受限探索位（§14.2）**：候选 = eligible（active + 过 `QD_SKILL_MIN_SCORE`）
   ∧ TTL 内新发布（registry；DB 不可用 ⇒ 不探索）∧ 未在曝光窗口内曝光
   （进程级轮换簿记；同一技能不得重复获得无限优先级）。探索**不降低门槛、
   不强制 planner 的 skill 结果、不视为成功使用**；不合格 ⇒ 空置不填充。
5. **空池不填充（§15.2）**：无达标技能 ⇒ 无技能行、指针保留、允许 planner 输出
   null；长尾经发现兜底可达。词面门槛含入边界（恰好 2 命中算达标，与
   `_SKILL_INJECT_MIN` 注入门槛同语义）。
6. **回退铁律**：`QD_PRESELECT_SKILL_TOPK=0` ⇒ 与 2026-10-19 前逐位一致；
   `QD_PRESELECT_SKILL=0` ⇒ 整段不出现（v17j 守卫不回归）。

### 4 职责切分（v6 拆分守卫联动）

`qd_preselect.py` 因接线涨到 614 行触 `≤600` 单职责预算 ⇒ 将
`PRESELECT_DOMAIN_CN`/`preselect_additions`（预选域词汇表）迁入 `preselect` 包
（纯搬迁零行为变化），现 589 行；消费方 `qd_tool_face`/`test_v17c` 导入路径随迁。

### 5 测试与回归

- 新守卫 `tests/test_v43_skill_topk_preselect_20261019.py`（18 例：封顶/兜底/
  预算/探索轮换与守门/不强制选择/空池/边界/SQL 形状契约/接线 AST/影子字段）。
- 变异检验 **7/7 全杀**（`tmp/skill_rework_phase3_mutation_20261019.py`）。
- 全量 pytest **1374 passed / 4 skipped / 0 failed**（1356+18 闭合）。
- 既有调整透明登记：v17j 三例夹具描述同型化（薄描述不过词面门）+ 清 env 补删
  Top-K 三旋钮；v42 env 更名；v17c 导入随迁。

### 6 已知边界（登记不动）

- 快路由（T5，2026-10-16）命中时整段不跑 LLM 预选 ⇒ 技能选择回落 prefetch
  关键词链；既有取舍，如要改需单独评估（省 3k token vs 语义选技能）。
- 描述 60 字符截断沿用 `_one_line` 既有口径（全量路径同样截断）。
- 迁移 `agent_v7_skill_registry.sql`：**2026-10-19 06:49 已应用**（`tmp/apply_skill_migrations_20261019.py`，
  含插验删写路径冒烟）。应用前 lifecycle/版本/探索资格走 fail-open/fail-closed
  软化路径（设计内）；应用后探索位自动生效。人工技能仍不强制入注册表
  （`get_active_version` 无行 ⇒ 空版本，事件链按 fail-soft 记录）。

### 7 阶段 4 预告

事件链 `qd_skill_selection_events`（候选/选中/注入/执行分状态 + 版本冻结 +
trace 关联）；漏斗六阶段分开统计，**零曝光/曝光未选中不计负向样本**；归因
纪律（单技能明确归因才计）+ 15/30 样本门槛 + 幂等聚合；先影子不换生产排序。

---

## 附录 AL · 阶段 4：技能反馈事件链（选择事件 + 版本级反馈 + 归因纪律）（2026-10-19）

> 出处：`tmp/skill_system_rework_implementation_plan_20261018.md` §6/§8/§14.2/§15.4
> 实施报告：`tmp/skill_rework_phase4_events_20261019.md`
> 变异检验：`tmp/skill_rework_phase4_mutation_20261019.py`（8/8 全杀）

### 1 根因（阶段 0 实锤）

技能效果数据此前的三条通道全部不可用或口径错：旧 `qd_agent_weights
layer='skill'` 权重全 1.0 且 n=0（2026-10-19 实测）、键名错配（阶段 3 已证）；
案例库 `qd_agent_cases` 是链路级不区分技能；没有任何机制回答「这个技能被
选中后，**真的跑了吗？跑得对吗？」——「被召回」不等于「被使用」，
「被使用」不等于「用对了」。缺一条分状态、可归因、幂等的事件链，
后续任何软重排/自动调权重都是拍脑袋。

### 2 落地（生产码）

| 件 | 内容 |
|---|---|
| `migrations/agent_v8_skill_events.sql`（新） | `qd_skill_selection_events`（五态 + 候选快照 JSONB + 版本冻结 + trace root + label/exclusion_reason）+ 3 索引；`qd_skill_feedback`（(skill_id, version) PK + 计数 + weight + uncertainty + policy_version）。**2026-10-19 06:49 已应用**（运行日志报 `qd_skill_selection_events 不存在` 即应用前症状；fail-soft 兜住请求不阻塞，应用后事件链/反馈读写自动生效） |
| `chain/skill_events.py`（新，577 行） | 事件链唯一模块：record_selection / mark_injected / mark_run_outcome / finalize_label / ingest_trace_labels / aggregate_feedback / weight_of / feedback_snapshot / funnel_report + CLI |
| `qd_service.py` | `_run_sync`：preselect 后 `record_selection`（候选快照 + 选择时冻结版本，event_id 挂 `agent._skill_event_id`）；prefetch 后 `mark_injected`（实际注入 ≠ planner 点名） |
| `qd_aftercare.py` | `_intake_accountability` 末尾 `mark_run_outcome`（executed = injected_skill_id ∈ 本 trace 技能节点名集合） |
| `chain/evaluator.py` | 扫描查询加 `root_id` + `skill_node_count`（归因判据进 SQL）；行循环 `ingest_trace_labels`；`update_weights` 收口 `aggregate_feedback` |

### 3 行为契约（测试钉死，33 例 + 变异 8/8）

1. **事件分状态**（§6.2）：候选/选中/注入/执行/标签五态各自独立；**注入 ≠
   执行**（trace 出现该技能节点才算跑过）；选中版本在**选择时刻冻结**
   （registry active_version，后续文件变更不改写历史）。
2. **归因纪律**（§6.3）：只有「唯一注入 + 实际执行 + 单技能节点」的事件才计
   样本；多技能协作 ⇒ `unattributable`（排除，**不分摊、不猜测**）；
   `correct=None`（未成熟/neutral）⇒ `pending`；`pending/undecidable/
   data_missing/interrupted/infra_failure` **不计失败**；**零曝光/曝光未选中
   不是负向样本**（§14.2：漏斗六阶段分开统计）。
3. **first-wins 标签**：`WHERE event_id=%s AND (label='' OR label=%s)`——
   T+N 重跑/重复成熟不改写已成熟标签（幂等第一入口，防 worker 重跑翻转）。
4. **聚合幂等**（§6.4）：按事件全量重算（event_id 天然去重，可反复跑）；
   只统计 `injected ∧ executed`；排除态进 `excluded_counts` 与样本分离。
5. **权重公式**（§15.4）：`score=(correct+0.5×partial)/n`、
   `confidence=n/(n+K)`（K=门槛 15）、`w=1+(score−0.5)×2×confidence`，
   夹 `[0.9, 1.1]`；**低于门槛恒 1.0**（排序与无反馈基线一致）；
   **版本隔离**：新版本无样本回中性，不继承旧版本。
6. **唯一读口 + fail-soft**（§6.5）：`weight_of()` TTL 缓存 60s + 失败/无行/
   空 id ⇒ 中性 1.0；DB 不可用/表未建 ⇒ 全链 no-op 不抛不阻塞。
7. **三分离**（§6.1）：`qd_skill_feedback` 与案例库、domain 权重、旧
   `qd_agent_weights layer='skill'` 不混算、不互相读取；本阶段**只写影子
   统计**，生产排序不变（阶段 5 才消费）。

### 4 漏斗口径（§14.2，六阶段分开统计）

`eligible_but_not_exposed`（candidates 中 exposed=False）/
`exposed_not_selected`（曝光未成为 selected/injected）/
`selected_not_injected` / `injected_not_executed` / `executed_pending` /
`executed_labeled`，外加排除原因分组。判据源：阶段 3 的 `meta.candidates`
完整快照（含落选 eligible——`exposed` 标记即漏斗第一段判据）。

### 5 变异检验与两条「假绿」教训（8/8）

首轮 3 项 SURVIVED，根因都不是生产码而是**守卫自身假绿**：

1. **假 DB 不得自带与生产 SQL 重合的业务规则**：内存假 DB 的 label 路由
   自带 first-wins、聚合扫描自带 injected∧executed 过滤 ⇒ 生产 SQL 的
   守卫被摘后假 DB 仍在把关，变异穿不透。修法：假 DB 改**忠实代理 SQL
   文本**（守卫子串在才生效），并补行为判据（注入+已标签但未执行不得进
   样本——生产 SQL WHERE 是唯一防线）。
2. **AST 接线守卫必须查调用位置而非字样**：`None and f(...)` 字样仍在、
   永不执行，纯文本断言恒绿。修法：`_live_calls` 收 Call 节点 + 祖先链，
   校验「存在 + 不在 BoolOp 短路位 + 最近语句是 Expr/Assign」。

> 教训意义：「守卫恒绿」比没有守卫更坏（给人虚假安全感）。凡夹具/断言
> 与生产语义重合处，都要让生产变异能穿透——这一条已按项目
> 「判死代码/守卫反直觉」经验库同型入账。

### 6 测试与回归

- 新守卫 `tests/test_v44_skill_events_20261019.py`（33 例，见 §3）；
  `test_v43` 接线期补 1 例候选快照契约（18→19）。
- 变异检验 **8/8 全杀**（M1 executed 恒真 / M2 first-wins 摘除 / M3 多技能
  排除摘除 / M4 门槛摘除 / M5 限幅摘除 / M6 聚合过滤摘除 / M7 TTL 摘除 /
  M8 evaluator 接线摘除）。
- 全量 pytest **1408 passed / 4 skipped / 0 failed**（1356+19+33 闭合，
  `tmp/pytest_phase4_final_20261019.log`）。

### 7 已知边界（登记不动）

- 迁移未执行期间：事件链全 fail-soft no-op、聚合/漏斗空榜（设计内；
  应用后自动生效，无代码变动）。
- `weight_of` 未接入排序；`qd_service._rank_skills` 对旧 `layer='skill'`
  的消费原样保留（三分离）；partial 标签 v1 恒 0（标签源只有 trace correct
  布尔，公式预留）。
- 归因依赖 `collector._skill_nodes` 与 evaluator 查询同款口径（root 下
  layer='skill' 节点计数），两处 fail-soft，挂了只丢影子数据。

### 8 阶段 5 预告

`weight_of()` 接入技能池排序：基础分保留、池内轻量重排；摘除
`qd_service._rank_skills` 对 `layer='skill'` 的旧排序消费（旧治理链保留
只读）；冷启动 1.0 恒等；影子→灰度开关；排序 trace 记基础分/反馈权重/
样本数/版本/最终分。

---

## 附录 AM · 阶段 5：软重排灰度与权重拆分（新反馈唯一读口入池 + 旧排序读口摘除）（2026-10-19）

> 出处：`tmp/skill_system_rework_implementation_plan_20261018.md` §9 阶段 5 / §14.3 / §15.4 / §11
> 实施报告：`tmp/skill_rework_phase5_rerank_20261019.md`
> 变异检验：`tmp/skill_rework_phase5_mutation_20261019.py`（8/8 全杀；
> 阶段 3/4 变异复跑 7/7、8/8 无回退，合计 23/23）

### 1 根因（阶段 0 实锤 + §14.3 裁定）

技能效果反馈此前只有旧 `qd_agent_weights.layer='skill'` 一条路，且已实锤为
死链（权重全 1.0 且 n=0、键名错配）——`_rank_skills` 的乘子恒 1.0，白占一次
快照查询。§14.3 裁定：新 `qd_skill_feedback` 是技能候选排序的**唯一反馈
来源**；接管排序后摘除旧读口，避免排序双账本；旧治理链（evaluator 写入 /
skill_brewer.maybe_revise / weight_hints 其余三层）在消费者迁移完成前保留。

### 2 落地（生产码）

| 件 | 内容 |
|---|---|
| `preselect/candidate_index.py` | `feedback_rank_enabled()`（`QD_SKILL_FEEDBACK_RANK` 默认开，可一键回退）；`apply_feedback_rerank(eligible)`：`final = base × weight_of(skill_id, version)`，(final, base, name) 降序，**只调序不过滤**，返回 `(list, {enabled, would_reorder, weights})`，每候选 `rank_metadata["feedback"]={weight,samples,final,applied}` |
| `preselect/tool_preselect.py` | `build_skill_catalog_topk` 接线（②b 步）：`meta["feedback"]` + `candidates` 快照补 `fb_weight/fb_samples/final_score`——排序 trace 五要素（基础分/反馈权重/样本数/版本/最终分）齐备，§14.3 可审计 |
| `chain/skill_events.py` | `feedback_detail()` 诊断读口（weight+样本+policy，与 weight_of 同表同 TTL 缓存）；`weight_of` 改委托 + **读侧限幅**（写侧已夹，读口再夹 = 纵深防御） |
| `qd_service.py` | 删 `_skill_weight`（全仓唯一 skill 层排序消费）；`_rank_skills` 去乘子改 2 元组 `(分,名)`、回归纯确定性；调用方随改；注释/docstring 登记改制 |
| `scripts/qd_smoke.py` + `agent差距与改进路线.md` | `test_39` 由 G 乘子五断言改制为摘除后四不变量；路线文档 G 节补换链注记 |

### 3 行为契约（测试钉死，13 例 + 变异 8/8）

1. **唯一反馈来源**：Top-K 池是技能候选排序的唯一反馈消费点；`_rank_skills`
   （关键词回落）零反馈、纯确定性——守卫查调用级+导入级（含别名回接），
   旧 `layer='skill'` 读口不得以任何形式回接。
2. **冷启动恒等**：无行/低于 15 样本/DB 不可用/读取异常 ⇒ 权重 1.0 ⇒ 序与
   分量逐位一致（安全性由构造保证：门槛 + 限幅 + 只调序不过滤）。
3. **池内轻量重排**：final = base × weight；eligible 集合、注入门槛
   （`QD_SKILL_MIN_SCORE`）、探索位资格全不变；低权重技能可被挤出常规位
   但**仍在 candidates 快照**（漏斗判据不丢）；并列按 (final, base, name)
   确定性裁决。
4. **可关闭灰度（§11）**：`QD_SKILL_FEEDBACK_RANK=0` ⇒ 与阶段 3 纯词面
   逐位一致；`would_reorder` 影子判据两种状态都算——启用前后排序差异可对照。
5. **读侧限幅**：`weight_of` 返回恒在 [0.9, 1.1]（写侧夹 + 读口夹，幂等）。
6. **旧治理链保留**：weight_hints/evaluator/skill_brewer 不因摘除改动
   （守卫直接断言其存在与写入）。

### 4 两条「假绿/假红」教训（入经验库）

1. **tie-break 测试的名字序必须与 base 序反向**：同向时「按 base 降序」与
   「按名字升序」结果重合，断言无鉴别力（P3 首轮 SURVIVED）。排除名字序
   假象必须构造性排除，不能靠巧合。
2. **AST 守卫的匹配口径必须与变异改写口径同精度**：① 别名回接
   （`import weight_of as _whw`）穿过调用名黑名单 ⇒ 必须同时查
   `ImportFrom` 的 (module, name)；② 相对导入的 `ImportFrom.module` 属性
   **无前导点**（`"chain.weight_hints"`），子串匹配假绿 ⇒ 必须 `endswith`。
   与阶段 4 两课（假 DB 不带业务规则、AST 查调用位置）同型入库。

### 5 测试与回归

- 新守卫 `tests/test_v45_skill_feedback_rerank_20261019.py`（13 例）；
  v44 补 2 例 + 假 DB 路由适配（35 例）；v6 mock 2 元组化；qd_smoke 40/40。
- 变异 23/23（阶段 3：7/7；阶段 4：8/8；阶段 5：8/8）。
- 全量 pytest **1423 passed / 4 skipped / 0 failed**（1408+13+2 闭合，
  `tmp/pytest_phase5_final_20261019.log`）。

### 6 已知边界（登记不动）

- 迁移未执行 ⇒ 权重恒 1.0 ⇒ 软重排当前与基线逐位一致（设计内）；应用且
  ≥15 样本/版本后自动生效。
- 关键词回落路径（快路由/预选关/LLM 返 null）暂无反馈影响——单一反馈真源
  的取舍，阶段 6 按数据决定是否扩展。
- partial 标签 v1 恒 0；`weight_of` 空版本读 = 最新一行（池内用 active_version）。

### 7 阶段 6 预告

检索增强按数据决定：description 词面召回不达标才建离线意图手册/语义索引；
不把在线 LLM 生成作默认检索路径；回退路径与索引版本可审计。

## 附录 AN · 工具面静默恢复事件登记（2026-10-19 发现；用户裁定：分支 A 保留恢复）

> 出处：skill 改造收尾时跑设计机检（`tmp/probe_design_drift_20261013.py`）
> 报 7 项 DRIFT，逐项对账后定位到本事件。发现时按"不回退、不洗白"处置，
> 2026-10-19 用户裁定**分支 A（保留恢复）**后正式化，本附录即登记依据。

### 1 事件

2026-10-18 17:02（本地时间）`app/agent/tools/finance/` 目录发生一次**无任何
记录**的文件恢复：`indicator_tools.py`（mtime 2026-10-13 22:28）与
`backtest_tools.py`（mtime 2026-10-13 18:00）两个**已于 2026-10-16 退役**
的模块以**旧版原样**重新出现在目录里，工具面随之 **49 → 55**（+6 工具：
`list_indicators` / `get_indicator_params` / `run_indicator_signal` /
`indicator_analysis` / `run_backtest` / `get_backtest_history`），注册表
**89 → 95**，schema 全量 51,572 → 55,977 字符，finance py 19 → 21。

### 2 证据链（为何判定"无记录的外部恢复"）

1. **目录时间戳**：全仓同窗口（16:30–17:40）只有 `tools/finance` 一个目录
   mtime 变动；两个文件自身 mtime 均为 10-13（退役前）⇒ 是**保留时间戳的
   文件级恢复**（mv / cp -p / 资源管理器复制），不是新写代码。
2. **无会话记录**：WorkBuddy 会话记录（10-16 退休会话、10-18 对账会话）
   在该时段零工具调用，全文无任何 mv/cp/Write 这两个文件的记录；opencode
   存储无 10-18 项目会话痕迹。git 类操作会刷新 mtime，可排除。
3. **内容为旧版原样**：docstring 与代码均带 10-13 前的形态（无退役标注、
   无版本化改造痕迹），排除"借恢复之名做新版本"。
4. **与已登记决定矛盾**：10-16 退休是 documented decision（§2.2 注释、
   附录 Z 10-18 更新块、`_provider.py` 摘名表注释、`tool_preselect.py`
   域词典注释、qd_smoke test_30 沿革块五处互证），恢复无对应新决定。
5. **现状副作用**：`_provider.py` 注释"module 不在扫描树"与
   `tool_preselect.py`"不再注册/已下线"两处注释**已与代码事实相反**
   （零名单扫描规则下两模块在树内、6 工具在面内）——不修则误导后人，
   故本附录登记时同步加了"待裁定"现状标注（见 §4）。

### 3 影响面（实测）

- 6 个工具**仅在按需通道可达**（search_tools / list_tools / activate_tools）；
  域词典补位表（`tool_preselect.py`）未含它们 ⇒ 不进必注入、不进域兜底，
  本轮预选注入面不变。实际代价 = 注册表 +6 条目、schema +4,405 字符。
- 与替代件重复：`run_backtest`/`get_backtest_history` vs
  `agent_backtest_strategy`/`agent_backtest_svc`（回测桥双泳道）；
  `run_indicator_signal`/`list_indicators` vs `technical_analysis`
  （市场指标口径；用户指标策略口径 technical_analysis 未覆盖，10-16 退休时
  记为"无替代直接退役"）。
- 测试面：全量 pytest 1423/4/0、qd_smoke 40/40 均不因恢复变红
  （smoke 只有 ≥87 下限，无"退休工具不得在面"断言）。

### 4 本次处置（推荐方式 → 用户裁定 A 后正式化）

发现时按"不决点先分析后按推荐方式实施"：**不回退文件**（恢复可能有意，
回退属需用户拍板的大变动），也**不静默洗白**——记录同步到现状并全处标记。
2026-10-19 用户裁定**分支 A（保留恢复，正式登记）**，随后正式化：

1. §1.1/§2.2/§3.2/§9 数字同步为 95/55/21/26/55,977（本节即为出处）；
2. 探针基线同步（A1/A3/A6/B1/B2/B5/B7），复跑 99 OK / 0 DRIFT；
3. `_provider.py` 与 `tool_preselect.py`（两处）的"待裁定"标注已改写为
   **正式状态说明**：模块在面内、摘名项保持不登记、退休陈述标注为历史；
4. 本文口径注（§1.1）与 §2.2 树注的"待裁定"字样随本裁定更新为已登记。

### 5 用户裁定与后续清单

- **裁定（2026-10-19）**：**分支 A——保留恢复，正式登记**。`indicator_tools`
  4 工具 + `backtest_tools` 2 工具维持在工具面内（仅按需通道可达，域词典
  未纳管）；10-16 退休决定在本附录范围内被用户裁定推翻，相关注释的历史
  陈述保留但标注"已被裁定推翻"。
- **分支 B（回退退休）存档不执行**：若日后再要退休，按"移 `del/` 归档 +
  README + 本文与探针基线回退 89/49/19/24/51,572"执行，并同步本附录。
- **后续评估（未定时，属独立任务）**：
  ① 6 个恢复工具与替代件的去留——`run_backtest`/`get_backtest_history` vs
     `agent_backtest_strategy`/`agent_backtest_svc`（是否重新摘名）；
     `run_indicator_signal`/`list_indicators` 等 4 个 vs `technical_analysis`
     （是否纳管 trend 域词典，注意用户指标策略口径后者未覆盖）；
  ② 防再发断言：smoke 现只有 ≥87 下限，守不住"无记录回填"——建议补
     "工具面数量/清单变动须与机检基线同步"类断言（数量精确匹配 or
     退休工具回面须显式登记），立项时优先于摘名/纳管。


## 附录 AO · 工具面与目录计数同步（2026-10-21；用户补丁，有记录）

> 出处：2026-10-21 撤除预选层编码工具线索（`coding_hint`）后复跑设计机检
> （`tmp/probe_design_drift_20261013.py`），报 5 项 DRIFT，逐项对账后定位到
> **两处用户补丁未登记**。与附录 AN 的性质**不同**：AN 是"无记录恢复"（需
> 追查来源、裁定去留），本附录是**有记录的用户主动补丁**（只需同步数字）。
> 本附录即登记依据。

### 1 事件

两处用户补丁（均有记录、mtime 可查），使文档计数陈旧：

1. **2026-10-19 14:20** `app/agent/cron/guards.py` 新增（cron 目录守卫），
   `cron/` 由 **4 py / 969 行** → **5 py / 1581 行**（`cron_worker.py` 同期增补
   约 600 行）。
2. **2026-10-20 21:39** `app/agent/tools/finance/analysis_tools.py` 新增工具
   **`get_price_stats`**（`analysis_tools.py:2144`）——「价格统计：±σ 价格带 +
   T+N 历史胜率（经验分布，非预测）」。工具面随之 **55 → 56**，注册表
   **95 → 96**，按需 **84 → 85**，schema 全量 **55,977 → 57,252 字符**（+694）。

### 2 证据链（为何判定"有记录的用户补丁"，而非附录 AN 式无记录恢复）

1. **mtime 与会话记录一致**：两处改动的 mtime 均落在 10-19/10-20 工作时段，
   且有对应的用户会话改动（用户在 10-21 会话中确认"cron 是我后来打了补丁"）。
2. **代码自述动机**：`get_price_stats` 的 docstring 写明动机——"实测「分析X股」
   任务里模型无工具可算波动带/持有胜率时会挤到 bash 自行算（155s+128s 墙钟）"，
   属**有明确设计意图**的新增，非误回填。
3. **无"与已登记决定矛盾"痕迹**：与 AN 的第 4 条证据相反——本次无任何
   "已退役/已下线"的注释与代码事实相反，新文件无退役标注、无旧版原样特征。

### 3 影响面（实测）

- `get_price_stats` **仅在按需通道可达**；未进 `DATA_DOMAINS` 域词典 ⇒
  lint R1 补位不会点名它，只能由模型从目录中自行看到并选择（同况另有 4 个
  指标类工具，属附录 AN §5 后续清单 ① 的待评估范围）。
- 工具面分域现状（2026-10-21 实测）：能力层 40 / common 11 / finance 44 /
  knowledge 1 = **96**。
- 测试面：全量 pytest **1525 passed / 4 skipped / 0 failed**、qd_smoke
  **40/40**，均不因本次同步变红（本次只改文档与探针基线，不动生产代码）。

### 4 本次处置

1. §1.1 口径段 / §2.2 目录树 / §3.2 工具面 / §9 汇总四处数字同步为
   **96 / 56 / 85 / 57,252**，`cron/` 树注同步为 **5 py / 1581 行**；
2. 探针基线同步（A13 / B1 / B2 / B5 / B7），复跑 **99 OK / 0 DRIFT**；
3. 口径注追加"10-21 的 95 → 96"一行，与 AN 的"89 → 95"并列可追溯；
4. **不动的部分**：生产代码零改动（`get_price_stats` 保留原样，未纳管域词典
   ——纳管属独立任务，见 §5）。

### 5 后续清单（未定时，属独立任务）

- `get_price_stats` 是否纳入 `DATA_DOMAINS` 域词典：纳入后预选可主动点名，
  直接掐掉"模型挤到 bash 自行算"的老路（该工具 docstring 自述墙钟 155s+128s）；
  与附录 AN §5 后续清单 ① 的 4 个指标工具可一并评估（两批共 5 个工具）。
- §2.2 树注里其余目录的行数漂移（`rag` 1230→1292、`utils` 2800→2874、
  `resolvers` 968→1059、`audit` 106→151）**未在本次同步**（不在机检可判定项内），
  留作独立清理项。


---

## 附录 AP · 死代码清理 + 冗余统一接口（2026-10-22；用户裁定「先删死代码和冗余」）

> **来源**：任务「和 `tmp/审计报告_app_agent_20261022.md` 一起核对，先删死代码和冗余」。
> **依据**：`docs/代码审查_app_agent_20261022.md`（只读审计）+ `tmp/审计报告_app_agent_20261022.md`
> （另一路审计）交叉核对；执行侧证据链见 `del/deadcode_cleanup_20261022/README.md`。
> **回滚**：17 个受影响文件原样备份在 `del/deadcode_cleanup_20261022/`（相对路径同构），
> 单文件 `cp` 即回滚；`tests/test_v51_unified_interfaces_20261022.py` 是本次契约守卫。

### AP.1 死代码删除（39 符号 / 490 行 / 17 文件）

三件套扫描（import 三形式按包解析 + 全仓 + 同名异物 (module,name) 精确解析）+
设计文档核对 + 测试零引用 + `__all__` 核对，四项全过才删：

| 模块 | 删除 | 删除理由（一句话） |
|---|---|---|
| `chain/store.py` | 人工反馈惩罚 8 函数（`query_latest_root*`/`mark_root_*`/`delete_tree`/`get_penalty_count*`/`get_chain_weights`） | 承诺方是 `tmp/AGENT_ACCOUNTABLE.md §7.3` 的 prepare_node 旧架构（S1 已证不存在）；现行设计 §3.5 追责闭环走 decisions/claims/resolutions，不经这些函数 |
| `chain/schema.py` | EvalNode 6 个便捷 API（`is_root`/`is_leaf`/`is_valid`/`is_veto` property + `get_skill_report`/`to_skill_report`） | 属性/文本零引用（两份审计独立同结论） |
| `chain/skill_brewer.py` | `_find_entity_codes` | 纯委托壳，实现已下沉 `skill_registry.find_entity_codes`（单一真源） |
| `cron/cron_worker.py` | `cron_matches` + 级联 `_parse_cron_field` | 手写 cron 解析旧实现，已被 APScheduler（`scheduler.py`）取代；10-14 起死至今 |
| `cron/guards.py` | `seconds_delay_to_at` | 同上；docstring 自述的消费方 `cron_tools._parse_at_time` 亦不引用它 |
| `chain/evaluator.py` | `stop_eval_worker` | 零引用；**EvalWorker 停止路径问题改为「登记」**——后续若选接线方案，从 `del/` 恢复该 3 行函数即可（10-19 遗留项的去留拍板不受删除影响） |
| `utils/budget.py` | `panel_from_trace`/`tokens_from_agent`/`tool_calls_from_agent` | 前者是死备选聚合器（活路径 `tracing.py` inline bump → `weekly_panel.py` 读 panel 字段）；后两个是 smolagents 时代残留（参照物 `nodes.py` 已不存在，现口径 `_qd_run_tokens`/`_last_request_tokens`） |
| `agent.py` | `LLM_SEED` + 级联 `_seed_env` | 可复现采样常量从未被模型构造读取（env `AGENT_LLM_SEED` 随之明确失效） |
| `chain/claims.py` | `_RANGE_RE`/`_env_flag` | 后者与 `resolver.py` 同名异物——删的是 claims 这份死副本 |
| `chain/kline_feed.py` | `_INDEX_CODE` | 与 `context_frame.py` 同名异物——删的是 kline_feed 这份死副本 |
| `domain_registry.py` | `specs`/`get_spec` | `tools/finance/domain_meta.py:31-33` 有登记：零消费方函数是旧编排层 plan_linter 遗产 |
| `flask_app.py` | `register_agent_routes`/`create_agent_blueprint` | 活路径是 `app/routes/agent_blueprint.py:18` 直接 import `agent_v2_bp`；docstring 用法示例已同步改指 |
| `preselect/tool_preselect.py` | `clear_name_cache` | 名单缓存清理从未接线（潜在陈旧缺口已登记） |
| `qd_service.py` | `_SCOPE_STRAT` | 策略域 scope 加成未接线（395/397 只用了 SINGLE/SCREEN）；后续接线从 `del/` 恢复 |
| `utils/grounding.py` | `collect_grounding_corpus`/`check_claims` | 旧 grounding 管线；活的是 `check_grounding`/`_observation_corpus` |
| `utils/md_format.py` | `_format_final_md`/`_lookup_stock_name`/`_format_output` | 仅 `_to_md` 在用 |
| `utils/prescan.py` | `_return_hint`/`prescan_skills` | 仅 `prescan_tools` 在用 |

**明确未删（设计待接线/文档承诺，按「零引用≠可删」纪律登记）**：

1. `utils/budget.py` 的 `add_day_usage`/`get_day_usage`/`reset_day_usage` —— 本文件 D-5/G9/O-9 明确「**勿删**」（日配额待接线，三者是一个功能单元）；
2. `chain/label_spec.py` 的 `SCHEMA_VER="ls2"` —— §2.2 树注标注为 label_spec 的 schema 版本单一真源；
3. `chain/skill_registry.py` 的 `set_lifecycle` —— 生命周期状态机 setter（阶段 1 设计内未接线；删一个 setter 会留下半台状态机，去留随生命周期机制一并拍板）；
4. `constants.py` 的 `AGENT_ENV_KEYS` —— env 契约清单（standing_checks 未接线，声明而非逻辑）；
5. `chain/sampler.py` —— **不是死代码**：另一路审计（`tmp/审计报告_app_agent_20261022.md` P1-4）漏判了
   `chain/collector.py:33` 的相对 import + `:149` 的 `sampler.pick_daily_universe` 生产调用
   （evaluator.py:1332 → collector.run_daily_collection → sampler 链路活着）。
   这正是本项目死代码硬流程「相对 import 按包解析」条款防的误判，本次交叉核对拦下。

### AP.2 冗余统一接口（4 组 curated 重复全部收敛）

| 统一接口 | 收敛前 | 契约要点 |
|---|---|---|
| `chain/_jsonl.read_jsonl` | `aggregator`/`collector`/`evidence` 三处同型 `_read`（9 个调用点） | 缺文件 `[]`/空行跳/坏行跳；整文件 JSON 读（backtest_bridge/calib_feed）不是同一契约，不误伤 |
| `tools/finance/_analysis_utils.classify_vol_price` | `analysis_tools` 量能分析（盘中/非盘中双套）+ 批量快诊 + `bull_bear_research` 三处四分支判定 | **分支逻辑唯一**（放量 >1.3×/缩量 <0.7×）；四套标签常量逐字保留各站历史文案（量价标签是模型可见输出，统一文案须单独拍板） |
| `rag/_doc_item.doc_item` | `agent.py:_load_analysis_memory_docs` 与 `postgres_fts.py::retrieve` 两处同型文档组装 | content 500 截断 + metadata 信封；调用方特有键走 extra 透传（fts 的 score/retrieval_route） |
| `tools/finance/analysis_tools._batch_run` | 8 个批量工具各写一遍 for/try/except（10-19 curated #1，收益最大） | 单股错误隔离（失败位 `{"error": str(e)}`）+ `{count, data}` 信封；supplement 钩子供 `get_indicator_snapshot` 回填批量预取量比；`get_volume_analysis` 原无守卫循环一并纳入统一契约（唯一行为差异：意料位异常不再拖垮整批，已登记） |

**验证**：每组逐键对拍（旧实现 vs 新接口全组合）；`tests/test_v51_unified_interfaces_20261022.py`
49 项契约守卫（含 5 个变异探针实测可杀：绝对 import/别名属性/全路径链/逃逸相对 import/包内相对 import）。

### AP.3 机检基线与正文数字同步

- 探针 `tmp/probe_design_drift_20261013.py`：A6 `chain/` 26→27 py（+`_jsonl.py`）、
  A8 `rag/` 6→7 py（+`_doc_item.py`）、B7 57,252→57,346、B8 4,315→4,409
  （后两者为 10-21 skill_run 整条目裁剪的 run_skill docstring，附录 AO 之后落地的真实功能）；
- §2.2 树注：`rag/` 行数 1230→1314、`utils/` 2800→2658（删 187 行）、`cron/` 1581→1526（删 46 行）
  —— 行数字段非机检项，本次取实测值；§1 schema 行 57,252→57,346 / 4,315→4,409；
- 全量 pytest：**1571 passed / 4 skipped / 0 failed**（删除后复跑与删除前逐字一致）；
  qd_smoke 40 passed；编译 0 错；17 个受影响模块导入冒烟 OK。

### AP.4 统一发现层 resource_catalog（v52，2026-10-22）

> 来源：`tmp/plan_unified_discovery_20261022.md`（§1-§12，含 v2 修订块）。
> 实施：实现 agent（Claude），2026-10-22。本节为**追加登记**，不改动上文。

**新增**：`tools/resource_catalog.py` —— `list_resources` / `search_resources` 两个统一口
（随 scan_directory 自动注册进工具面），把 list_tools / search_tools / list_skills /
list_capabilities / search_capabilities 五套发现动词收敛为 2 个：LLM 事先不必决定调的是
skill/tool/capability 哪一层。

| 设计点 | 落法 |
|---|---|
| 级联 | search_resources 按 skill→tool→capability 逐级检索、首非空层即返回（不跨层混排）；kind 显式单层时只查该层不下探；list_resources 三层按序合并浏览，每层先截 top-N（env `QD_DISCOVERY_LAYER_TOPN`，默认 20）再统一分页 |
| P0-1 skill 层过滤 | skills_adapter.list_skills 无 query 参数 ⇒ 过滤由统一口做（name/description/tags 子串、大小写不敏感）；**过滤≠排序**，priority 序原样保留（守卫对拍锁死） |
| P0-2 空 query | fail-fast 返回用法提示，不级联（否则 skill 层恒非空 ⇒ tool/capability 永不可达） |
| P0-3 层截断 | 每层 top-N 截断，头部标注各层 总数/是否截断 |
| P1-4 kind 校验 | 非法值 fail-fast 返回合法值列表（报错风格对齐 skill_run 白名单） |
| P1-5 激活幂等 | tool 命中复用 tool_discovery 同一机制同一上限：`agent.activate_tools(names[:_AUTO_ACTIVATE_MAX], source="auto")`；activate_tools 已激活进 already 桶不重复登记（qd_tool_face.py 实现核实 + 守卫锁死） |
| 同名去重 | capability 的 name 已存在于 provider 工具注册表 ⇒ 丢弃（与「工具层>能力层」裁定一致，堵 list_capabilities 从 admission.json 直读、被遮蔽名仍残留的裂缝） |
| 边界 | 执行层动词（run_skill/read_skill/call_capability/activate_tools）不动；各层内部排序/评分不动；旧 5 发现动词**兼容期保留**（行为/格式未改）；qd_system.txt 仅**纯追加** 3 句引导（任务范围纪律/工具激活纪律/重活分发三节内，不改原行）；agent.py 工具架构注释补统一口引用（仅注释） |

**守卫**：`tests/test_v52_unified_discovery_20261022.py` 8 项 —— ① kind 五取值+非法 fail-fast
② 级联顺序（只 tool 命中的 query 落第二层）③ 同名去重 ④ 激活纪律+幂等+_AUTO_ACTIVATE_MAX
生效 ⑤ 各层内部排序对拍（provider.search 原序 / skills priority 原序 / list_by_domain 原序）
⑥ kind 标识+next_action ⑦ 空 query fail-fast ⑧ 旧 5 动词输出格式快照锁。

**易错点登记**：测试须先 `tool_discovery._provider()` 建 provider 再 monkeypatch 层函数——
provider 首次构建扫描 tools/ 各模块公开函数注册工具；若先 patch（如 `_st.list_skills` 换成
测试 lambda），扫描读到 lambda（`__module__` 不属 tools 模块）⇒ 同名工具漏注册 ⇒ 去重判据
失真。实现期真实踩坑，已写进守卫文件 `_patch_layers` docstring。

**验证（2026-10-22 实测）**：v52 守卫 8/8；全量 pytest **1627 passed / 4 skipped / 1 failed**
（唯一失败 = qd_smoke 套件 `test_16_meta_tools_mounted` 的 `format_result 在工具面` 检查——
系**并行协作于 2026-10-22 移出 `tools/format_utils.py`**（现 `del/format_utils.py`，
`_provider.py` 元工具注释已改 `_MUST_HAVE={"web_search_tools"}`）后的**既有漂移**，
与本改动无关，本改动只增 2 工具不删任何工具；基线 1571 → 1627 的其余增量来自并行协作同期新增）；
qd_smoke 40 组 / 259 检查项：256 passed / 1 failed（同上 format_result 既有漂移）/ 2 skipped（既有）；
`compileall app/agent/` 0 错。

**机检基线同步（2026-10-22 补记，探针已回归）**：`tmp/probe_design_drift_20261013.py` 实际仍在
工作副本；本会话对账后同步 A16（`tools/format_utils.py` 存在性 `True→False`）、B1（96→98）、
B2（56→58）、B4（必注入 11→13）、B7（57,346→58,339）、B8（4,409→5,402），
复跑 **99 OK / 0 DRIFT**。正文 §1.1/§3.2/§9 四处数字已同步（注册表 98 / 工具 58 / 必注入 13 /
按需 85 / 全量 schema 58,339 / 必注入 schema 5,402）。

**断链收尾（2026-10-22，用户裁定「format_utils.py 是我删掉的，把 test_16 断链」）**：
qd_smoke.py test_16 的「format_result 在工具面」存在性断言**反转为缺席锁**
（「format_result 已移出工具面（mimo 原生接管）」，检查项总数 259 不变）——
原 1 failed 已消：壳套 test_v30/v31 + v17k/v6_d11/v52 共 **86 passed**，qd_smoke 直跑
**257 passed / 0 failed / 2 skipped**（2 skipped 为既有 DB 结构项）。

### AP.5 旧 5 发现动词从工具面摘除（2026-10-22，用户裁定「回到方案1的正确姿势」）

> 来源：`tmp/plan_unified_discovery_20261022.md` §12（v2 修订块）与用户最终裁定
> 「V2 没有问题就按照 v2 执行」「四、我的建议（回到方案1的正确姿势）」。
> 实施：实现 agent（Claude），2026-10-22。本节为**追加登记**，不改动上文。

**决策**：v52（附录 AP.2/AP.4）先以「兼容期保留」方式新增统一口；本步进一步把
**旧 5 个发现动词从 LLM 工具面摘除**——让 `list_resources`/`search_resources` 成为
唯一展示口，LLM 事先不必决定调用 skill/tool/capability 哪一层。

**改动清单**：

| 落点 | 改动 |
|---|---|
| `tools/_provider.py` | `_SUPERSEDED_BY_MERGE` 新增 5 键：`tools.tool_discovery:list_tools` / `tools.tool_discovery:search_tools` / `tools.skill_tools:list_skills` / `tools.capability_tools:list_capabilities` / `tools.capability_tools:search_capabilities`。实现保留为内部 API（统一口/预选/测试仍直接 import 调用），只是不再注册进工具面 |
| 提示词 | `prompts/qd_system.txt`、`prompts/dispatch_card.md`、`preselect/tool_preselect.yaml`、`prompts/skill_brew.txt` 里对旧发现动词的引导全部改为统一口（`search_resources`/`list_resources`）；执行层动词（`activate_tools`/`read_skill`/`run_skill`/`call_capability`）原样保留 |
| LLM 可见注入文本 | `qd_tool_face.py`（工具面地图文本）、`qd_service.py`（反馈文本）、`preselect/tool_preselect.py`（检索指针）的旧发现动词引导改为统一口 |
| `agent.py` | 工具架构注释更新：旧 5 发现动词已摘除，统一口是唯一发现入口 |
| 守卫测试 | `qd_smoke.py` test_16/test_30 断言**反转**：断言旧 5 发现动词**不在**工具面/公共域；`test_v17i`/`test_v43`/`test_v52` 同步改为统一口引导断言 |

**计数变化（窄口径，探针实测）**：注册表 98→93（工具 58→53，能力层 40 不变）、
必注入 common+meta 13→8、按需 85 不变（93−8=85）、全量 schema 58,339→56,535（−1,804）、
必注入 schema 5,402→3,598。

**验证（2026-10-22 实测）**：285 个受影响测试全过；qd_smoke 40 passed；设计机检
探针基线同步（B1 98→93 / B2 58→53 / B4 13→8 / B7 58,339→56,535 / B8 5,402→3,598）
后复跑 **99 OK / 0 DRIFT**；全量 pytest 基线另行记录于 §9。

### AP.6 工具 docstring 开发元信息清理（2026-10-22，用户裁定「提示词/工具 docstring 不能随意加注释」）

> 触发：用户指出「提示词、工具 docstring 等位置不能随意加注释」。经核查，
> `func_to_openai_schema` 会把函数 docstring 中除 Args/Returns 外的**全部内容**
> 注入 LLM 工具描述——日期、版本号、方案编号、开发事故叙述都会进模型上下文。
> 实施：实现 agent（Claude），2026-10-22。本节为**追加登记**。

**清理范围**：20 个注册工具的 docstring 含开发元信息，全部清理。分三类：

| 类型 | 处理 | 涉及工具 |
|---|---|---|
| A 纯开发元信息（日期/版本号/归组化/事故记录） | 删除，改写为纯净语义描述 | `get_fund_flow`/`get_index_quote`/`list_indicators`/`run_indicator_signal`/`indicator_analysis`/`search_intel`/`get_sector_board`/`get_hot_sectors` |
| B 语义契约（不含字段/单位口径/模型约束） | 保留契约语义，去掉日期外壳 | `get_capital_summary`/`get_realtime_quote`/`get_order_book`/`get_market_overview`/`get_dragon_tiger`/`get_stock_sector_info`/`technical_analysis`/`start_strategy`/`agent_get_kline`/`bull_bear_research`/`agent_backtest_strategy`/`search_knowledge` |
| C 本次新增工具 | 同步精简（去 P0-1/P0-3/P0-2 方案编号与「见模块头」引用） | `list_resources`/`search_resources`（resource_catalog.py） |

**同步清理**：`prompts/qd_system.txt` 正文 `(2026-10-22 v52)` 开发元信息已移除。

**计数变化（窄口径含能力层 93 工具，探针实测）**：全量 schema 56,535→**55,366**（−1,169）、
必注入 schema 3,598→**3,570**（−28，resource_catalog 两个新工具描述精简）。

**验证（2026-10-22 实测）**：`func_to_openai_schema` 全量扫描 **0 残留**（日期/版本号/
方案编号/事故叙述）；工具面守卫测试 72 passed；qd_smoke 259/261 passed · 0 failed ·
2 skipped；全量 pytest **1628 passed / 4 skipped / 0 failed**；设计机检探针基线同步
（B7 56,535→55,366 / B8 3,598→3,570）后复跑 **99 OK / 0 DRIFT**。

**纪律（防回退）**：今后任何工具 docstring 或提示词正文**不得夹带**日期、版本号、
方案编号、开发事故叙述、内部实现引用等开发元信息——这些位置是 LLM 可见文本；
开发沿革只写进模块头注释（不进 docstring）或本文档附录。

### AP.7 工具三模块合并：执行层动词归并 + 旧 5 发现动词收拢为内部接口（2026-10-22，用户裁定「合并成一个文件」）

> 触发：用户指出 `tools/tool_discovery.py` / `tools/skill_tools.py` /
> `tools/capability_tools.py` 仍住在 `tools/` 自发现目录，靠
> `_SUPERSEDED_BY_MERGE` 名单硬拦旧 5 发现动词，违背「零名单」纪律（`_` 前缀
> 退出扫描才是规则）；并建议「这三个文件合并成一个文件」。
> 实施：实现 agent（Claude），2026-10-22。本节为**追加登记**。

**合并方案（用户简化版）**：
- **执行层动词**：`activate_tools` / `read_skill` / `run_skill` / `call_capability`
  合并进 `tools/exec_tools.py`（公开函数恰好 4 个，随 `scan_directory` 自动注册
  进工具面；辅助函数一律 `_` 前缀退出扫描）。
- **旧 5 发现动词**：`list_tools` / `search_tools` / `list_skills` /
  `list_capabilities` / `search_capabilities` 并进
  `tools/resource_catalog.py` 成为 `_` 前缀内部接口（`_list_tools` /
  `_search_tools` / `_list_skills` / `_list_capabilities` /
  `_search_capabilities`），连同 `_provider` / `_agent_of` /
  `_registry_supplement` / `_AUTO_ACTIVATE_MAX` 辅助函数一并收拢。
  公开函数仍只有 `list_resources` / `search_resources`。
- 原三个文件物理删除，备份 `del/tools_merge_20261022/`（附 README：来源/复核/
  回滚方式）。`_SUPERSEDED_BY_MERGE` 中 5 个旧发现动词 key 已删除（模块物理删除
  后不再需要名单拦）。

**关键设计点**：
- 依赖方向单向：`resource_catalog` → `exec_tools`（执行层动词实现），无反向
  import，防环。
- 执行层 4 动词注册面**完全不变**（`_is_tool_function` 扫描恰好 4 个公开函数），
  工具面总数 93 不变；旧 5 发现动词不再进入工具面（此前已由 AP.5 摘除，本次
  从「名单拦」升级为「物理移出扫描树」）。
- 测试 import 同步：`tests/test_v38_job_runner_20261018.py` 等改从
  `app.agent.tools import exec_tools as skill_tools` 取 `run_skill` 实现。

**机检探针基线同步（第三次，本次收尾）**：
- A 系列：顶层 py 13→11、总 py 37→35（新增 `tools/exec_tools.py` 应存在；
  三个旧文件应已删除不存在）。
- B7 全量 schema 55,366→**55,363**（−3，执行层 docstring 旧名改统一口名）；
  B8 必注入 schema 3,570→**3,567**（−3，同上）。
- 可判定项 99→**100**（新增 A21/A22 守三文件已归档）。

**验证（2026-10-22 实测）**：全量 pytest **1628 passed / 4 skipped / 0 failed**；
qd_smoke（40 函数）**40 passed · 0 failed · 2 skipped**（259/261 断言口径）；
设计机检探针 **100 OK / 0 DRIFT**。

**纪律（防回退）**：非工具模块一律以 `_` 前缀命名退出 `scan_directory` 自发现，
不得靠维护 `_SUPERSEDED_BY_MERGE` 名单硬拦；执行层动词与发现层内部接口的存放
位置以本节为准（`exec_tools.py` / `resource_catalog.py`）。

### AP.8 零名单改造：`_SUPERSEDED_BY_MERGE` 名单整体删除，旧工具改 `_` 前缀私有化（2026-10-22，用户裁定「tools 目录全部自发现，包括子目录」）

> 触发：AP.7 后 `_SUPERSEDED_BY_MERGE` 仍含 18 个屏蔽项（2026-09-27 工具归组化的
> 摘注册名单）。用户问「为什么有这么多屏蔽的」，经解释后裁定：**tools 目录下的
> 内容应该全部是自发现的，包括子目录**——`_` 前缀退出扫描是唯一规则，任何
> 模块级/函数级屏蔽名单都不该存在。
> 实施：实现 agent（Claude），2026-10-22。

**改造内容**：
- **删除名单**：`tools/_provider.py` 的 `_SUPERSEDED_BY_MERGE` frozenset 常量（18
  键 + 历史注释块）整体删除；`_register_module_functions` 中的名单判定逻辑
  （`_mod_key` 拼装 + `continue` 跳过）删除。`_is_tool_function` 成为**唯一判据**。
- **18 个旧工具函数改 `_` 前缀私有化**（实现保留、仅不注册，供技能层/能力层/
  新工具内部 import）：
  - `fund_flow_tools.py`：`get_market_fund_flow` / `get_concept_fund_flow` →
    `_get_market_fund_flow` / `_get_concept_fund_flow`
  - `data_tools.py`：`get_market_indices` / `get_index_etf_quote` →
    `_get_market_indices` / `_get_index_etf_quote`
  - `news_search_tools.py`：4 个 `search_*_intel` → `_search_*_intel`
  - `signal_tools.py`：`get_stock_concept_blocks` / `get_industry_ranking` /
    `get_dragon_tiger_detail` → `_` 前缀
  - `sector_analysis_tools.py`：`get_sector_trend_analysis` /
    `get_sector_history_data` → `_` 前缀
  - `analysis_tools.py`：`analyze_trend` / `calculate_ma` /
    `get_volume_analysis` / `get_indicator_snapshot` / `get_obv_analysis` →
    `_` 前缀
- **内部调用与外部 import 同步**：`technical_analysis` / `index_tools` /
  `dragon_tools` / `bull_bear_research` / `sector_analysis_tools` /
  `market-screener/common.py` 等改引 `_` 前缀实现；技能沙箱工具名
  （`_TOOL_REGISTRY` 键）与内部数据契约键名（`tool_results.get("analyze_trend")`）
  保持不动。
- **re-export 清理**：`tools/_base.py` 文件头注释、import 列表、`__all__` 中的
  `_SUPERSEDED_BY_MERGE` 删除。
- **消费方注释同步**：`preselect/tool_preselect.py` 的「旧工具名被名单摘出」注释
  改为「`_` 前缀私有化，天然退出」。
- **测试守卫改写**：`tests/test_v6_tools_base_split.py`：
  - `test_base_reexports_public_surface` 参数列表移除 `_SUPERSEDED_BY_MERGE`；
  - `test_superseded_set_is_identical_object` → `test_superseded_list_must_not_come_back`
    （断言常量不存在、名单不得回流）；
  - `test_superseded_tools_not_registered` 从「往名单塞 key」改为「`_` 前缀函数
    天然不进注册表 + 公开同名函数照常注册」的等价守卫。

**关键设计点**：
- `_` 前缀私有化后，18 个旧函数**彻底退出 schema 生成**——此前靠名单摘除、
  现在靠命名判据，双保险且零同步成本。新工具（`get_fund_flow` /
  `technical_analysis` / `search_intel` 等）公开入口不变。
- 能力层同名让位判定（`loader.py` 先注册者胜出）继续依赖这些私有实现存在，
  实现保留、仅不注册——与 AP.7 的「物理移出扫描树」互补。
- 工具面总数 **93 不变**（18 个旧函数本就不在注册表；改名不改变注册表数字）。

**机检探针基线同步**：
- B7 全量 schema 55,363→**55,294**（−69）：18 个旧函数退出 schema 生成 + 多个
  公开统一工具 docstring 旧名指路改为新名（`get_realtime_quote` 的
  `get_volume_analysis`→`technical_analysis`、`get_stock_sector_info` 移除
  `get_stock_concept_blocks` 引用等）的净效果。
- B8 必注入 schema 3,567 **不变**（旧工具全在 finance 按需域，common/meta
  docstring 未动）。
- A 系列目录计数不变（无文件增删）。

**验证（2026-10-22 实测）**：全量 pytest **1627 passed / 4 skipped / 0 failed**；
qd_smoke（40 函数）**40 passed · 0 failed · 0 skipped**；设计机检探针
**100 OK / 0 DRIFT**；`tools._base` / `tools._provider` 导入冒烟通过、
re-export 同一实例（`_TOOL_MODULE_IMPORT_FAILURES`）保持。

**纪律（防回退）**：tools/ 目录（含子目录）**全部自发现**，不维护任何模块级/
函数级屏蔽名单。旧工具归组/下线一律走 `_` 前缀私有化，禁止新增
`_SUPERSEDED_BY_MERGE` 类名单。

**★ 工具归并权重迁移表已整体删除（2026-10-22 用户裁定）**：原 `TOOL_ALIAS` /
`TOOL_WEIGHT_MIGRATION` 映射（18 个旧工具名 → 新工具名）不再维护。依据：
- 数据库实测 `qd_agent_weights(layer='tool')` 旧工具名行 = **0**，映射表空转从未命中；
- 唯一程序化消费方 `chain/evaluator` 的迁移分支已删除，对「工具面已消失的旧名行」
  直接 DELETE 清理（`evaluator.py` 同步段）；
- 未来工具归并时，旧名权重行由人工一次性 UPDATE 改名，不靠常驻映射表。
同步清理：`tools/_base.py` 的 import / `__all__` / 注释、`tests/test_v6_tools_base_split.py`
参数列表与守卫测试（改为 `test_tool_weight_migration_must_not_come_back`）、
`preselect/tool_preselect.py` 注释（改名依据改指 AP.8 附录）。

---

## 附录 AQ · 会话内定时任务/条件告警落地（1-A + 2-B + schedule 域移出必注入层，2026-10-23；用户裁定）

**动机**：用户场景「第一轮"明天买什么股"→ 第二轮"明天开盘后监视，符合条件就提醒我买入"」。
`app/agent/cron/` 子系统（cron_tools CRUD + cron_worker 执行器 + guards 防线）早已存在，
但**会话入口未接**：`ToolProvider` 只扫 `tools/`，cron 工具从未进工具面（实测 0 个）。

### ① 1-A · 工具面接入（薄封装，非 re-export）
- 新增 `tools/schedule_tools.py`（后移入 `tools/schedule/`，见 ③）：5 个**真定义**的
  同名包装函数，内部 `_impl()` 延迟委托 `cron/cron_tools.py`。
- ★ 约束：`_schema_gen._is_tool_function` 要求 `obj.__module__ == module.__name__`
  ⇒ **re-export 注册不上**，必须真定义函数。
- 依赖方向 `tools → cron`（外部消费方 → cron），不违反 cron 包单向契约。

### ② 2-B · 条件告警模式（mode='alert'）
- 用户关键质疑「cron 怎么识别参数」⇒ **cron 只管 when，参数识别靠独立求值层**
  （否则每拍唤醒 LLM 问"到了吗"，按耗时公式纯浪费）。
- 新增 `cron/alert_eval.py`：L1 确定性求值层，字段字典封闭白名单
  （last/open/high/low/previousClose/changePercent/volume，取自 realtime_snapshot 当日最后一拍）。
  技术指标（MA/RSI/MACD）**不开放**——需现场算 K 线、成本高口径易漂移。
- ★ **不可判定 ⇒ 不命中**（未知字段/未知 op/值 NULL/条件空/取数失败一律 hit=False）：
  退化成"当它满足"会轰炸用户，退化成"当它不满足"永不触发，都比不告警更糟。
  （这是**告警语义自身的设计选择**——告警的失败模式是静默的；不引用
  `realtime_snapshot` provider 层的"允许空不允许错"纪律。）
- ★ **条件结构为单子句**（2026-10-23 重构，去 all/any 复合）：
  `{"symbol","field","op","value"}`。工具面 `create_alert_job` 只暴露单条
  field/op/value，复合结构无调用方。未来需要多条件时再按同一协议扩展。
- ★ **one_shot 语义坑**（已踩）：`_claim_job` 原对 one_shot 是 **claim 即 DELETE**，
  一次性告警未命中就被删 ⇒ 永远等不到条件成立。已收口：`_claim_job` **内部按 mode
  分派**（`mode != "alert"` 才 DELETE；alert 只 UPDATE 加锁），调用方零记忆。
  alert 未命中保留行 + 释放锁，**命中后**才由 `_run_alert_body` 再次调用 `_claim_job`
  消费。交易日闸 / catch-up / 进程内 missed 三处消费点同步受同一策略保护。
- ★ **推送用依赖倒置**：cron 包契约禁止反向 import `app.services`
  （`test_v6_cron_boundary.py` 钉住）⇒ `set_alert_notifier(fn)` 钩子由 `app/__init__.py`
  启动期注入；**命中但未注入钩子时 fail-loud**（告警命中没人接 = 形同虚设）。
- 表扩展：`qd_agent_cron_jobs` 加 `condition JSONB` / `notify JSONB`
  （`cron_worker._SCHEMA_STATEMENTS` + `migrations/qd_cron_jobs_v2_20261019.sql` 两处同源）。

### ③ schedule 域移出必注入层（用户裁定"加一个领域"）
- 5 个工具原在顶层 = domain=common = **必注入层** ⇒ 每轮白带 ~3.8k 字符 schema。
  移入 `tools/schedule/` 子目录（子目录名即 domain，`scan_subdirectories` 登记为可选域）。
- ★ **加域两步缺一不可**：① 建子目录（域名自动登记）；② `tool_preselect.py::DATA_DOMAINS`
  加 `(域, 关键词, 工具名)` 条目——`detect_domains`（子串匹配）是**唯一**选中通道，
  只建目录不加词典 = 域永远选不中 = 功能实质失效。派生视图
  （`DATA_DOMAIN_TOOLS`/`_PREFERRED`）自动跟进，勿单独维护。
- ★ 移动含相对 import 的文件必查层级：`schedule_tools.py` 深一层后
  `from ..cron import` 会解析到 `app.agent.tools.cron`（不存在）⇒ 必须 `...cron`。
- `tool_groups.py::GROUP_DESC` 补 schedule 检索面描述（`test_v17i` 守卫：加域漏描述即红）；
  `test_v9` parity 登记 ⑦ `preferred.schedule`（新域首选工具）。
- 词典覆盖实测：用户原话「明天开盘后监视，符合条件就提醒我买入」「茅台跌到1650告诉我」
  均命中；误命中抽检 5/5 干净。**残留盲区**：「每5分钟分析一次」类无限节拍变体
  子串穷举不了 ⇒ 靠必注入层 `search_resources` 逃生门自救。
- ⚠ **基数更正**：1-A/2-B 落地时报告的「B8 3,567→7,349」中 3,567 是**过时基数**
  （`exec_tools.py` 10-23 00:06 有一次未登记改动，schema −32）。本次对账自洽：
  7,349−3,535 = 3,814 = 5 工具 schema 逐个实测和。**引用旧基线做减法叙事前必须重新实测**。

### 验证（2026-10-23 实测）
- 工具面 58 不变（common 8 / finance 44 / knowledge 1 / schedule 5）；
  必注入 schema **7,349 → 3,535**；可选域含 schedule。
- 全量 pytest **1652 passed / 4 skipped / 0 failed**；qd_smoke **40 passed**；
  设计机检 **100 OK / 0 DRIFT**（对账同步 5 项：A1 36→37 公式补 schedule 子目录、
  A2 12→11、B4 13→8、B5 85→90、B8 7349→3535；B7 57,778 不变）。
- 守卫：`test_v23b_alert_eval` 17 passed（全离线）+ **变异检验 4/4 全杀**；
  `test_v23a_tencent_volume_unit` 9 passed + 4/4 全杀（P0 单位修复，同期）。

### 已知边界（未做实盘验证）
- `create_alert_job` 只有单元测试，**未跑过真实盘中告警**（需下一交易日快照数据端到端验证）。
- 告警推送通道默认 browser（SSE 进程内队列，多 worker 时前端收不全，`cron_worker.py:24` 自述）；
  email/telegram 等外网通道需用户在通知配置里启用后才真正可达。

---

## 交易日期限统一（2026-11-04）

> 来源：用户确认“都应该是交易日计算”；实现记录由 Copilot 完成。

- Claim 到期日与 trace evaluator 成熟日统一使用 `trading_calendar.nth_trading_day`；
  持有期计数从执行日之后开始，周末与休市日不计入。
- 日历不可用或覆盖不足时，不再用自然日比例估算成熟/到期日。Evaluator 暂缓且不
  增加行情评估失败计数；claim 到期计算显式报 `CalendarUnavailable`，由追责旁路记录。
- 若行情结果未提供实际退出日，trace 验证记录使用同一交易日成熟日期，而非自然日加法。
- 针对性回归：`tests/test_v57_trading_day_horizons.py` 覆盖周末、节假日、覆盖不足、
  日历不可用及 claim/evaluator 日期一致性。

---

## 附录 BA · 判定口径改排序型 + 主窗口挪 T+3 + 输出形态改相对强弱（2026-12-02，用户裁定）

> 出处：`del/archive_temp_files_20261203/bt_diag_baseline.py` 全量回测（192,512 个股-日样本，2026-03~12，
> 零前视重算 `predict_next_day`）+ 用户拍板「按建议改造 1/2/3」。

### 1 回测诊断结论（改造依据）

| 指标 | T+1 | T+3 |
|---|---|---|
| 方向准确率（±0.3% 口径） | 48.3%（基线涨率 48.9% = 抛硬币） | — |
| Spearman RankIC | +0.058 | **+0.162** |
| top10% / bottom10% 均值 | +138 / +1 bp | **+242 / −146 bp** |

模型是**排序器不是方向预测器**：「明天涨跌」用在模型最弱处，「相对强弱排序」恰是
edge 所在。40~50% 成功率不是链路问题，是 claim 判定口径与模型能力错配。

### 2 落地（生产码）

| 件 | 内容 |
|---|---|
| `chain/universe_stats.py`（新） | 横截面分位统计：`rank_stats(exec_date, hold_days)` → {n, p_hi, p_mid, p_lo}（top decile / 中位数 / bottom decile 门槛）。宇宙 = 两日期均有 bar 的全部股票（停牌/退市自然缺席，无幸存者补）。直连市场库（横截面批量查询门面无批量接口，同 market-screener 专用场景口径）；进程级缓存；fail-soft ⇒ None ⇒ 回退绝对方向判定 |
| `chain/resolver.py` | `verdict_by_rule(..., rank=)`：direction claim 优先排序型判定——bullish hit = pct ≥ p_hi（入选当日 top decile）、≥ p_mid ⇒ partial、否则 miss；bearish 对称（bottom decile）。rank=None（统计不可用）回退旧 ±0.3% 方向口径（旧测试不回归）。**双窗口独立判定**：`deviation.windows[label]` 各挂 verdict/verdict_score（诊断层），主 verdict 仍只取主窗口（G24：一 claim 一票） |
| `chain/weight_feed.py` | 权重只吃主窗口：`QD_WEIGHT_HORIZON`（默认 T+3，"ANY"=不限）过滤 `c.horizon`——评估与判定双窗口独立，但权重单口径（双权重 = 同一信号算两遍 + 样本减半更噪） |
| `chain/claims.py` | 排序语补抽：无方向词但有「跑赢/强于/进入前X%」⇒ direction claim（bullish, bench=top_decile）；「跑输/弱于/垫底」⇒ bearish（bench=bottom_decile）。方向词路径不带 bench（判定不依赖 bench，仅审计留痕） |
| `prompts/qd_system.txt` | 输出形态：金融结论按**相对强弱**输出（组内排名/分位、top decile 候选清单、风险标注）；方向词仍写，但追责按横截面分位判定 |

### 3 env

`QD_RANK_TOP`（默认 0.10，top 分位阈值）、`QD_WEIGHT_HORIZON`（默认 T+3）。

### 4 守卫与回归

- 新守卫 `tests/test_v58_ranking_judgment_20261202.py`（24 例）：排序阈值五档 /
  fail-soft 回退 / 分位统计与缓存 / fail-soft 失败 / 双窗口独立判定 + 截断窗口不给 verdict /
  weight_feed 窗口过滤（ANY 与非法回退）/ claims 排序语补抽（正反 + 无语不产）/ prompt 指令存在。
- qd_smoke test_26 增补 6 项排序判定检查。
- 受影响的旧测试（dual_window / v9 payload / v5_p0_closure）经 fail-soft 回退路径**零改动全绿**。

### 5 已知边界（登记不动）

- universe_stats 依赖市场库可达；DB 故障期间判定降级为绝对方向口径（fail-soft，
  一天一告警），resolution 不丢。
- 历史 resolution 行仍是方向口径判定（旧数据），新旧口径在同一 domain 权重流里
  并存——胜率含义从「方向对错」渐变为「相对强弱」，过渡期解读报表时注意口径切换点
  （2026-12-02 起新行）。
- judge（阶段B）开启时 LLM 判定的仍是主窗口 verdict；排序型 note 已进 payload 供 judge 参考。

---

## 附录 BB · 2026-12-03 分析质量治理批次：污染闸门 + 提示词瘦身 + 技能体系外置 + 同轮去重 + 写侧 session 分桶（用户裁定逐批推进）

> 出处：用户提出「同一模型下 300324 分析质量差」的三个假设（①上下文污染 ②内部提示词
> 污染 ③系统设计不合理），查证后全部成立并按优先级修复；随后用户裁定按 P0→P1→
> Anthropic 标准化→MiMo 技能机制→P2 顺序逐批落地。本附录是**全批次收口登记**。
> 纪律：同附录 Z——正文历史数字不擅改，本附录为唯一登记处。

### 1 诊断结论（修复依据，全部有证据）

三假设权重排序：**上下文污染最大、提示词污染次之、系统设计是放大器**。

| 根因 | 铁证 |
|---|---|
| 记忆/RAG 污染 | trace 10691（14:46 轮）输出出现「GBDT 粗筛名次 186/200（来源：会话记忆）」——数字只允许「本轮工具输出/本轮计算」，该来源非法。链路：`qd_agent_messages` 表 `session=default` 大杂烩（交互问答 + market-screener 定时播报 + 自选股操作同桶）→ `ChatHistoryRetriever` 以 `session_id=None` 全库 OR 分词召回（日志实锤 `session=all` 召回 3 条）→ `_relevance` 二元组闸门形同虚设 |
| grounding 机制盲区 | 原 `check_grounding` 是**比例式**判定（≥4 个数值且溯源率 <30%/50% 才拦）⇒ **单点污染数字永远漏网**（trace 10691 的污染数字只有 1~2 个，闸门根本不看它） |
| 提示词污染 | `qd_system.txt` 84 行/6,625 字金融域硬纪律使输出模板化；「历史数字可引用须标注来源」与「价格/均线必须本轮复核」自相矛盾 |
| 编排层放大 | trace 10691 一轮问答重复派 market-screener 3 次、烧 235,358 token/116 秒；对照 16:23 收盘轮（10706）仅 5 工具/5.8 万 token/13 秒反而更聚焦 ⇒ 护栏缺失是放大器不是根因 |

附（写侧分桶的数据证据，P2 立项依据）：`qd_agent_messages` 中 `session_id='default'`
**累计 357 条**（2026-11-13 起持续新增，最近一条 2026-12-03 20:30），内容三类混装——
定时播报（「现在买什么股?」每 5 分钟一条）、自选股操作、交互问答（「300324 该如何
防守」）。根因：`message_queue.submit()` / CLI / `run_agent()` / `chat()` 四入口默认
会话名同为 `'default'`，独立短进程播报（日志证据：每条播报前都有「MQ 已启动 4 个
worker」）与交互问答写进同一历史桶。

### 2 落地清单（八批，生产码）

| 批次 | 文件（锚=函数/模块名） | 内容 |
|---|---|---|
| **P0-a 数字纪律硬校验** | `utils/grounding.py::check_illegal_sources`、`qd_grounding.py::_grounding_violation` | 新增「非法来源」逐处命中即违规（「来源：会话记忆/记忆/RAG/参考资料」等），**前置**于原比例式溯源闸门；单点污染数字不再漏网。根因是比例式判定对单点污染结构性失明 |
| **P0-b 检索收紧** | `qd_service.py::_relevance`、`_rag_block`、`rag/retriever.py::ChatHistoryRetriever.retrieve` | ① query 含 6 位股票代码时要求 text 完整含同一代码，否则 0 分（数字边界防前缀碰瓷）；② `_rag_block` 对 `source=chat_history` 非本 session 文档**直接丢弃**，保留者加时间戳信封 `[历史会话·时点·非本轮数据]`；③ 补 `retrieve` 的 `intent` 参数签名兼容（预存缺陷：单路部署形态下会 TypeError 静默 fail-open） |
| **P1-A2 提示词瘦身+金融纪律外挂** | `prompts/qd_system.txt`、`qd_service.py::_finance_discipline_block` | 84 行/6,625 字 → 60 行/2,032 字；三段金融纪律迁入 `_finance_discipline_block`（finance 门控注入 + `QD_FINANCE_DISCIPLINE_INJECT` 回滚开关）；「历史数字可引用」与「必须本轮复核」矛盾条款合并为单一口径 |
| **P1-A3 重活分发瘦身** | `prompts/qd_system.txt` §重活分发、`prompts/dispatch_card.md`、`run_skill` docstring | §重活分发 13→6 行；空/非空结果纪律迁入 `run_skill` 工具 docstring + `dispatch_card.md` 自持（框架通用性裁定：技能怎么运行是 SKILL.md 内部事务） |
| **Anthropic 技能标准化** | `skills/auto-backtest|market-prediction|strategy-debug` | 代码 `git mv` 至 `scripts/`（SKILL.md + scripts/ + references/ 渐进披露），`skill_run.py` 注册裸名改 `skills.{name}.scripts.run`，`utils/prescan.py` 同步 |
| **MiMo 技能机制** | `skills_adapter.py::_default_dirs`、`match_skills_bm25`；`qd_service.py` 技能块 | ① 发现根加 `.agents/skills` + `QD_SKILL_ROOTS`（同名后扫出者覆盖）；② BM25 三段置信 auto≥0.24/rank≥0.12/drop（实测校准）；③ rank 段一行名单不注正文；④ 多技能编排：显式点名扫描（绕金融闸门）+ `MAX_AUTOLOAD=3`（`QD_SKILL_MAX_AUTOLOAD`）+ ≥2 注入附 `[多技能编排]` 分工提醒；⑤ skill-creator 拷至 `.agents/skills/`（自带 validator PASS）。规格真源 `docs/compose/spec/skill-multi-injection.md` |
| **P1 同轮去重护栏** | `tools/exec_tools.py::_skill_dispatch_registry`/`_dispatch_key`/`_dedup_reply`, `run_skill` | 同一 run 内**同名同参**二次派发直接短路回上次结果（附 `dedup_notice`），不建作业目录、不起子进程；失败也纳入去重（话术指向改参/排查）；状态挂 `qd_hooks` **每轮**钩子字典（run 重建即清零，不跨轮残留）；无活动 run（脚本直连/单测）降级 no-op。去重键对参数做规范化（JSON 键序/空白无关，空参 ≡ `{}`），同名异参照常执行 |
| **P2 写侧 session 分桶** | `session_names.py`（**新文件，唯一真源**）；`message_queue.py::submit`、`qd_service.py::chat`、`agent.py::run_agent`、`cli.py` | 空/None/legacy `'default'` → 派生独立桶 `adhoc:<uuid12>`；`cron:<job_id>`/`user:<ns>:<sid>` 显式桶原样保留；CLI 默认改**进程级** `cli:<pid>`（同进程多轮共享、跨进程隔离）。四入口签名默认值全部改为 None 并过 `normalize_session_id`。**历史 357 条 default 行不迁移**：读取侧已有 session 过滤闸门（P0-b），且不再有新写入 |

### 3 守卫与回归

- 新增守卫（`scripts/qd_smoke.py`）：**test_46**（13 断言，P0 污染闸门）、**test_47**
  （14 断言，技能发现根 + BM25 分级）、**test_48**（多技能编排四判据）、**test_49**
  （12 断言，同轮去重：no-op 降级/键规范化/同参短路复用 job_dir/异参放行/失败短路/
  注销清零）、**test_50**（5 断言，session 分桶：派生独立/显式透传/四入口签名防回退/
  cli 进程级）。
- 真实 DB 端到端（P0-b）：全库召回 3 条，保留 2 条当日 300324 诊断（带信封），跨日
  旧分析（现价 73.58）被代码硬约束拦掉；跨 session 场景 3 条全拦零注入。
- 对照实验（P0 修复时）：逆向恢复改前状态跑基线 vs 改后，6 个 FAIL 逐条一致、
  零新增失败。
- **收口基线（2026-12-03 晚全量）**：`qd_smoke --with-env` **353/361 · 6 failed ·
  2 skipped**（50 个 test 函数）。⚠️ 与 §9 所记 2026-10-22 基线「259 项/40 函数」
  之间是口径沿革（38~50 函数各批增量），不可直接比大小。**6 个 failed 与 8 批改动
  无关**，根因是 `skills/market-screener`/`skills/stock-analyzer` 目录在工作副本处于
  删除态（`git status` 显示 D，rar 归档留在目录里）而 test_32/33 等技能断言依赖磁盘
  目录——见 §5 待办②。
- 技能链 pytest（6 文件）：88 passed。

### 4 env 新增

`QD_FINANCE_DISCIPLINE_INJECT`（默认 1=注入金融纪律块；0=回滚开关）、
`QD_SKILL_ROOTS`（附加技能根，分号分隔）、`QD_SKILL_MAX_AUTOLOAD`（多技能点名单
注入上限，默认 3）。

### 5 已知边界与待办（登记不动）

1. **后端未重启**：八批改动全在源码、debugpy 启动的旧进程缓存旧模块**不热加载**——
   不重启不生效（与 2026-12-02 eltdx 收盘双通道同坑）。重启后首个交易日 15:01
   auction_close_1501 才走新逻辑。
2. **market-screener / stock-analyzer 目录裁定**：工作副本 D 状态待用户确认是故意
   重构（正式登记 + 摘除依赖断言）还是误删需恢复；6 个预存 FAIL 的唯一根因。
3. **RAG hybrid（FTS+pgvector 双路）**：用户裁定**先不改**。前置事实已查：PG 18 只装
   `pg_trgm`（`vector` 扩展不可用，需管理员安装）；`.env` 无 `EMBEDDING_*` 配置
   （embedding 未启用）。
4. **分析质量三支柱方向**（用户裁定**暂不做**，结论留档）：「RAG citation + T+n 可
   复现计算 + 不可变审计」经代码核对后修正为落地顺序
   **P0 审计拆分（append-only+哈希链；现 `qd_agent_traces` 会被评测 UPDATE、回测
   审计 jsonl 有 TTL 真删）→ P1 证据对象与引用契约（现 `_rag_block` 裁 300 字纯文本
   丢弃 doc_id/as_of，引用锚点不存在）→ P2 时点数据快照+重放（现 `_repro_meta` 记
   录但 seed 空/temperature 0.1/模型别名漂移，实时工具结果无 as-of 落档）→ P3 检索
   citation（语料定为文档/技能 references，勿拿聊天历史当主战场）**。
5. **P1 去重护栏的一个取舍**：失败结果也纳入去重——同名同参失败重试不会变好；若
   需「失败放行一次」的语义再调 `_dedup_reply` 分支即可。

### 6．补登三笔：R1 两轮演进 + R3 输出契约（2026-12-03 深夜～12-04 凌晨）

> R1 根因定案（用户点破「preselect 选择了工具没有同步调用，是编排或代码 bug」）：
> mimo 框架无 bug——`agents/default.py::_run_tool_calls` 对同一步多 tool_calls 用
> ThreadPoolExecutor 并行（`tool_parallel_workers=8`，trace LLM#2/#3 已证明模型可
> 一步多发）。断链在中间编排层：`qd_preselect` 的唯一消费 `activate_tools(selected)`
> **只放行 schema、零执行**——preselect 花一次 LLM 调用选对的工具集，答案被扔掉一
> 半；执行权全交主对话模型，后程退化一步一工具串行，15 步 × 每步重发 ~20k ⇒
> 220k 熔断。R3 前置诊断同轮给出：根因链 = 预算记账按请求全量累加（第 14 步恰好
> 烧穿 200k）+ 软收尾 prompt「不要展开新的取数」令分析阶段被挤掉（模型只能交
> 「初步结论+4 项待补取」）+ 分析方法论在 qd_system.txt 瘦身时被裁掉未外挂。

| 笔 | 裁定/内容 | 状态 |
|---|---|---|
| **R1 v1 提出即撤回** | 用户裁定：`_FINANCE_INTAKE_TEXT` 硬编码工具名清单**不可行**——工具面一变静默腐烂、每类任务手写清单不可扩展 | 已干净撤回（qd_service 三处 + test_51 同步删除，基线复原 353/361）。撤回当日顺带发现：被删的 stock-analyzer SKILL.md 精确预言了 22:30 trace 的事故（「不要在主对话逐个取数工具拼答案」），判定病灶是**缺技能载体**而非缺清单 |
| **R1 v2 落地**（preselect 选中即执行） | ① `PreselectMeta` 加 `preexec`/`preexec_params` 字段（声明随工具文件走，无中央清单，承接 2026-11-28 解耦方案）；② 7 只读取数工具打标：get_realtime_quote/agent_get_kline/technical_analysis/get_chip_distribution/get_fund_flow/get_stock_sector_info/get_dragon_tiger；③ 新文件 `qd_preexec.py`：ThreadPoolExecutor 并行代跑、整体 deadline 20s（**逐 future 收割**：`result(timeout=max(0,remain))`，deadline 到时已完成者照收——实施中修复的收割顺序 bug；`shutdown(wait=False, cancel_futures=True)` 防 join 慢线程）、单结果 2200c 截断、失败如实披露、fail-soft；④ `qd_service` 在 `preselect_prerun` 后接线（**有标的才代跑**），`_prefetch` 新增 `preexec` 块（ran/timeout/elapsed_ms 进 trace）；⑤ test_51（11 断言），含**签名守卫**：构造器输出 ⊆ 工具签名且覆盖必填参（签名漂移当场炸，防腐烂） | ✅ 见下方验证 |
| **R1 v2 验证（2026-12-03 23:31 同题重放）** | preexec 代跑 5 工具 2.18s；模型学会一步并行（LLM#3 单步 6 工具）；run **5 步 LLM / 67.9k token**（修复前 15 步 / 236k，**-71%**）；收尾 **Idle**（修复前 budget_wrapped）；claims 10（前 5）。附录 BB §1 表格同列「慢工具超时」问题已由并行收割自然消化，tail_scores 仍未标 preexec（137s 超 deadline，白标不标） | ✅ |
| **R3 落地后即撤回（2026-12-04 凌晨，用户裁定）** | 曾落地：`_FINANCE_ACTION_TEXT` + `_finance_action_block`（首行结论/阶梯三元组/盈亏比<2/仓位档位/禁区/情景表/禁自拟概率，开关 QD_FINANCE_ACTION_INJECT）+ test_52。交付后用户裁定**回退**，全部干干净净移除（qd_service 常量+函数+接线、test_52 及注册）；本行保留登记作历史。当日的「证据密度够、决策密度不够」诊断结论仍有效，待新方案裁定 | 🚫 已撤回 |

- **R3 回归口径**（因并行改造链污染全量，改隔离验证）：落地时 test_46/47/48/50/51/52
  六守卫单 64 断言全绿；**撤回后**同集合（去 test_52）复跑验证零残留。
- **⚠ 并行改造链（用户本人，2026-12-03 23:44～12-04 00:08）**：skills_adapter（技能
  入口三段发现：frontmatter `entry_funcs`/`SKILL_DEFAULT_ENTRY`/约定俗成
  run|main|start，删 `KNOWN_ENTRY_FUNCS` 裸名白名单）、`_FINANCE_DISCIPLINE_TEXT`
  拔插化（去 get_tail_scores/get_market_flow_state 硬编码工具名，改
  search_resources 动态发现）、rag/retriever、postgres_fts、agent.py、qd_config、
  flask_app、chain/evaluator|claims|store。**该链引起的测试断言漂移**（全量从 6
  failed 涨到 11）：test_49③④（strategy-debug 入口只剩 debug_strategy）、
  test_41 R1-②b（discipline 文本锚点）、test_42 OPENAI_MAX_TOKENS 双源计数、
  「执行型技能真实跑通/执行型命中→分发卡片」两处技能链路的。**跟进修测属该链
  收口后的活，本次不动**（避免与进行中的改造互相覆盖）。
- **遗留待办追加**：① tail_scores 当日缓存（收盘后口径不变，137s 慢工具的根治）；
  ② 普通工具同轮去重（非 run_skill 系）待接管方案；③ R2 熔断收尾文案改写
  （wrapup_budget_hint.md「把已取到的交出来」→「用已取数据完成完整分析」）——
  R1 v2 后预算基本烧不穿了，优先级降；④ 全部改动（含 R1 v2）**需重启后端**才
  生效；⑤ 「证据密度够、决策密度不够」的输出结构问题在 R3 撤回后**悬置**，
  载体方案（提示词外挂 vs 技能化）待用户重新裁定。

> AI生成
