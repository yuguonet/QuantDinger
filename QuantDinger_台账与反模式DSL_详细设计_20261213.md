# QuantDinger 提智·两项详细设计：分析台账（Ledger）+ 反模式 DSL
> 2026-12-13 | 配套《QuantDinger提智改造实施方案_20261213.md》深度篇 #2（分析台账）与 #5（反模式 DSL）
> 原则：mimo 原版为主、增强为辅；增量接线不改主循环语义；每阶段可独立回滚。
> 全部锚点已对当前代码核过（qd_agent.py / qd_grounding.py / qd_config.py / tools/_observe.py）。

---

# 一、分析台账（RunLedger）—— 外置工作记忆

## 1.1 解决什么（三个已知病灶 + 一个乘法因子）

| 病灶 | 现状代码 | Ledger 如何解 |
|------|---------|--------------|
| 压缩丢真值 | `_QD_COMPACT_NOTES`（qd_config.py:164-186）靠 prompt 求模型保数字，模型写的摘要仍可能吞 | 台账**不是模型写的**——工具结果在写入时刻机械登记；压缩后注入 `ledger.summary()`（结构化、可对账） |
| grounding 语料不刷新 | `_observation_corpus()`（qd_grounding.py:85）每轮从 messages 考古 `<content>`；重写轮 corpus 循环外取一次（审计 B4） | 语料 = `ledger.corpus()` 实时视图，天然随写入刷新 |
| 回炉丢细节 | `_replan_hint` 只带 1200 字摘要（qd_agent.py:1014-1024），round≥2 模型看不到原始数据 | 回炉提示从 ledger 取【已取数据清单 + 未决问题】，不是自由文本摘要 |
| 交付核对无证据 | `delivery_verdicts` 只做词面覆盖 | 交付项可挂证据 id，核对升级为"有据覆盖" |

## 1.2 数据模型（JSON，落 `tmp/ledger_{run_id}.jsonl`——项目规约临时文件进 tmp/）

```python
# app/agent/qd_ledger.py（新文件，≈300 行）
from dataclasses import dataclass, field
from typing import Any, Optional

@dataclass
class InventoryItem:
    """一条已取数据登记（工具调用完成时刻机械写入，不经 LLM）。"""
    step: int
    tool: str
    params: dict                 # 原参数（复用判据）
    numbers: list[float]         # 从观测正文抽取的数值（utils/grounding.extract_numbers）
    out_file: str = ""           # _observe 落盘原件（<path> 行）
    summary: str = ""            # 观测首行/关键字段（≤200 字）
    caliber: str = ""            # 口径标记：approx/qfq/盘中快照（从观测里搜标记）

@dataclass
class Hypothesis:
    hid: str                     # H1/H2/...
    text: str
    status: str = "open"         # open/supported/refuted/dropped
    evidence_pro: list = field(default_factory=list)   # inventory step 索引
    evidence_con: list = field(default_factory=list)
    falsifier: str = ""          # 何时判不成立（与 c3p falsifiers 同构）

@dataclass
class OpenQuestion:
    q: str
    needed_tool: str = ""
    status: str = "open"         # open/resolved/abandoned
    reason: str = ""             # abandoned 必填（为什么放弃）

@dataclass
class RunLedger:
    run_id: str
    task: str = ""
    inventory: list[InventoryItem] = field(default_factory=list)
    hypotheses: list[Hypothesis] = field(default_factory=list)
    open_questions: list[OpenQuestion] = field(default_factory=list)
    calibers: list[str] = field(default_factory=list)      # 口径声明（去重）
    conclusions: list[str] = field(default_factory=list)   # 已确立结论（跨回炉保续）
    incidents: list[dict] = field(default_factory=list)    # 护栏触发事件（DSL 写入，见 §二）
```

## 1.3 写入点（3 处，全部机械/半机械，零主循环改动）

> **[OpenClaw 定稿同步 2026-12-13]** 本节写入路径已按《Agent提智能力体系_统一实施文档》v1.4 §7.3 裁决修正：实施时**不新增"工具完成即写"路径**（`tools/_observe.py::_ledger_append` 已在写同粒度台账，照原样做会双记）——改为：成功数据调用**只读现役** tool_io（含本节 record_tool 的抽取逻辑：numbers/口径/summary 改为读时派生）；失败调用/非数据调用/规划播种/`ledger_note` 由 RunLedger 补记；不落 §1.2 的 `tmp/ledger_*.jsonl` 第三份文件，flush=合并视图。下方 3 处写入点的**行为语义保留**（登记什么、何时登记不变），仅实现载体从"自写文件"改为"读现役+补记"。原文保留备查。

1. **工具完成即登记**（全自动）：`execute_action` 在 `super().execute_action(action)` 返回后（qd_agent.py 约 :695 `_trace_tool` 旁）加 3 行：
   ```python
   if getattr(self, "_qd_ledger", None) is not None:
       self._qd_ledger.record_tool(self._steps_taken, name, action.get("params") or {}, result)
   ```
   `record_tool` 内部：抽 numbers（复用 `utils/grounding.extract_numbers`）、解析 `<path>` 行拿 out_file、搜口径标记、截 summary。**失败 fail-open 不阻塞**。
2. **规划播种**（半自动）：`_run_inner` 拿到 `_qd_task_spec` 后（:1100 附近）把 goal/deliverables/plan_text 步骤写进 `ledger.conclusions`/`open_questions` 种子。
3. **模型登记**（可选，Phase 2）：新增轻量工具 `ledger_note(kind, text, refs)`（挂 common 域，schema 5 行），让模型登记假设/口径声明/放弃问题。**不用解析散文**——模型爱写格式不稳的文本，工具调用是结构化且可校验的。

生命周期：`run()` 开头创建（**注意：是 run() 不是 _run_inner**——多轮回炉共享同一台账，这正是它治回炉丢细节的方式），`_spawn_tail` 收尾时 `ledger.flush()` 落 JSONL + `trace.emit("ledger", …)`（复用 audit/trace_adapter.py:103 emit 接口）。

## 1.4 读取点（4 处替换，逐个接线）

| 消费方 | 现状 | 替换为 | 收益 |
|--------|------|--------|------|
| `_observation_corpus()`（qd_grounding.py:85） | messages 考古 + 行过滤 | `ledger.corpus()`（inventory 正文拼接，保 out_file 原件引用） | 语料实时、重写轮自动刷新（顺手修审计 B4） |
| 压缩注入口（`_QD_COMPACT_NOTES` 第 7 条附近） | prompt 求模型列清单 | 注入 `ledger.summary()`（【已取数据】工具/标的/口径/结果位置） | 台账不经过模型转述，不丢 |
| `_replan_hint`（qd_agent.py:1014） | message[:1200] 自由摘要 | `ledger.replan_brief()`：结论行 + 已取数据行 + open_questions + 未覆盖交付 | 回炉精度 |
| `_budget_summary_turn`（:821） | 全 messages | 按 ledger 结论/未决组织"部分结论" | 熔断收尾质量 |

`summary()`/`corpus()`/`replan_brief()` 都是纯函数（便于单测），行数封顶（summary ≤30 行、corpus ≤20k 字符）。

## 1.5 与既有模块的边界（防重复造轮子）

- **不替代 messages**：messages 是模型上下文（它需要看对话），ledger 是**执行事实**（对账用）——两者职责不同，ledger 派生自工具结果而非对话。
- **不替代 trace**：trace 是事后审计流；ledger 是**运行中**可查状态。ledger.flush 时把摘要 emit 进 trace 即可。
- **不替代 case_memory**：收尾时 ledger 的 incidents/open_questions 是 `_record_case` 的 failure_modes 原料（qd_aftercare.py:497-527 现在从 messages 拼，改从 ledger 拿更准）。
- **复用**：numbers 抽取用 `utils/grounding.extract_numbers`（单一事实源）、口径标记复用 finance_discipline.md 的标记词表、落盘路径读 `_observe` 的 `<path>`（不重做落盘）。

## 1.6 分阶段实施

- **Phase 1（1 天，只写不读）**：record_tool + flush + trace。零行为变化，先攒两周数据验证登记质量。
- **Phase 2（1 天）**：接 `_observation_corpus` + 压缩注入 + `_replan_hint` 三个读取点；`ledger_note` 工具上线。
- **Phase 3（0.5 天）**：delivery 挂证据、case_memory 改吃 ledger、grounding 重写轮循环内取语料（关审计 B4）。

## 1.7 风险与测试

- **双账漂移**（ledger 与 messages 不一致）→ 以工具结果为唯一写入源，ledger 不接受改写只接受追加；单测：record_tool 后 corpus() 必含该数值。
- **写失败**：全部 fail-open，ledger 挂了主循环照跑（它只是增强）。
- **token 成本**：summary 注入 ≤600 字；corpus 不进 prompt（只进判定函数）。
- 测试清单：① record_tool 数值/口径/路径抽取单测 ② 多轮回炉共享断言（run() 两轮后 inventory 不清空）③ 压缩后 summary 注入存在性（test_v5_compaction_guard 同款守卫）④ grounding 重写轮语料刷新回归（原 B4 用例）。

---

# 二、反模式 DSL —— 把 270 行断路器堆叠场变成声明式规则表

## 2.1 解决什么

`execute_action`（qd_agent.py:428-697）现有 7+ 个历史事故补丁 if-else 堆叠：虚构标的→方法论门→技能偏离→无进展断路→失败熔断→bash 阶梯→换参断路。问题：
1. 组合行为无统一优先级，靠人肉推理（审计 §核心-9）；
2. per-run 状态 25+ 属性手工逐个重置（_run_inner:1068-1095），漏一个=跨 run 泄漏；
3. 每加一条新护栏 = 再嵌一层 if，永远膨胀；
4. 触发事件不落结构化数据，失败挖掘（T3-2）没有原料。

## 2.2 规则表（YAML，`app/agent/guards/anti_patterns.yaml`——快速拔插按项目规约动态加载）

```yaml
# 每条 = 一个已知反模式；incident 字段回溯事故，message 文案锁定（测试逐字断言）
- id: fabricated_entity
  incident: "2026-12-10 002197 虚构标的"
  priority: 100                # 数字大者先判，terminal 动作即停
  trigger:
    kind: param_code_not_in_user      # 触发器类型（引擎实现，见 2.3）
    tool: run_skill
    code_regex: "(?<!\\d)(\\d{6})(?!\\d)"
  action:
    kind: block                      # block=不执行返回指导 | advise=注入提示放行
    message: |
      [虚构标的拦截] run_skill 参数里的代码 {codes} 在用户消息里从未出现过——疑似编造。
      用户没给标的时**先向用户要代码**，拿到真实代码再重派。
    trace: fabricated_entity

- id: methodology_gate
  incident: "2026-12-10 1.log seq2-16 方法论跑成取数管线"
  priority: 90
  trigger: {kind: task_mode_gate, mode: 方法论, domain_exclude: [common, meta]}
  action: {kind: block, message: "…（现文案照搬）", trace: methodology_gate}

- id: no_progress
  incident: "search_stocks 同参 18 次"
  priority: 70
  trigger: {kind: same_params_streak, threshold_env: QD_NO_PROGRESS_STREAK, default: 3}
  action: {kind: replace_observation, message: "[无进展断路] …", trace: no_progress}

- id: bash_spiral
  incident: "2026-12-10 LLM#15-22 bash 连发"
  priority: 60
  trigger: {kind: consecutive_same_tool, tool: bash}
  action:
    kind: ladder                       # 递进：advise→block→kill
    steps:
      - {at_env: QD_BASH_ADVISE_STREAK,  default: 4,  kind: advise_once}
      - {at_env: QD_BASH_BLOCK_STREAK,   default: 7,  kind: block}
      - {at_env: QD_BASH_DISABLE_STREAK, default: 10, kind: kill}
    trace: bash_spiral

- id: tool_fail_ban
  incident: "Run K 失败空转烧穿预算"
  priority: 50
  trigger: {kind: tool_failed_once, enabled_env: QD_TOOL_FAIL_BAN}
  action: {kind: ban_tool, message: "[工具已熔断] …", trace: tool_banned}

# … skill_call_deviation / param_change_spiral / step_wrapup / format_error_streak
#    各一条，现文案逐字搬进 message（测试锁定）
```

## 2.3 引擎（`app/agent/guards/engine.py`，≈200 行）

```python
@dataclass
class GuardContext:                    # execute_action 每步组装一次（纯读 agent 状态）
    tool: str
    params: dict
    params_hash: str
    task_mode: str                     # 方法论|数据
    user_codes: set[str]               # 用户消息里的 6 位码（虚构判定用）
    declared_calls: dict               # 技能声明参数（偏离判定用）
    streaks: "Counter[str]"            # ★ 唯一状态容器（见 2.4）
    banned: dict[str, str]
    step: int
    step_limit: int

@dataclass
class Firing:
    rule_id: str
    action_kind: str                   # block/replace_observation/advise/ban/…
    message: str
    trace_fields: dict
    terminal: bool                     # True=短路不执行工具

def evaluate(rules: list[Rule], ctx: GuardContext) -> list[Firing]:
    """按 priority 降序判触发器；收集 firing；第一个 terminal 之后只收集不执行。"""
```

触发器种类（`triggers.py`，每种 ≈15 行纯函数）：`param_code_not_in_user` / `task_mode_gate` / `same_params_streak` / `consecutive_same_tool`（含阶梯计数）/ `tool_failed_once` / `param_deviation` / `format_error_streak` / `step_wrapup`。

**execute_action 收敛后只剩：组装 ctx → evaluate → 应用 firing（advise= add_message / terminal= return 观测 / ban= 记 banned）→ 真执行**——从 270 行变 ≈40 行。

## 2.4 状态收纳（顺手治"手工重置"病）

引入单一 `StreakStore`（dict 子类）挂在 `self._qd_guard_state`：
```python
# _run_inner 重置块从 25+ 行变一行：
self._qd_guard_state = StreakStore()   # 内含 streaks/banned/notified/…全部键
```
旧属性名全部收进 store 的键（`bash_streak`/`call_streak`/`format_streak`…），迁移期提供 `.compat` 属性代理避免大爆炸改动。

## 2.5 双跑切换（零风险上线）

1. **影子模式**（`QD_GUARD_DSL=shadow`）：新引擎只算不执行，与旧 if-else 结果 diff 落 trace，跑 3~5 天；
2. diff 率 = 0（文案逐字相同）后切 `QD_GUARD_DSL=enforce`，旧分支保留一版；
3. 删旧分支时每条规则留单元测试（YAML 驱动参数化）。

## 2.6 与台账/失败挖掘的闭环（关键收益）

每条 firing 触发时写 `ledger.incidents.append({rule_id, step, tool, params_hash, message_digest})`：
- **失败挖掘（T3-2）直接消费**：`incidents` 就是带归因标签的失败案例原料，聚类后 →【近期教训】注入（D-教训注入）→ 回归集验证对策；
- **护栏效果可测**：同 rule_id 复发率 = 护栏有效性指标（进智商仪表盘"复盘率"维）；
- **新反模式入库流程**：事故 → 写 YAML 一条 + 影子验证 → enforce。护栏从"改代码"变"加数据"。

## 2.7 风险

- **文案漂移**：迁移时 message 逐字锁定（测试断言），文案改动=显式行为变更需评审；
- **优先级互作**：多条同触发时的组合行为用组合测试固定（如 bash 螺旋 + 失败熔断同发 → 谁的文案在前）；
- **性能**：纯 dict/正则运算，每步 <1ms，可忽略；
- **YAML 加载失败**：fail-open 退回内置规则表（Python 兜底副本），不让护栏层整体失效。

> **[OpenClaw 定稿同步 2026-12-13]** §2.5（diff=0 切换）与 §2.7（手写 Python 兜底副本）两处已按《Agent提智能力体系_通用与专用分层卡片化设计_20261213.md》§10 C1/C2 最终裁决更新为：①兜底副本=构建期由 YAML 生成+CI diff 锁定（手写副本禁入库）；②切换判据=diff 率<1% 且真差异=0（等价类不阻塞），每条 diff 反哺回归用例。原文保留备查。

---

# 三、两个设计的协同与实施顺序

```
Week 1:  台账 Phase 1（只写）+ DSL 影子模式并行开发（互不阻塞）
Week 2:  台账 Phase 2 读取点接线 ←→ DSL diff 校准
Week 3:  DSL enforce + 删旧分支；台账 Phase 3（交付挂证据/重写轮语料刷新）
之后:    incidents → 教训注入 → 回归集（深度篇 #12 失败聚类工业化）
```

验收口径：
- 台账：压缩后【已取数据】清单与 ledger.summary 对账 100%；grounding 重写轮误杀率下降（B4 回归）。
- DSL：影子 diff=0 切换；护栏复发率曲线进仪表盘；execute_action 行数 270→<60。
