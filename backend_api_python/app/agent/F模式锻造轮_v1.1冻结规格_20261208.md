# 模式 F（锻造轮）· v1.1 冻结规格（已合对齐简报改造）

> 来源：Loomy 会话 · 2026-12-08 · 性质：**规格冻结稿 v1.1（不含代码、未落地）**。
> 基线：v1.0 冻结规格 + `F锻造轮_对齐简报_给Loomy_20261208.md`(R1–R10)。
> 采纳裁定：**R1/R2/R4/R5/R6 + 落地顺序 + 顺手全部采纳；R3 方向对但不塞 v1（单列独立议题）；R1 措辞由「必加 forged」收为「首 spike 先证」。**
> 真正留用户的仅：**何时动工（进 writing-plans 时机）**。

---

## 1. 已定结论（原 5 未决点，维持 v1.0 分析定论）

1. **锻造轮禁答**（只产/登记技能，不答用户）：允许答→首轮 Idle+uncovered 空→不回炉→零沉淀，废 F 目的。
2. **refresh 在锻造轮收工前显式刷**（F v1 复用现成 `refresh_skill_adapter`，见 §3 R3 说明；不塞 v1 的"单一真源重构"）。
3. **顶k 全名单只列 `名｜不适用`（短）**：判 F 只需近似+边界冲突。
4. **冷启动 v1 不特判、进正常权重**（前提=§7 评估隔离成立）。
5. **补真实 SKILL.md「不适用」段列 v1 前置、不阻断代码**（只改 md 不触 p9 合成基线）。

---

## 2. 三态 plan 契约（S / F / G）

| 模式 | 触发 | plan 输出 | 执行 | 落盘 |
|---|---|---|---|---|
| S | 正好匹配 | 技能名+交付物 | run_skill 一次收口 / read_skill 照做 | — |
| F（新） | 近似参考+缺口 | 参考名+缺口+**用户级交付物** | 第1轮锻造(禁答)；第2轮按 S 交付 | SKILL.md+注册 |
| G | 无参考 | 动态 skill 正文 | 照正文执行 | —（稀角） |

- `report.plan_mode ∈ {S,F,G}`；**缺省='S'（存量口径，在 label_spec/schema 注册处登记一行）**。
- `report.reference_skills=[...]`、`deliverables=[用户级]`。
- 不变面：回炉/delivery_check/案例/trace 主语义零改。

---

## 3. 代码落地（四块 + 两条微接 + R2/R4/R5/R6 硬化）

| 块 | 内容 | 改动点 | 触基线 |
|---|---|---|---|
| **R1（spike，动工第1件事）** | 先证 `qd_service.py:1519` `record_selection` 是否把「禁答锻造轮」计到技能 correct/partial/incorrect 头上；**证真**→ 该调用点按 `plan_mode` 分支：F 第1轮跳过/标 `forged` 不进统计；**证伪**→ 零改 | 评估隔离闭环 | 否 |
| **块1** | `task_plan.yaml` 加 F 模式段（`## 参考技能/## 缺口/## 交付物`；报 `plan_mode=F`） | plan 契约 | 是（刷 p9） |
| **块2** | `catalog.py` 指针行 → 全名单 `名｜不适用` | plan 可见性 | 是（刷 p9） |
| **块3** | agent 锻造轮契约：read_skill 参考 → write SKILL.md（frontmatter+正文+**不适用段必填**+通用化）→ 门禁(§6) → 注册 → **收工前 refresh（复用 `refresh_skill_adapter`）** → 指纹去重(§5 R5) → 失败 fail-open 退 G；**禁答** | 执行侧 | 否 |
| **块4** | 复用 `_brew_locked` 锁（写盘+登记） | 执行侧 | 否 |
| **边①** | prefetch 判据 **`plan_mode` 三态**（G不注/F注参考/S注选中），归块3 接线 | 一处判据 | 否 |
| **边②（由 R1 spike 定性）** | 锻造轮评估隔离：R1 证真→加 `forged`；证伪→零改 | 评估 | 否 |
| **R4（硬机制）** | 回炉上下文带 `reference_skills=[new]`；`plan_io` 机器校验**强制 `plan_mode=S`**（造→必然用）。归属"外部plan多轮循环控制"，遵约束5 | plan/回炉接线 | 否 |
| **R2（门禁域解耦）** | 门禁只做**通用机制**（拦「写死的域内实体实例」）；实体模式表注册进 `tools/*/domain_meta.py`（`DomainSpec` 范式），共享层只查注册表、不写域分支 | 门禁|— 通用化 接线 | 否 |
| **R5（去重介质）** | 冻结键/列：`skill_name, provenance, reference_skills, gap_digest, forged_at`；挂 `skill_registry` 加列或新表（存量口径按 admission.json→modpath 教训定死） | registry | 否 |
| **R6（参考查真）** | plan 的 `reference_skills` 解析后**逐名对 registry 查真**，全假降级 G（`plan_io.py:197` 有幻觉先例） | plan 解析 | 否 |

**R3（登记为独立议题，不进 v1）**：`refresh_skill_adapter` 刷三对象是**既有**机制（本会话已修），F 复用它=复用优先(约束11)，非 F 新债；「写盘即注册/单一真源/失效代数」是 **skills 装配架构重构**，独立立项，不在 F v1 范围（避免范围膨胀违简单优先）。

---

## 4. 模式 F plan 输出（契约）

```
## 使用场景（一句话）
## 参考技能
- <技能名1>（借用它的 X 方法论）
## 缺口
- 参考未覆盖的：<缺哪几步/哪类交付>
## 交付物
- <用户级交付物，bullet，可核对>
```
不写动态 skill 正文；`plan_mode=F`、`reference_skills=[...]`、`deliverables=[用户级]`。

---

## 5. 锻造轮契约

- 输入：plan 参考名+缺口；prefetch 注参考卡（边①）。
- 动作：read_skill(参考) → 判复用/缺口 → write `skills/<new>/SKILL.md`（frontmatter+方法论+**不适用段**+通用化）→ 门禁(§6) → 注册(§3 R5 键) → **收工前 refresh**。
- 收工：只输出「已锻造 `<new>`，覆盖 `<缺口>`」，**禁答**（→ 用户级交付 uncovered → 回炉第2轮）。
- 指纹去重：键=规范化 query+参考集，介质见 R5；已锻造则跳过 F。
- 锁：`_brew_locked`。失败 fail-open 退 G。

---

## 6. 门禁（`validate_gates`）

- 格式（frontmatter）/ 工具真实性（tools 都在注册表）/ 通用化（**通用机制=拦"写死的域内实体实例"，实体模式表由 `tools/*/domain_meta.py` 注册派生，不写域分支** — R2）/ **不适用段必填**。
- **v1 只锻造方法论型**（禁执行型：tools 含 run_skill 或写 run()）。

---

## 7. 评估隔离（边②）— R1 spike 已执行：**证伪 → 零改**

**结论（2026-12-08 实测代码）：不需要 `forged` 标记，边② 保持现状。**

证据链：
- `record_selection`（qd_service.py:1519）确实每轮写入事件，但只是**影子观测**，不直接计分。
- 计分 SQL（evaluator.py:618-632）双闸：`t.correct IS NOT NULL AND r.pnl_pct IS NOT NULL`。
- `correct` 只由盘后 `store.update_skill_verify`（store.py:463）按技能声明的**方向 claim** 解析写入（neutral→NULL）；`ingest_trace_labels` 在 `correct is None` 时落 `pending` 不计。
- 禁答锻造轮无方向/claims → `correct`/`pnl` 恒 NULL → 计分与归因两条路皆跳过。

前提（成立即零改）：F 第 1 轮确不产出选股 claim（禁答 + 只锻造，本就如此）。
风险登记（不阻塞）：若未来 F 第 1 轮误产 claim 被解析，则有被计风险——维持「锻造轮禁答、只产技能」即以规避，暂不加 forged。
- 新技能冷启动中性权重是真信号（首样本=第 2 轮真交付）。

---

## 8. 落地顺序（采纳简报，替代 v1.0 §暗示）

1. **R1 spike**（半小时：证 `record_selection` resolve 行为）→
2. **块1 + 块2** → **立即完整环境刷 p9**（缺依赖禁刷）→
3. **块3 + 块4** →
4. **R5 + R6** →
5. **边①** →
6. 原 §9 验证全套 + R10（plan_mode 分布接 judge_stats）。

---

## 9. 验证方案

1. plan 判 F 单步（合成候选）→ 参考+缺口+用户级交付、`plan_mode=F`。
2. 锻造轮：mock 写 SKILL.md → 门禁过 → refresh → **第2轮 catalog 含新技能且被 R4 强制 S**（验造→用闭环）。
3. prefetch 三态：G 不注 / F 注参考 / S 注选中。
4. 评估隔离：R1 定性后的统计口径；第2轮进。
5. 基线：块1/块2 改 → 刷 p9。

---

## 10. v1 vs v2

- **v1**：方法论型锻造；单/少参考；指纹去重(R5)；fail-open 退G；门禁通用化(R2)+boundary必填；顶k `名|不适用`；plan_mode 三态；R4 强制 S；R6 查真；边②按 R1 定性。
- **v2**：执行型锻造；多技能组合参考；**R7 create-or-extend（match_skills 判近似→revise/新建）**；**R8 F-brewer 统一契约（同门禁/provenance/去重键，不合并实现）**；**R9 缺口结构化+每诉求配校验器**；**R10 plan_mode 分布观测**。

---

## 11. 顺手（采纳）

- 术语统一：`task_plan.yaml` 头注「工具预选」→「外部 plan」（约束8）。
- 产物命名规约：锻造产物与沙箱产物共用命名/清理。
- 存量口径：`plan_mode` 缺省='S'，在 label_spec/schema 注册处登记一行。

---

## 12. 留给用户的唯一决策

- **何时动工**（进 writing-plans 实现规划时机）——时间决策。
- 除此外本文档全部为 v1.1 冻结基线，无待定项；R3 已单列独立议题（不在本 v1）。