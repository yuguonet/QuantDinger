# 能力卡（提智卡）落地记录

> 署名：Loomy agent | 2026-12-13 | 对应《Agent提智能力体系_统一实施文档》Step 0 + A1..A6 + Phase B 第一批
> 增量：Loomy agent | 2026-12-16 | memory_loop / fewshot 转 active（教训/案例注入真正生效，非只观测）
> 本目录是执行核内嵌的提智能力卡；与 `domain_profiles/` 的「域卡片」不是一套东西。

## Phase A（Step 0 + A1..A6）已落地

| 卡 | kind/status | 说明 |
|---|---|---|
| `ledger` | online / shadow | 只读现役 `traces/tool_io/<run_id>.jsonl`，补记失败/非数据调用；输出 `ledger_coverage_data` + `tool_call_total` |
| `anti_pattern` | online / shadow | 通用 5 条 + A股 2 条规则影子评估；`StreakStore` 新建；不改变主链行为 |
| `num_linter` | online / active | 散文数字 vs Markdown 表格数字确定性交叉检查 + A 类域规则（日期超前 / 分位无期间）；命中可定向修复（1 轮）→ 复验通过则不贴横幅、仍命中才交付前置拦截横幅 |
| `self_check` | prompt / shadow(off) | 自检清单已实现；**A2 prompt A/B 实测回归，默认 off** |

## Phase B 第一批

| 卡 | kind/status | 说明 |
|---|---|---|
| `memory_loop` | online / active | 从最近 trace 事故提 ≤3 条「近期教训」，pre_plan 注入（env `QD_CARD_MEMORY_LOOP=0` 可回退） |
| `failure_mining` | offline / active | trace 事故签名归一/聚类，输出失败分布报告 |
| `fewshot` | online / active | 复用 case_memory 取 1 条相似案例骨架/坑，pre_plan 注入（env `QD_CARD_FEWSHOT=0` 可回退；planner 侧同源块是 `[PLANNER_ONLY]`，主 agent 侧不重复） |

## Phase C 起步：失败分布报告

`app/agent/tmp/failure_report.json`（2026-12-13 首次跑，510 runs / 26 signatures）：

- 高频：`delivery_check` 66、`tool_banned run_shell rm -rf` 31（安全测试噪声）、
  `step_error LimitsExceeded` 30、`plan_replan truncated` 15、`grounding_failed` 5。
- 数据裁决：当前 Top 失败主要是**步数/回退/交付核对**，不是 A 股领域判据；
  因此 Phase C 没有强行加领域卡，下一步优先看 `termination`/`actionable_error`
  这类通用卡，再按领域失败分布决定 7 张领域卡。

## Phase B 前置：卡片 ↔ 现役实现映射

| 卡 | 现役实现（已核实） | 处理方式 |
|---|---|---|
| ledger | `tools/_observe.py::_ledger_append`（成功数据调用） | 增量：读台账 + RunLedger 补失败/非数据 |
| anti_pattern | `execute_action` 现有断路器 | 工程整理：DSL 影子，Phase B 再迁移 |
| num_linter | 无 | 新建（已落） |
| self_check | `prompts/qd_system.txt` 输出格式段 | prompt 卡（默认 off 待 A/B） |
| memory_loop | `case_memory.format_case_injection` + trace 近期教训 | 增量：planner→main + 近期教训 |
| eval_trio | `qd_bench` / `qd_prompt_eval` / `qd_smoke` | 包装/命名统一 |
| grounding | `qd_grounding` + `utils/grounding` | adapter |
| prediction / calibration | `chain/evaluator` / `chain/calib_feed` / claims | 包装 |
| trade_gate | `qd_guards` 交易确认闸 | 包装（安全闸不迁 DSL） |
| dim_tools | `domain_packs/finance/core_order.SINGLE_STOCK_DIM_TOOLS`（2026-12-19 自 tool_plan 迁入 pack） | 包装 |
| 其余卡 | 逐张盘点后再定 | 无现役基础才新建 |

## 运行事实

- 卡片单测：`pytest app/agent/cards -q`（18 passed）。
- 指标 JSONL：`app/agent/tmp/card_metrics.jsonl`（trace 也落 `card_metric`）。
- 基线：`app/agent/tmp/card_metrics_baseline.jsonl`、`app/agent/scripts/prompt_eval/baseline.json`。
- 失败清单：`app/agent/tmp/baseline_failures.jsonl`（pytest collect + qd_smoke 三分；旧测试 import 已修）。
- 生成规则副本：`scripts/gen_guard_rules.py` ↔ `cards/anti_pattern/_generated_rules.py`（`--check` 已过）。

## 未完成/待办

- `self_check` prompt A/B：on 态在 `demo_marquee`/`continuation`/`plan_update` 回归；
  默认 off，下一步改成「仅数据任务注入」或 task 层注入后再 A/B。
- Phase B 其余真增量（calibration/prediction 输出、ledger 读取点 Phase 2）与
  Phase C 领域卡尚未实施；按 `failure_report.json` 的分布裁决下一批。## Phase B 第二批（本轮）

| 卡/机制 | 状态 | 说明 |
|---|---|---|
| `ledger` Phase 2 | shadow | 新增 `corpus(run_id)` 读取 tool_io 原件正文；`qd_grounding._observation_corpus` 仅在 `QD_CARD_LEDGER=active` 时追加，shadow/off 行为不变 |
| `calibration` | offline/active | `cards/calibration/` 复用 `chain/calib_feed.build_report`，输出 `tmp/calibration_report.json`（当前 n_samples=0，全部只出先验） |

Phase B 其余待办：`eval_trio` 包装、prediction 输出读数、route 卡；Phase C 领域卡按 `failure_report.json` 裁决。
## Phase B 第三批（本轮）

| 卡 | kind/status | 说明 |
|---|---|---|
| `eval_trio` | offline / active | 统一 qd_bench / qd_prompt_eval / qd_smoke 入口，不重写评估器 |
| `prediction` | asset / active | 只读 prediction_contract v2 版本/合法概率源/T+N 口径 |
| `route` | online / shadow | forge_key 命中已锻造技能 ⇒ pre_plan 提示复用 |
| `termination` | online / shadow | 剩余步数 ≤2 时注入一次收尾提醒 |
| `actionable_error` | online / shadow | 工具失败时附正确参数形状 + 停止原样重试 |

卡片单测更新为 **25 passed**；全量相关定向 **85 passed**。smoke 仍为 311/352、39 failed，无新增。

## 接管收尾（2026-12-13，署名：Claude Code）
接管审计结论：Step 0 + Phase A + Phase B 三批实现质量合格，与方案对齐。本轮收尾三件事：
1. **基线口径修复**：`card_baseline.py` 的 `plan_parse_success_rate` 原以全段数为分母（无 plan 的续跑轮稀释指标），改为只统计带 `tool_plan` 事件的段——修复后 0.0543 → **0.4476**（588 runs 段，口径可解释）。
2. **self_check 裁决关闭**：A/B 实测失败（demo_marquee/continuation/plan_update）+ token 成本触发 `kill_criteria`，按准入纪律 `status: disabled`，重启需设计评审。
3. 卡片单测复跑 **26 passed**；基线重跑幂等。

## enforce 实跑验证（2026-12-14，署名：Claude Code）
真实模拟（贵州茅台 30 日量价任务，真实 LLM + DB）：
- 健康路径零误拦：模型直接 `get_kline` 取数成功，bash 仅 1 次、anti_pattern 未触发；
- 确定性螺旋证明（连发 9 次失败 bash）：`tool_fail_ban` 自第 2 次调用起拦截，
  共 8 次 `success=False + metadata.card=anti_pattern`，terminal 短路生效；
- 拦截文案与 `rules/common.yaml` 逐字一致（"该工具本轮已失败，不再调用…"）。
结论：active 态 block 链路（emit → _card_apply → execute_action 前置拦截）全通。

## T1 思考脚手架 prompt 改动失败回退（2026-12-14，署名：Claude Code）
方案 §T1 主张在 qd_system.txt 加四条正向脚手架（假设驱动/多空对照/基率先行/口径先行），动代码加段后跑 `qd_prompt_eval`：
- 回归 6 项；token 爆炸：`demo_marquee +229%`、`plan_update +2366%`、`plan_no_residue +148%`、`plan_acceptance +39%`；
- 与 self_check A/B 失败同型——prompt 层加"推理性脚手架"会把**所有**任务推入过度推理，因为 prompt 是**无条件注入**的，遇到不需要深度思考的任务（demo_marquee/continuation）也强塞"假设驱动+多空对照"；
- 按纪律回退到原稿（MD5 b645338f…一致）。
**根因判断**：四条脚手架的正确载体是**按任务类型条件触发的 cognition 卡**（dialectic / base_rate / caliber 已在 §3/§4，列 shadow 未切 active），不是无条件 prompt 注入。prompt 层只能放"红线/格式"——红线管"别犯错"，脚手架管"想得对"，后者必须按任务特征触发才不烧预算。**这是方案 §3/§4 卡片架构的设计意义所在，自验证有效**。

## 切 active 上线（2026-12-14，署名：Claude Code）
- 决策：用户批准切 active；`card.yaml` 改 `status: active` / `version: 2` / `switch.default: active`；
- 装载链验证：无 env 时 active、env 覆盖 shadow/active 均生效；卡片单测 26 passed 无破坏；
- **观察窗口**：30 天；回退条件 `false_block_rate > 5%`（健康任务误拦）→ 回退 shadow。
- ⚠ 开关语义勘误：生效态是 `QD_CARD_ANTIPATTERN=active`（runtime 只映射 active/shadow/disabled）；
  方案 §12 的 "enforce" 词汇无对应映射，需修订文档。

## 剩余待办（按 failure_report.json 裁决）
- ledger 读取点 shadow 对照 ≥3 天指标 → 达标切 active（现 coverage 观测通道已通）
- calibration/prediction 待 n_samples>0 自然积累；route/termination/actionable_error -shadow 观察期
- 领域卡（caliber 除外的 6 张）按下一份失败分布报告裁决是否建
