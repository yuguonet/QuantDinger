# mimoagent / smolagents 取长补短分析 + 内核重构总纲审计（参考）

- 产出：CodeBuddy / 2026-12-19（本文件为本会话分析结论的沉淀稿，只落盘自身，未改任何其他文件）
- 性质：**分析参考**，不是实施清单。实施状态以代码实测与后续对账为准。
- 输入：仓库根 `mimoagent_vs_smolagents_分析.md`（上游两框架源码级分析）× app/agent 代码实况对账（实测日期 2026-12-19）。
- 被审对象：`内核重构_总纲_20261218_TraeCode.md`；前序：`去mimoagent_内核自持方案_20261218_TraeCode.md`。
- 定位原则：行号随风漂移，定位以符号名/文件名为准；引自上述两份 2026-12-18 文档的行号均属转引。
- 用户观点输入（2026-12-19 会话确认）：smolagents 将动作写成代码片段的优势明显、一定程度能提智——本文件第三节按此方向展开论证与落地设计。

---

## 一、总结论（三条）

1. **mimoagent 的核心长处 app/agent 已基本"取"完，且多处已超越上游**（预算收尾、轮界压缩、跨轮防泄漏都是本地增强）。内核已 vendor 压平为 `app/agent/kernel/`（实测：app/ 内 `import mimoagent` 零残留），再从 mimoagent 抄大件已无增量。
2. **smolagents 侧只剩三类真东西可取**：步数打满后的收尾合成（provide_final_answer 模式）、K3 code_call 落地时的三条运行时教训、以及一条必须做的依赖清理——`requirements.txt:44` 仍 pin `smolagents[openai]>=1.26.0`，但全仓已无一处 import。
3. **当前最大的"补短"不在抄框架，而在把已定方案执行完**：B0 内核行为测试未建（`app/agent/tests/` 仅 `test_hook_registry.py` 一个测试文件）、B4 未签最终验收绿、40 失败基线未对账。两个上游的任何长处都不如"循环边界行为无测试覆盖"这一条风险大。

---

## 二、上游长处 → app/agent 现状对账（四分类）

### 2.1 已继承（vendor 自 mimo，勿重复建设）

| 分析文档条目 | app/agent 实况 |
|---|---|
| 三态退出 / FormatError 喂回 / 空响应检查 | `kernel/loop.py` + `kernel/errors.py`（B0 要求固化测试，见 4.2 A2） |
| run_one 从不抛异常 + 并行 1:1 outcomes | `kernel/step.py`（`step()` 收集 tool_calls 后并行执行，`tool_parallel_workers=8`，`kernel/agent.py` 配置默认） |
| usage 差值计 token | 已用：`qd_budgeting.py` `_account_budget` 记账源 = 框架原生 `_last_request_tokens` |
| ToolOutput/ToolException 两分 | `tools/_fn_adapter.py` 完整保留 success=False / 异常两路（`:160-237`） |
| truncate_middle + 模型决定 compaction | `kernel/context.py` + `show_context_usage`（warn fraction 0.8）footer |
| antihack dummy 走 interceptor | `kernel/antihack.py`，Guard 仍是 action interceptor（AGENTS.md 明文） |
| subagent 共享 env 不共享 message、无嵌套 | `kernel/caps/task.py` / `actor.py`，`actor_max_concurrency=1` |
| 每 agent 独立步数计数 | 已踩坑并修：会话复用导致 `_steps_taken` 跨请求累积 → 每轮归零 + 预算计数器故意不跟归零（`qd_agent.py` 内注释） |
| 内核零角色提示词 | `kernel/agent.py` `_DEFAULT_SYSTEM_TEMPLATE` 一句中性引导，角色/领域提示词由上层注入 |

### 2.2 已超越上游（QD 本地增强，上游反而该学）

- **轮界主动压缩**（`qd_budgeting._maybe_turn_compact`，F12）：mimo 只有模型决定 Compact；QD 加了历史超阈值时轮界强压 + `on_compact` 卡片先注入外置工作记忆再压（CR-3 修复），压缩不丢台账。
- **预算熔断纯文字收尾** `_budget_summary_turn`（P0 事故产物）：比 mimo 的硬 `LimitsExceeded` 多一层"已取数据不白拿"。
- **步数余量收尾守卫**（余量 ≤2 时注入交付指令）：对上游硬截断的预补。
- **跨轮防泄漏**：每轮 run 前清上一轮残留的预算/步数/溯源/空回复/教训/案例控制消息，防止模型把"已停止探索"当本轮约束。
- **奖励层**：mimo 的 dataset/REWARD_MODES/rubric judge 是 SWE 评测件；QD 的 `chain/evaluator`（T+N 盘后验证 + 权重迭代）+ projection_shadow 回放对账，是金融域对等物且更强——奖励信号是真实盈亏，不是 rubric 打分。

### 2.3 真缺口（值得补，P1~P5）

- **P1 · 步数打满缺"最后一次合成"（取自 smolagents `provide_final_answer`）**
  现状：预算熔断有 `_budget_summary_turn` 收尾，但步数打满走 `status=="LimitsExceeded" and msg_text==""` → 只返回"请拆小分步重试"（`qd_agent.py` 空结果兜底分支），已取证据全丢。收尾守卫只预警不兜底——模型无视提醒时照样硬截断。
  建议：**以 trace 数据驱动**——先统计近段 `truncated` 状态出现频率；若常见，复用 `_budget_summary_turn` 机制做一次性冻结预算的纯文字合成轮（禁工具）。同时写进 B0 行为测试（"步数打满仍有合成收尾"断言）。注意与"已修项不叠加防护"约定平衡：拿数据说话再动手。

- **P2 · smolagents 残留清理（约束 12：清理废代码）**
  - `requirements.txt:41-54`：`smolagents[openai]>=1.26.0` 及其 built-in tool 依赖块——全仓零 import（grep 证据：app/ 无 `from smolagents|import smolagents`；agent 目录外仅 requirements/env.example 注释与 migrations SQL 注释），直接删，顺带消掉 open_todos 里"pin 1.27 实装 1.26"的版本错位悬案。
  - `env.example:334,417`：smolagents 时代变量（沙箱单步超时 / CodeAgent 生成上限）——核验无消费方后删。
  - `agent.py:292-298`："执行形态：固定 CodeAgent（工具=Python 函数，沙箱真 CPython 执行）"注释是 smolagents 时代遗物，现执行核是 MimocodeAgent 原生工具调用（`kernel/step.py` 从 response 收集 `tool_calls`）；`AGENT_TYPE` 校验 shim 是否保留需 Owner 裁定。
  - `migrations/*.sql` 的 "smolagents 最终规划" 列注释属历史 schema，只改注释无收益，不动。

- **P3 · K3 混合动作表示落地时，带上 smolagents 的三条运行时教训**
  1. **保留名预清洗**（`fix_final_answer_code` 的推广）：模型把保留函数名当变量赋值是高频 LLM 行为 bug，执行前需 regex/AST 预处理。
  2. **线程超时杀不掉**：smolagents 注释明确"线程无法强杀、后台线程仍跑"。code_call 的超时若是线程级会复刻此坑——要进程级隔离或协作式取消（本仓 `exec/job_runner.py` 已有子进程 + 杀树 + 停滞看门狗基建，复用即可）。
  3. **不重引 AST 白名单**：2026-09-14 用户已定调"去掉 import 白名单、沙箱辅助不约束、唯一保留防线=web_search 内部消毒 + 确认层独立"。smolagents 的 `LocalPythonExecutor` 白名单机制**不要**借回来，否则等于翻案；只需在 K3 文档明确声明"code_call 执行器不是安全边界"。

- **P4 · 工具错误语义收敛（mimo 纪律的最后一公里）**
  `_fn_adapter.py:37` 自记："本判据只作过渡垫——工具层应改用 ToolResult(success=False)/raise（B1/B2/B3）"。适配层已保语义，但工具层自身的返回约定未统一。挂进总纲 K4（pack 收编时顺手统一），不是新工程。

- **P5 · B5 上游跟进流程是唯一长期护栏（去mimoagent 方案已含，强调优先级）**
  vendor 后上游修复不会自动进来。分析文档第七节"易错点表"里每一条（`Context.run` 不可重入、dummy 必须走 interceptor、per-agent 计数……）都是上游踩过并修掉的真实事故——B0 的内核行为测试 + B5 的三方 diff 演练是这些资产不流失的唯一手段。B0 未做之前，不要先做任何 B3/K2 裁切。

### 2.4 明确不取清单（防矫枉过正）

| 不取项 | 理由 |
|---|---|
| smolagents AST 白名单解释器 | 与 2026-09-14 沙箱裁定直接冲突（用户已去 import 白名单） |
| to_dict/from_dict + Hub 序列化 | 无分享/版本化需求，纯增表面积 |
| managed agents 递归多层级 | kernel Task/actor 已够；"无嵌套"是 mimo 有意设计，金融写操作域尤其不该放开递归 |
| planning_interval 定期重规划 | QD 走预选 LLM + `update_plan`（模型驱动）+ `_qd_force_replan`，比定时重规划克制，符合"流程不为流程"；smolagents 的"去旧计划消息"思想在 QD 等价物 = plan 状态块**替换**而非追加，确认即可，无需新机制 |
| dataset env / rubric judge / REWARD_MODES | QD 的 evaluator + 回放对账是更强的域内对等物 |
| wrap-up hint 的 token 预算版 | 上游按 0.9×窗口注入收尾 hint；QD 已有步数余量守卫 + context_usage footer + 轮界压缩三件套，再加一层属重复防护 |
| SWE 评测专用件（git_leak_prevention、answer_leak_blocklist、per-file reset、docker/k8s/modal env、detached exec、18-type factory、blackbox CLI） | 裁切表已标裁，方向正确；其中 antihack 的 SWE 语义去留见 4.4 C1 |

---

## 三、code-as-action 的论证与 K3 落地设计（用户定调方向）

### 3.1 项目史证据（两条，都站在"要这条腿"一边）

1. **2026-09-14 已定调过一次**（沙箱与执行形态决策记忆）：CodeAgent 保持默认，理由正是反例「拉取北向资金并分析」= 取数 + **计算** + 判断——ToolCalling 要么算不对，要么来回多轮。当时终态是 Python 能力全开。
2. **总纲 K3（2026-12-18）已把这条腿规划回来**：「确定性操作走 tool_call，组合/计算/批处理走代码段」，且引用了"纯 CodeAgent 省 30% 步骤"的数据。

所以分歧不在"要不要 code"，在 **code 管到哪条边界**。

### 3.2 为什么确实提智——四个机制（第四个对本项目是独有红利）

1. **步数压缩 → 误差复利下降**：一个片段把 N 次工具往返折叠成一步，每省一往返就少一次"模型误读上一步输出"的机会；30% 步数节省的本质是误差累积面缩小，剩余上下文预算让给真实推理。
2. **计算精确性**：全市场扫描、指标计算、排序过滤在沙箱里精确执行——不经 LLM 口头算术。金融域里数字幻觉是直接亏钱项，这一条比省步数更值钱。
3. **表达力升维**：条件、循环、批处理、map/filter 是一阶能力；tool_call 要把这类逻辑塞进多轮 JSON 往返，模型实际在用自然语言模拟解释器。
4. **本项目独有红利：片段本身就是可复放的决策程序**——snippet 落 artifact store 后，"为什么算出这个结论"的计算过程变成一段可重放的显式文本，与「可回测 > 可解释 > 可复现」核心目标天然对齐。tool_call 序列也记在 trace，但"为什么这么组合"的意图只编码在代码里。

### 3.3 历史澄清：当初离开 CodeAgent ≠ code-as-action 输了

2026-09~10 从 smolagents 切到 mimoagent，动的是**外围工程**：908 行自建 `llm/` 抽象、graph/nodes 状态机、L1~L17 接线断链的温床（本项目头号 bug 类的发源期）。mimo 换的是循环/模型层/上下文/容错的工程质量，动作表示只是被顺带带走的陪葬品。2026-09-30 定调（`qd_agent.py` 文件头）原文是"mimo 原版为主、增强为辅"，没否定 code 表示本身。这段历史反而支持"要 code 腿"的论点：换掉框架后仍觉得缺了什么，所以 K3 又把它规划回来了。

### 3.4 纯 code 在金融域的三个真实代价——每一条都能设计掉

| 代价 | 实质 | 设计解 |
|---|---|---|
| 审计粒度变粗 | 三层追责建立在离散工具事件上；一团代码模糊了"哪份数据支撑哪个结论" | 片段内**每次工具调用单独落 trace 事件**（smolagents 内部就是这么记的），粒度不降 |
| 护栏复杂化 | 交易确认硬闸在 action interceptor；代码片段里嵌下单调用难拦 | **code leg 面只挂只读工具**——写操作根本不在代码面暴露，护栏复杂度归零，确认闸留在 tool_call 路径 |
| 格式失败税 | FormatError 恢复循环烧步数；模型代码能力弱时反复 thrash | 片段预处理（保留名赋值清洗）+ 失败优雅回落 tool_call；这正是"混合"比"纯"稳的原因 |

超时基建本仓已有现成轮子：`exec/job_runner.py`（F26-D1，子进程 + `kill_tree` + 停滞看门狗）——code_call 执行器直接复用，smolagents"线程超时杀不掉"的教训一并解决，符合复用优先约束。

### 3.5 K3 四条落地建议（把提智红利吃满）

1. **code_call = 读路径专属**：取数、计算、组合、批处理、跨源对账全放开；写/状态变更工具不出现在代码面的 schema 里。北向资金那个反例（取数+计算+判断）就是它的主战场。
2. **片段即 artifact**：每个 snippet 连同其 trace 事件序列落 `tmp/artifacts/`，上下文只留句柄——总纲的 artifact store 设计正好承接，"可复测"红利的具体形态。
3. **三件运行时预防**带上：保留名预处理、`job_runner` 级进程超时、`web_search` 消毒防线不挪位（2026-09-14 裁定不变）。
4. **验收加两个指标**：总纲 K3 已有"上下文 token 方差下降且答案质量不降"；建议加 **code_call 命中率**（片段一次跑通率）和**省步率**（同任务 A/B 步数差），让"提智"变成可测数字。

一句话：当前内核（`kernel/step.py` 原生 tool_call）暂时没有这条腿，K3 是接回来的正确位置；用"读路径专属 + 逐调用 trace + 片段落 artifact"三个设计把金融域的审计和护栏代价全部设计掉，而不是放弃这个优势。

---

## 四、内核重构总纲（2026-12-18）审计

### 4.1 结论

骨架值得保：压平内嵌、混合动作、检索化工具面、"不降智"红线、`packs → runtime → kernel` 依赖方向，都不用推翻。但"没有问题/最优解"不成立——最严重的不是设计错误，而是**执行已经跑到文档前面去了**。问题分四类。

### 4.2 A 类：文档↔实况脱节（最高优先，治理问题）

- **A1 · K1（压平）已落地，总纲仍列为待办，且落地形态偏离前序文档归属表。**
  实测：`kernel/` 已实存全套（loop/step/errors/model/tool/context/env/hook/antihack），app/ 内 `import mimoagent` 零残留。落地形态：`kernel/tools/` 只留 read+task（`kernel/tools/__init__.py` 策略表 `MIMOCODE_CORE_TOOL_NAMES = ("read", "task")`），bash/write/edit/glob/grep 落 `tools/code/` 由 `extra_tool_classes` DI 注入——而 `去mimoagent` B1 明确计划 bash 归 common（`tools/bash_tools.py`，不受域开关）。哪边对不重要，重要的是**没有任何文档对账过这次偏离**；下个执行者按旧表施工必出断链（头号 bug 类发源地）。
- **A2 · B0 安全网掉进了两份文档的缝隙（最危险）。**
  总纲风险表写"内核瘦身误删边界语义 → K0 先固定内核行为测试"，但 K0 验收清单里**没有**行为测试（只要求评审+卡片标注+索引原型）；行为测试写在 `去mimoagent` B0（FormatError 恢复/stray tool_call/compact 前后形态/LimitsExceeded 抛点/task 子代理登记/update_plan schema），而那份文档的批次已被压平落地架空。实测 `app/agent/tests/` 仅 `test_hook_registry.py`。**当前内核 3866 行行为承载码，0 条边界行为测试**——B3/K2 任何删除都没有验收依据。
- **A3 · 验收基线未对账，"零差异"门不可执行。**
  B4 状态自记（转引）：全量 2430 passed / **40 failed / 2 errors**，"剩余全量项尚未与 B3 基线逐条对账"。K1 验收"全量测试零差异"在一个 40 失败的基线上无法定义——零差异跟哪份快照比？没写。

### 4.3 B 类：设计空白，且恰好集中在最关键的 K3

- **B1 · K3 混合动作表示只有一句"取两者之长"，执行层全空白。** 这是 code leg 所在批次，也是全文档设计最薄处：code_call 在哪执行（进程隔离？复用 `exec/job_runner.py`？）、片段内工具调用如何逐次落 trace（三层追责粒度不能降）、确认闸如何与代码面互斥（写工具不进代码面 schema）、语法失败如何回落 tool_call、保留名预处理——一条都没有。`open_todos` 记录有一份**未实施**的 `docs/AGENT_EXEC_MODE_DESIGN.md` 执行形态设计稿，K3 空白应由它补位（注意：docs/ 在容器外，运行时路径护栏下它只能做开发期参考）。
- **B2 · "五指标"从未定义。** I.5 红线与 B4 状态都引用"metrics 五指标不劣化"，全文没列是哪五个、基线在哪、怎么采。不可证伪的验收门等于没有门。
- **B3 · 目标达成 judge 的成本与耦合未建模。** I.1 把"目标 judge"列为关键决策（禁小模型）⇒ 每个多段任务都多一次全强度调用；且 judge 提前停的 run 在盘后 evaluator 的 T+N 验证里会被判成什么，两套闭环的耦合零分析。
- **B4 · 子代理策略继承未覆盖。** `kernel/caps/actor.py` 跑独立模型循环，QD 的 Guard/预算/trace/卡片在 actor 内是否生效、run_id 如何继承，总纲没提——漏了就是审计断链的新入口。

### 4.4 C 类：内部矛盾

- **C1 · 行数口径自相矛盾。** 总纲 §一.2 "内核 ≤1.5k 行" vs §四 "保留集 25 文件 ≈3.7k 行"；实况 kernel 已 **3866 行**（context 572 / step 361 / agent 358 / antihack 343 / loop 311 …）。把 3.7k 行为承载码压到 1.5k 意味着再删 60%——与"不重写循环、只裁不要的"直接冲突。该目标要么作废，要么它实际是在说"重写"，必须挑一个。顺带：`kernel/antihack.py` 343 行是 SWE 评测语义（git 泄漏/答案泄漏/per-file reset），装在"零领域词"内核里——K2 应给它明确裁定（金融化保留或裁掉）。
- **C2 · K5 评分公式维度错误。** "评分 = 使用次数 × 成功率 × **成本**"——成本做乘数越贵分越高；使用次数做乘数偏向旧习惯。应为除数或约束项。
- **C3 · 检索时点错配 + 第三套机制风险。** 三级检索为 300 工具建，当前预选面只有 62 工具——现阶段检索是纯开销加新失败面。且 `retrieve/` 与 2026-11-30 已落地的 preselect 包（PRESELECT_META/domain_builder/tool_index）职责重叠，总纲没说是吸收还是替换；不定义就是第三套并行机制，违背"迭代遗留拆干净"。

### 4.5 D 类：缺失的工程件

- **D1 · 无回滚设计**：P5 教训"每子步骤独立可回滚"在 K 批次没有对应物——K3 换动作表示后能否一键翻回？
- **D2 · `agent.py:292` 执行形态注释与 kernel 实况矛盾**（"现架构仅支持 code…沙箱真 CPython 执行" vs 原生 tool_call），且若 K3 真上 code_call，`AGENT_TYPE` shim 需要重新设计而非删注释。

### 4.6 修法清单（按序）

1. **出对账快照**：K1 已落地事实 + 与两份前序文档的偏离表 + 40 失败基线归档——先让文档重新变成唯一事实源。
2. **B0 行为测试并入 K0 验收并真写出来**（所有后续删除的唯一验收依据；写不出来就不许动 K2/K3）。
3. **五指标落文档定义** + 每批采基线，验收门才存在。
4. **K3 单独出执行形态稿**（补位 AGENT_EXEC_MODE_DESIGN.md 的空位），把 3.5 节四条写进去。
5. **"≤1.5k 行"目标改为"零域词 + 边界测试全覆盖"**，行数只作观测不作门。
6. **K0 索引原型绑定规模触发器**（域数≥3 或工具数≥120 才切换检索），并明确 retrieve/ 与 preselect 包的吸收/替换关系。

---

## 五、本会话核验过的关键事实（对账锚，实测 2026-12-19）

| 事实 | 证据 |
|---|---|
| app/ 内 `import mimoagent` 零残留（K1 已落地） | grep `^\s*(from mimoagent\|import mimoagent)` 全 app/ 无命中 |
| kernel 实际 3866 行，超"≤1.5k"目标 2.6 倍 | `find kernel -name "*.py" | xargs wc -l` |
| 内核默认核心策略表只有 read/task | `kernel/tools/__init__.py` `MIMOCODE_CORE_TOOL_NAMES` |
| bash/write/edit/glob/grep 落 `tools/code/`，DI 注入 | 同上文件 docstring（分层定位段） |
| 当前动作表示 = 原生 tool_call（非代码片段） | `kernel/step.py` `step()`/`_collect_tool_calls` |
| B0 内核行为测试不存在 | `app/agent/tests/` 仅 `test_hook_registry.py` |
| smolagents 全仓零 import、依赖仍 pin | `requirements.txt:44`；app/ 零 import 命中 |
| `agent.py` 执行形态注释为 smolagents 时代遗物 | `agent.py:292-298` vs kernel/step.py 实况 |
| 预算链路：usage 差值记账 + 轮界压缩 + 熔断收尾 + 步数守卫 | `qd_budgeting.py` `_account_budget`/`_maybe_turn_compact`；`qd_agent.py` `after_step`/`_budget_summary_turn` |
| code_call 超时基建现成（子进程+杀树+看门狗） | `exec/job_runner.py`（F26-D1） |
| 工具错误两分语义已保、过渡垫待收敛 | `tools/_fn_adapter.py:37` 及 `:160-237` |
| 内核行为资产含 contextvars 日志上下文方案 | `kernel/log.py`（189 行） |

> 转引数据（未本次实测，以原文为准）：上游 mimoagent 体量 23.1k 行 / QD 转接层 3.9k 行、B4 全量 2430 passed / 40 failed / 19 skipped / 2 errors——均引自 `去mimoagent_内核自持方案_20261218_TraeCode.md`。

---

## 六、与既有约束/裁定的对齐声明

- **2026-09-14 沙箱裁定**：不重引 AST 白名单；唯一保留防线（`tools/web_search_tools.py::web_search` 内部消毒）不挪位；确认机制独立成层，不塞进执行器。
- **2026-09-30 定调**（`qd_agent.py` 文件头）：mimo 原版为主、增强为辅，不做强行嫁接。
- **2026-09-19 文档工作流**：本文件为分析参考稿，**不回写** `AGENT_DESIGN_v4.md` / `AGENTS.md` 事实文档；事实文档只写已落地并验证的代码事实。
- **协作约束**：本文件为新增文件（增量产出，署名见文件头），未修改任何既有文件。
