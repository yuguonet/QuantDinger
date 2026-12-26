# app/agent 约束规范 v2（完善版）

- 适用对象：`backend_api_python/app/agent/` 的一切代码/配置/文档修改者（人类与 AI 同权同责）
- 生效范围：文件新增、修改、删除、重构；不溯及既有存量（存量渐进收敛；原引用的 `app_agent改进方案_20261214.md` 不在仓库内，已移除悬挂引用）
- 与设计文档关系：详细设计优先于本规范的"做法"，本规范优先于一切的"边界"；冲突时先停手、在 PR/文档中声明后再动
- 版本：2026-12-14，由审计（`app_agent审计报告_20261214.md`）暴露的 33 项架构违例反推完善

---

## 1. 分区定义（一切判定的前提）

约束的松紧随分区不同。**先判定代码住哪，再判定适用哪条**。

| 分区 | 代号 | 范围 | 领域内容 | 外部依赖 | 硬编码 |
|---|---|---|---|---|---|
| 框架核心 | CORE | agent.py、llm*.py、message_queue.py、flask_app.py、cli.py、mimo_boot.py、modpath.py、paths.py、log.py、constants.py、session_names.py、qd_*（骨架：hooks/budgeting/config/plan/tool_face/upstream_compat）、capabilities/、plan/、tools/ 框架件（_base/_provider/_runner/_schema_gen/_fn_adapter/_availability/_observe/_serialize/mcp_client/resource_catalog）、chain/ 通用内核（schema/store/label_spec/condition_eval/applicability/aggregator/evidence/prediction_contract/intake/account_store/claims 契约区机制）、cards/ 框架件（registry/runtime）、memory/、rag/ 框架件、resolvers/ 框架件、utils/、exec/、audit/、prompts/ 通用件 | **零容忍** | **零容忍**（标准库 + 明确列名的三方库除外） | 零容忍 |
| 域插件位 | PLUGIN | tools/<domain>/、skills/<domain>/、cards/ 域卡（generic:false）、domain_profiles/、resolvers/domain_resolvers/、prompts/ 域件、以及规划中的 domain_packs/<domain>/ | 允许（这是它们的职责） | 允许依赖"域基础设施"（本项目数据层/领域服务）；**禁止**依赖 CORE 私有符号 | 允许"域常量"（见 C10 分级） |
| 装配层 | WIRING | agent.py 的装配段、flask_app.py 的启动段、mimo_boot.py | 允许出现域装配（实例化域插件） | 允许（装配就是接线的职责） | 允许配置默认值 |
| 豁免区 | EXEMPT | `tmp*`/`test*`/`del*` 目录及文件、`cards/tests/`、各 `__main__`/CLI main、scripts/ 一次性探针（**仅探针**；scripts/ 下常驻/生产入口仍按 CORE 口径审） | 允许 | 允许 | 允许（但建议同样自律） |

判定方法：新文件落地前先归区；归区有争议 → 按更严的一档执行。

**唯一最终标准（一句话）**：*CORE 内零领域名词、零外部项目依赖；域内容只能以拔插形式住 PLUGIN。*

---

## 2. 约束条目

每条给：规则 → 目的 → 明确禁止（含审计实例）→ 判定方法。

### C1 封装与边界（双向）

**规则**
1. **外 → 内**：agent 目录外的代码只允许依赖对外接口面（`app/agent/api.py` facade、各包 `__init__.py` 明示导出、文档化的稳定入口），禁止 import agent 内部实现模块（下划线模块、二级子模块深处）。
2. **内 → 外**：CORE 不 import `app.*`（agent 以外）的任何模块；PLUGIN 可 import 域基础设施（`app.data_sources`/`app.services` 等）但禁止掏对方私有（`_` 模块/`._attr`）；WIRING 可装配一切。
3. 需要宿主能力（DB/日历/认证/调度）时，CORE 定义**端口小接口**（Protocol），WIRING 注入实现；缺省实现 fail-soft（显式"不可用"态，不静默）。
4. agent 内部模块之间：同包内相对导入；跨包不 import 对方下划线私有符号；卡片/技能只准依赖"稳定 API 面"。

**目的**：agent 是可迁移子项目（paths.py 已立此志）；封装破口双向都会反噬（审计实证：外部直调 `tools.finance.screener_tools` 3 处；`backtest_bridge` 掏 `market_cn.auto.core._paths`；`postgres_memory` 掏 `conn._conn`；依赖铁律逼出 app/tasks"带出处复制"）。

**禁止**
- CORE 里出现 `from app.utils…/app.market_cn…`（审计 198 处外向依赖的根治口径）
- 任何模块 import 另一模块的 `_` 私有名
- 外部新代码继续 import `app.agent.<内部模块>`（应走 facade）

**判定**：grep 守卫（CORE 清单内无 `app\.(utils|market_cn|data_sources|services|watchlist|tasks|routes)`）；外部 import 白名单守卫；`conn._conn` 类穿透 grep 清零。

### C2 领域中立

**规则**
1. CORE 零领域名词：金融/股票/A 股的**词表、模块名、表名、代码正则、阈值、枚举值、提示词、注释中的领域假设**一律不得出现。
2. 领域逻辑只能以拔插单元存在于 PLUGIN：词表、抽取器、上下文注入块、拦截语义、取数/判定 adapter、域提示词——每类都要有框架插槽（接口/协议），域包实现并声明注册。
3. 框架扩展机制必须"注册式/声明式"：新域接入 = 新增插件单元 + 注册声明，**不改框架代码**。若发现"加一个域要改框架里的 dict/清单"，即违例。
4. 领域默认值也属领域名词（如 `domain="finance"` 兜底、`_INDEX_CODE="000001"`）——放插件声明。

**目的**：换领域/换市场即失灵的代码都是伪框架（审计实证：loader 的 "lhb" 让位词表、scanner 的 17 个 `app.market_cn.*` 清单、tool_plan 的金融工具名映射、detect_market 币种白名单、trace_collector 的买卖方向抽取、`_RESOLVERS={"finance":…}`）。

**禁止**
- CORE 里存任何"领域同义词表/触发词/黑白名单"
- 用 `if domain == "finance"` 在 CORE 做分支（应由插件行为差异承担）
- 领域提示词住框架 `prompts/`

**判定**：CORE 清单 grep 领域词包（股票|涨停|跌停|龙虎榜|lhb|kline|K线|个股|打板|竞价|T\+\d|CNStock|60\d{4}|30\d{4}|…）；"加域只加文件"演练（接入一个假域 pack，框架 diff 为空）。

### C3 工具预选

**规则**
1. 预选的唯一目的：**控制单轮暴露给模型的工具数量**。任何预选设计以"减少工具面"为判据，不为准确率堆复杂度。
2. 预选失效时必须有显式降级路径（全量/分层），且降级可见（日志/trace），不许静默空池。
3. 兜底机制要么真接线、要么删除。**禁止"宣称三层兜底、实际一层"**（审计实证：`detect_domains` 恒返回 `[]` 使 fallback/R1 补位/域缩目录全死，docstring 仍承诺三层）。

**判定**：预选链路每层有集成测试；死路径扫描（定义后无调用的兜底函数）。

### C4 拔插与发现（skills/tools/cards）

**规则**
1. 发现机制 = 目录扫描 + docstring/manifest 声明，**无手工注册清单**。确属契约的白名单（如元工具）必须：单点常量 + 契约测试 + 文档明示"这是显式契约"。
2. 完全兼容 OpenAI function calling：`{"type":"function","function":{name,description,parameters}}` 信封；schema 由标注正确生成；**标注必须与实现一致**（参数类型/可选性/默认值）。
3. 拔插件与代码"无硬连接"：框架不认插件的**名字**，只认**能力**（dispatch 协议、dimension 标记等从声明派生）。审计实证违例：`_SKILL_DISPATCH_TOOLS=("run_skill",)`、注入文案写死 `run_skill(name=…)` 调用协议、`force_tools.append("run_skill")`——工具改名需同步改 4 处，即硬连接。
4. 插件**反向**禁止依赖框架私有实现（审计实证：`skills/market-screener/run.py` import `tools._base`/`tools._fn_adapter`）。插件只用稳定 API 面。
5. manifest 的声明必须被消费（`depends` 声明了就做拓扑排序+循环检测），声明不消费 = 假契约。
6. 拔插件必须可独立开关：禁用任一插件，框架与其余插件照常工作。

**判定**：改名演练（把一个工具/skill 改名，改动点 ≤1 处）；禁用演练；schema 快照测试；docstring 扫描断言。

### C5 框架主体最小化

**规则**
1. CORE 每个模块单职责；单文件超 ~800 行需说明理由（文件长度本身不违规，**职责混杂**才违规）。
2. 主执行路径只留调度：特判/熔断/门禁一律走注册式插槽（interceptor/guard 链），不内联堆叠。审计实证：`_execute_action_impl` 8 段按事故日期堆叠的内联特判，而 `add_action_interceptor` 插槽就在旁边。
3. 新增框架能力前先问：这是通用能力还是第一个域的特例？特例住插件位，等第二个域出现再考虑抽象。

**判定**：主函数行数/圈复杂度趋势；"每段特判是否有对应插槽"评审。

### C6 prompts 纪律

**规则**
1. 框架 `prompts/` 只放通用行为件；域提示词随域插件走。
2. 提示词集中管理：行为指令要么在 `prompts/`，要么在单一 `prompt_fragments` 模块，**禁止散落业务代码**（审计实证：plan/catalog、resource_catalog、exec_tools docstring、qd_service 注入块里藏了大量指令文案，与 prompts/ 双轨）。
3. 框架的 bug/约束不能靠提示词解决——提示词是给模型的行为引导，不是代码缺陷的创可贴。
4. 同语义文案全仓一处；改口径只改一处。

**判定**：grep 提示性祈使句（"禁止/必须/应当"）在代码中的分布；关键句重复度检查。

### C7 根因修复（反补丁）

**规则**
1. 修 bug 先写根因（一行"根因：…"进 commit/PR 描述或代码注释），修法对根因，不对症状。
2. **2 处及以上重复即收口**单一真源（项目老规矩，重申并强化）：含"SQL 版/Python 版"双实现、"与前端/与某模块保持一致"人肉同步、复制粘贴带出处。
3. 禁止：兜底掩盖根因（fail-open 吞掉资源类错误）、同因不同修（同一类 bug 修了 3 处留 2 处复发口——审计实证 env 裸解析）、调试残留（print/临时开关长期化——审计实证 stdout print）、死代码养 bug（无消费方的实现里藏着 schema 读错层——审计实证 candidate_index）。
4. 注释必须与实现同步。"惰性/幂等/时序/一致性"类声明必须有断言测试，否则删掉声明。
5. 矫枉不正：修 A 不顺手改 B；较大变动先出方案。

**判定**：`func_overlap` 式重复度自检；"两分支相同"静态检查；注释声明 ↔ 断言测试配对清单。

### C8 运行时文件路径

**规则**
1. 运行时读写只允许 AGENT_ROOT 子树（`paths.agent_path()` 为唯一入口）；产物（traces/data/tmp/logs）一律落子树内。
2. 禁止依赖仓库根文档（AGENTS.md/docs/CLAUDE.md 等）与仓库根资产——Docker 部署边界 = 文档边界。
3. 例外仅限装配层读一次宿主 `.env`（`QD_BACKEND_ROOT` 等显式 env 亦可）；技能目录等外部资源必须 env 显式声明，默认限子树。
4. `parents[N]` 深度定位一律走 `paths.py`（它就是为此存在）。

**判定**：Path 消费 grep 守卫（白名单）；Docker 构建内跑 smoke（子树外文件不存在时全绿）。

### C9 对外接口稳定

**规则**
1. 已导出的名字不删不改签名；必须变更 → 旧名 re-export/适配 ≥1 个版本周期 + 文档标注弃用。
2. **接口不撒谎**：参数必须生效、返回与文档一致、失败要显式（审计实证：`_get_actual_return(market=…)` 参数无效；`get_history(limit=0)` 三后端三种语义）。
3. 多实现的接口遵循里氏替换：同一接口方法在所有后端行为一致；扩展能力用 Protocol 显式声明（如 `SearchableMemory`），不静默多出方法。
4. 对外契约的变更说明写入模块 docstring（保持对外接口文档完整）。

**判定**：导出面快照测试（diff 即告警）；后端一致性矩阵测试；参数生效断言。

### C10 硬编码分级

**分级**
- **禁**（任何分区）：魔法数字裸写（无名阈值）、复制的外部一致性常量（"与前端完全一致"人肉双源）、写死的清单冒充通用机制。
- **插件位可存**：域常量（指数代码、市场规则、数据源 URL）——要求：模块级命名常量 + 一句用途注释 + 收敛单源；能配置化的走 env/配置。
- **配置优先**：provider 表、守卫正则、阈值、路径、开关 → env/配置文件/策略文件（安全规则适合可审阅的策略文件，改规则不发版）。
- 例外必须以**可拔插形式**存在（插件/卡片/工具/策略文件），并在文件头注明"这是拔插化的硬编码"。

**判定**：裸数字字面量 lint（比较/阈值场景）；双源一致性检查入 smoke（或生成式同步）。

### C11 并发与状态生命周期（新增，源自审计 bug#2 等）

**规则**
1. 跨请求共享的可变状态必须声明归属：进程级/会话级/run 级/线程级，并有明确的创建-销毁边界；run 级状态随 RunContext 走，禁止挂动态属性靠人肉清零。
2. 注册-注销、check-then-set、去重占坑等临界区必须原子（锁/单线程归属/原子结构）；键粒度与并发粒度一致（并发以 run 为粒度，键就不能是 session）。
3. 超时/中断的收尾路径必须置停止位，禁止孤儿执行继续烧资源；所有入口（SSE/CLI/MQ/agent）走同一收尾 helper。
4. 中断/异常/状态用枚举与类型表达，禁止类名字符串/文案前缀当契约。

**判定**：并发交错测试（双 run 交错、双线程 init）；`type(e).__name__` grep 清零；状态字面量 grep 清零。

### C12 输出、日志与可观测（新增，源自审计 bug#1）

**规则**
1. **stdout 是结果通道**：日志/调试/进度一律 stderr 或 log 文件；禁止 print。全量 prompt/输出留存走统一捕获通道（llm_capture 形态）。
2. 不落敏感信息到 stdout/trace（完整 system prompt、用户历史注入块、凭据）；trace 采集遵守脱敏。
3. fail-open 只用于可降级的功能；资源类失败（loop/连接/写盘）必须计数可见，不许静默吞。
4. 观测代码自身不引入竞态（计数器/序列号加锁或 thread-local）。

**判定**：`tests/test_v9_stdout_hygiene` 常驻；管道消费 smoke（`cli | cat` 纯净）；失败计数覆盖测试。

---

## 3. 执法：守卫自动化（约束不进 CI 等于没有）

按优先级入 smoke/CI：

| 守卫 | 对应约束 | 形式 |
|---|---|---|
| stdout 管道纯净 | C12 | 既有 v9 测试 |
| CORE 无 `app.*` 外向依赖 | C1 | grep 清单守卫 |
| 外部 import agent 走 facade 白名单 | C1 | grep 守卫 |
| CORE 零领域词包 | C2 | grep 词包（词表文件本身可配） |
| 无 `_` 私有符号跨包引用 | C1/C4 | grep |
| `int(os.getenv` 裸解析清零 | C7 | grep |
| 状态字面量/类名契约清零 | C11 | grep |
| Path 消费白名单 | C8 | grep/AST |
| 导出面快照 | C9 | 快照 diff |
| 改名演练/禁用演练 | C4 | 定期手动 + 契约测试 |
| 预选各层集成测试 | C3 | 既有 plan 测试补齐 |

Review 清单（PR 自查 5 问）：① 改动落在哪个分区，适用哪档？② 有没有新的领域名词进 CORE？③ 有没有第二处同码？④ 接口/参数还诚实吗？⑤ 守卫会不会红，红了是守卫要更新还是改法违规？

---

## 4. 例外流程

确需违反（如性能妥协、上游限制）：
1. 在触点旁注释 `# CONSTRAINT-EXCEPTION: Cx，原因，豁免期限/条件`；
2. 同步记入本文件附录"例外登记"；
3. 例外默认限期（建议 ≤1 个迭代），到期未消即升级为 issue。

## 5. 附录 A：反模式速查（全部来自审计实例）

| 反模式 | 实例 | 违反 |
|---|---|---|
| 调试 print 长期化 | llm.py seq=1 全量 prompt 上 stdout | C12 |
| 键粒度错配 | 钩子按 session 键控、run 并发串扰 | C11 |
| 参数撒谎 | `_get_actual_return(market=…)` 无效 | C9 |
| 配置悬空 | domain_adapters.json 声明在仓库无 | C7 |
| 类型假装修了 | `Tool.parameters` 拿到 Field 对象 | C7 |
| 清单冒充机制 | scanner 17 个模块名、tool_plan 工具名映射 | C2/C4 |
| 词表进机制 | loader "lhb" 让位词、func_overlap 金融词 | C2 |
| 私有穿透 | `conn._conn`、`market_cn.auto.core._paths` | C1 |
| 带出处复制 | app/tasks 复制 modpath/方向词表 | C7 |
| 一列五用 | qd_agent_weights 的 weight 列 | C7 |
| 双实现豁免 | claim 去重 SQL/Python 两版 | C7 |
| 死路径养 bug | candidate_index 读错 schema 层级 | C3/C7 |
| 文案当契约 | TRANSIENT_CONTROL_MARKERS 9 处前缀指纹 | C11 |
| 注释失实 | "惰性初始化"实为 import 即跑 | C7 |
| 兜底吞根因 | asyncio.run 跨 loop 失败被 fail-open 吞 | C7/C12 |

## 6. 附录 B：例外登记

| 触点 | 约束条目 | 原因 | 期限 |
|---|---|---|---|
| `routing.py::_ROUTING_KEYWORDS` | C2 | 词面路由基础设施（设计坑 2）；`code`/`data` 以 enabled=False 预留、暂无卡片，待补 data 卡片后迁 `domain_keywords` | 随 data 域卡片建设收口 |
