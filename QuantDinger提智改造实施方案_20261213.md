# QuantDinger `app/agent` 提智改造实施方案（v1·2026-12-13）

> 依据：`QuantDinger_agent审计总报告_20261213.md`（含二审复核，13 项论断已逐条验实）
> 用法：每条含【根因】【改动点】【改法】【验证】【风险/回滚】。行号为当前代码定位，实施时以符号搜索为准。
> 约束提醒（项目 MEMORY.md）：不打补丁找根因、模块化、私有函数下划线前缀、临时文件进 tmp/、删除移 del/、不执行 git 指令、改文件同步头部 docstring。

---

## P0 批（先做：改动小、杠杆大）

### P0-1 RAG 多路召回去重键修复
- **根因**：`_doc_key`（rag/retriever.py:20-25）ID 候选表末位的 `source` 是路由类型常量，不是唯一 id；`doc_item`（rag/_doc_item.py:19-27）metadata 无 id 字段 → 同路由全部文档坍缩成 1 条进 RRF 融合（retriever.py:470-493 `fused[key]`）。
- **改动点**：`rag/_doc_item.py`、`rag/retriever.py::_doc_key`、产生 doc 的调用方（agent.py:251-268 keyword 路、postgres_fts.py:139-143、chat_history 路）。
- **改法**：
  1. `doc_item()` 生成稳定唯一 id 写入 `metadata["id"]`：`f"{source}:{symbol}:{date}:{sha1(content)[:8]}"`（内容哈希保证同一文档跨轮同 key、不同文档不同 key）。
  2. `_doc_key` 从候选表**删除 `"source"`**（防其他调用方漏给 id 时退回路由常量）；保留 content[:300] 兜底。
  3. 各路产 doc 处统一走 `doc_item()`，不再手搓 metadata dict。
- **验证**：单测——同路由 3 条不同文档 + 跨路由 1 条相同文档 → 融合后应得 3 条（相同文档才允许合并）；跑 `scripts/qd_smoke.py` RAG 相关段。
- **风险/回滚**：低。id 算法变更会让历史缓存 key 失效一次，无状态损害。

### P0-2 规划 lint"确定性校正"复活（`parsed` 判据）
- **根因**：`parse_plan`（plan/plan_io.py:353）恒返回 `"parsed": False`（注释"不再是 JSON 解析"的遗留），下游 `lint_selection(..., parsed=...)`（qd_plan.py:454）→ R4 零相关裁剪/R4b/低置信告警（plan/tool_plan.py:374-416）整链死代码。
- **改动点**：`plan/plan_io.py::parse_plan` 返回值。
- **改法**（一行语义）：`"parsed": bool(goal or plan_text)` —— 语义从"JSON 解析成功"改为"结构解析出可用规划"。同步把 tool_plan.py:415 的"无可靠语义基准"警告只在 `not plan_text` 时追加。
- **验证**：单测——parse 一个含 `## 目标/交付要求` 的规划 → lint_selection 进入 R4 分支；构造 8 个零相关工具 → `rep.pruned` 非空。跑 tests/ 里 tool_plan 相关用例。
- **风险/回滚**：中低。R4 恢复后**可能过度裁剪**（模型选的工具被误判零相关）——R4b 有 `MISSELECT_RATIO`+`MIN_FACE` 双阈值兜底，观察 1 周 trace `lint.pruned` 分布；异常即 `QD_LINT_SUB=0`（若无此开关，加一个总开关再上线）。
- **关联**：修完后 B4（shrink_catalog 域分支死代码）才有意义，见 P0-3。

### P0-3 单标的默认代表集（"分析600519"只看到 1 个工具）
- **根因**：一级域化后 `_SINGLE_STOCK_DOMAINS = ("finance",)`（plan/tool_plan.py:175-177）只剩 1 域；`_PREFERRED[dom] = sorted(names)[0]`（plan/domain_state.py:116-120）= 字典序首工具，无语义；`shrink_catalog`（plan/catalog.py:242-252）拿 defaults 直接整段替换目录。
- **改动点**：`plan/tool_plan.py::single_target_default_tools`、`_SINGLE_STOCK_DOMAINS`。
- **改法**：
  1. 把"单股任务书十维"写成**显式代表工具表**（常量 dict：维度→工具名，工具名从域卡/技能 frontmatter 派生核对，勿写字典序）：行情 quote、K线 kline、技术 trend/indicator、资金 fund_flow、筹码 chip、估值 profile、量能、龙虎、情报 news、资本面。允许 `QD_PRESELECT_SINGLE_DOMAINS` 覆盖不变。
  2. 默认集大小 8~10 个；不在册的维度跳过并记 warning。
  3. 若不愿维护显式表，最低限度 fail-open：`single_target_default_tools` 返回 `[]`（放弃收窄，全量目录）——"空目录比冗余更致命"。
- **验证**：`report["catalog"]["post_size"]` 对"分析600519"应为 8~10（改法 1）或全量（改法 3）；跑 qd_smoke 单标的段。
- **风险/回滚**：低。显式表需随工具改名维护——在表头注明"工具改名时同步"，并加一条 smoke 断言表内工具均在注册表。

### P0-4 数字溯源门三处加严
- **根因**（utils/grounding.py + qd_grounding.py）：
  a. 零工具调用时 `check_numbers = bool(corpus.strip())` 整个跳过（qd_grounding.py:156-158）；
  b. `numbers_match` 的 `/100` 变体无条件允许（utils/grounding.py:~200）→ 编造 3.2 借语料 320"溯源"；
  c. 整改指引话术②"标注来源或'估算'"教模型洗数字（check_grounding guide）。
- **改动点**：`utils/grounding.py::numbers_match/check_grounding`、`qd_grounding.py::_run_grounding_gate`。
- **改法**：
  1. **空语料加严分支**：corpus 为空且答复含 ≥2 个 ≥2 位有效数字 ⇒ 不放行，guide 改"本轮零工具输出，以下数字无任何来源——删除或改'未获取'"。实现：`check_grounding(text, corpus="")` 内部走此分支而非直接 `return True`；`_run_grounding_gate` 取消 `check_numbers` 的 corpus 短路。
  2. **/100 变体仅在带 % 时允许**：`numbers_match` 拆参数 `allow_pct_scale`，只有原文 token 带 `%` 才试 `/100` 匹配（extract_numbers 已保留 pct 标记，把它传下来）。
  3. **话术改写**：删"标注'估算'即过"路径，改"② 若为计算值，给出算式（如 12.5=前收11.8×(1+5.9%)），算式中的输入值必须可溯源"。
  4. （可选，与 P1-3 联动）：空 corpus 分支命中时 trace 记 `grounding_no_corpus` 供统计。
- **验证**：单测矩阵——①零工具+编 2 数字 ⇒ 拦；②语料 320、结论编 3.2（无%）⇒ 拦；③语料 320%、结论 3.2 ⇒ 放；④真数据带算式 ⇒ 放。跑 tests/grounding 相关用例。
- **风险/回滚**：中。空语料分支会拦"纯文字方法论回答里举例的数字"——方法论轮（`_qd_task_mode=="方法论"`）豁免此分支或 guide 改"标注'示例'即可"。每条子改法独立开关（`QD_GROUND_STRICT`）灰度。

### P0-5 长期记忆三断点接通
- **根因**：`remember` 写 `long_term_memory` 命名空间（tools/memory_tools.py:17,36），但 `_memory_block` 只读本会话近 6 条（qd_service.py:296），`_rag_block` 跨 session 过滤把非本会话来源全丢（qd_service.py:357-359）；`recall` 不走 search 只取最近 N 条（memory_tools.py:53）；中文 FTS 查询侧切 gram、索引侧不切（memory/postgres_memory.py:39-49 vs 162/196）。
- **改动点**：`qd_service.py::_prefetch/_rag_block`、`tools/memory_tools.py::recall`、`memory/postgres_memory.py`。
- **改法**：
  1. `_prefetch` 增加【长期记忆】块：`memory.search("long_term_memory", message, top_k≤3)`，过相关度闸（复用 `_relevance`）后注入，标"（长期记忆·需本轮复核）"；无命中零成本。
  2. `_rag_block` 的 session 过滤白名单加 `long_term_memory`（或按 `meta.get("namespace")` 放行）。
  3. `recall` 改走 `search()`（语义检索）+ 保留 recency tau 排序，子串过滤仅作降级。
  4. **FTS 同口径**：INSERT（:196）与回填（:162）改 `to_tsvector('simple', _tokenize_chinese(content))`；**迁移**：存量行一次性回填（脚本进 scripts/，幂等可重跑）；`rag/postgres_fts.py` 同步改。
- **验证**：SQL 复现单（报告附的 `to_tsvector` 对照）改写成断言；中文检索冒烟：remember"偏好保守仓位"→ 下轮 prefetch 命中；跑 qd_smoke 记忆段。
- **风险/回滚**：低-中。回填脚本先在库副本演练；FTS 口径变更后旧 tsvector 不匹配新查询（回填解决）。

---

## P1 批（结构补全，按序做）

### P1-1 技能修订增量基准修复 + 淘汰闭环
- **根因**：修订读 `from root_id=`（chain/skill_brewer.py:545）但修订头写 `origin_root_id=`（:629）→ 第 2 次修订 since_id=None 喂全量历史；give_up 不落库（:727-733 `continue` 前没 `_ssl`）；`set_lifecycle`（skill_registry.py:544-560）零调用方。
- **改法**：
  1. 读写统一：写侧改 `from root_id=`（或读侧两 pattern 都认），且 since 基准推进到**上次修订版本**（revision>N 时读 `revision=` 之后的 delta，而非首酿 origin）。
  2. give_up 落终态：`_ssl(name, REVISE_MAX_STREAK)` + `set_lifecycle(skill_id, "disabled")`；`maybe_revise` 对 `low_streak>=MAX` 短路不再进修订。
  3. `set_lifecycle` 补 `can_transition` 自查（skill_registry.py:544 与 docstring 矛盾处）。
  4. 预选/注入侧消费 lifecycle：`plan/candidate_index.py:194` 的 `get_lifecycle_states` 读口已在——注意其 DB 失败 fail-open 会放行已禁用技能，改成"DB 失败时按禁用处理"或本地缓存上次状态。
  5. 顺手修 `reset_weights`（chain/reset.py:162-175）：UPDATE 加 `WHERE layer IN ('skill','factor','tool','chain')`（保住 brew_state/run_lock 行）；长期方案把 brew_state 迁出 `qd_agent_weights` 一列两用表。
- **验证**：单测——连续 REVISE_MAX_STREAK 轮低权重 ⇒ 第 N 轮 status=give_up 且 registry lifecycle=disabled 且预选不再出现；reset_weights 后 brew_state 的 revision/low_streak 不变。
- **风险/回滚**：低。lifecycle 首次接线前先对存量技能全量置 `active`（幂等初始化）。

### P1-2 任务规划 few-shot 与解析器格式对齐
- **根因**：`prompts/task_plan.yaml:143-168` 示例写 `## 规划元信息：领域=finance…`（同行、`=` 分隔），解析器（plan/plan_io.py:242-312）只认 `## 标题\n` 多行 + `领域[：:]` → 模型仿写示例 ⇒ goal/deliverables/task_mode/domains 全丢，方法论轮门控失效。两份子报告独立命中同一根因。
- **改法**：
  1. **双侧同时改**（单改一边=另一半回归）：示例改机器可读多行格式并补 `任务类型：数据` 行；解析正则容错 `##\s*标题\s*[:：]?\s*\n?`、`领域\s*[：:=]\s*`。
  2. 模板行 98 的加粗与 122 行"无加粗"要求统一。
  3. 补 S/F/方法论三类示例各一。
  4. `parse_plan` 加"goal 为空"计数进 report（观测解析成功率）。
  - ⚠ 项目规约：改 prompt 需按头部注释重刷 p9 基线（qd_prompt_eval）。
- **验证**：回放用例——把现示例文本直接喂 parse_plan，断言 goal/task_mode/domains 非空；跑 scripts/qd_prompt_eval.py 对比基线。

### P1-3 grounding_failed 服务层兜底 + 重写轮语料刷新
- **根因**：qd_service.py:1754-1757 只特判 `_ProbeInterrupt`，数字违规答复原样下发；qd_grounding.py:155 corpus 在重写循环外取一次，重写轮新取的合法数字不在语料 → 二次误伤；:164 重写轮 `_steps_taken=0` 绕步数闸。
- **改法**：`_run_sync` 对 `status=="grounding_failed"` 下发安全文案（照抄 banned 路径的替换样式）+ 原文不发；重写循环每轮后 `corpus = self._observation_corpus()` 重取；重写轮不归零 `_steps_taken`（给 ≤3 步独立小预算）。
- **验证**：构造含编造数字答复 ⇒ 用户侧收到"未过溯源校验"文案；重写轮真取数后应通过。

### P1-4 schema 描述截尾保契约 + 别名通道
- **根因**：`tools/_schema_gen.py` `description[:1024]` 硬截尾部 Returns/⚠ 段；`skills_adapter.py:1024` `_skill_aliases(name, None)` 硬编码 None，frontmatter `metadata.aliases` 永不生效。
- **改法**：截断**保尾不保头**（Returns/⚠ 是调用契约）：先截正文描述、保留 `_comp`；上限改 `QD_SCHEMA_DESC_MAX` env。`SkillInfo` 加 `aliases` 字段，`_scan_markdown` 解析 frontmatter aliases，`match_skills_bm25` 传 `info.aliases`。
- **验证**：长描述工具的 schema 尾部含 Returns 段；BM25 用 frontmatter 别名查询能精确命中。

### P1-5 交易确认闸 fail-closed + 共享态收编
- **根因**：qd_guards.py:57-61 registry 异常 `except: return None`（放行）；`_qd_plan_g/f` 挂 service self（写 :1630-1634 读 :1267,1304）跨会话竞态。
- **改法**：确认闸异常返回 deny（"无法校验确认状态，请带 confirm=true 重试"）；`_qd_plan_g/f` 移到 per-session（agent 实例属性或 `_prefetch` 入参传递）。
- **验证**：mock registry 抛异常 ⇒ 交易动作被拦；两会话并发跑 plan=G/S 混合场景无交叉注入（trace 核对）。

### P1-6 claim 抽取回退补全
- **根因**：chain/claim_extract_llm.py 回退只在校验前（:366-370），校验循环全丢后 `return out`（:515）= 静默 claims=0。
- **改法**：循环后 `if not out and _looks_directional(answer, prof): return None`；quote 比对加去标点/全半角归一的宽松层；每篇落 `{parse_fail, retry, dropped, kept, channel}` 一行 JSONL（进 tmp/ 或轻量日表，供 stat_mining 读）。
- **验证**：构造 LLM 改写标点的 quote ⇒ 走规则通道而非 0 条。

---

## P2 批：提智专项 —— 智商五维展开

> 智商 = 提示词质量 × 上下文质量 × 工具质量 × 流程设计 × 反馈闭环（乘法关系：任一维≈0 全盘不亮）。
> 实践排序（本方案采纳）：**先三件套（提示词 + 反思步骤 + 评估集）**——性价比最高、不动数据层；
> 再**根据失败案例逐步补上下文和工具**（数据驱动，不拍脑袋）。
> 代码现状锚点：`qd_system.txt` 仅 33 行且全是"禁止"红线缺正面推理脚手架；
> `evidence_review`（qd_grounding.py:48-51）默认关且 verdict 只追加文本不影响流程；
> `bench_tasks.yaml` 仅 25 个 seed 题，`qd_bench import-traces` 命令已有但未形成失败挖掘环。

### 三件套先行（T 系列）

#### T1 提示词质量（第一杠杆：规划器是全链第一跳，system 是每轮必发）

- **T1-1（联动 P1-2）修复 task_plan.yaml few-shot 与解析器失配**——示例教的是 parse_plan 读不出的格式（`## 规划元信息：领域=…` 同行 + `=` 分隔），模型仿写 ⇒ goal/task_mode/domains 全丢。规划器示例错一处 = 系统性误派。同改两侧（示例 + 正则），补 S/F/方法论三类示例。
- **T1-2 qd_system.txt 增「分析方法」段（正面推理脚手架）**：现有 33 行全是"数字纪律/交易纪律/任务范围"等禁令，缺"怎么想"。补四条：
  1. **假设驱动**：分析类任务先列 1~3 个候选假设 → 逐假设取证 → **证伪优先**（先找反对证据再找支持证据，防确认偏误）；
  2. **多空对照**：方向性结论必须含最强反方观点 + 为何不采纳（不许只罗列支持证据）；
  3. **基率意识**：给"看好"结论前先给同类情境历史基率/胜率参照（无参照写"无基率参照"）；
  4. **口径显式化**：时间口径（T+N）与数据口径（前复权/盘中/近似）先于结论声明。
- **T1-3 交付前自检清单嵌入输出格式段**：出 final answer 前逐项过：①每个数字有来源/算式 ②每个结论有证据链 ③时间口径已写 ④风险段在 ⑤不确定处用 T1-4 的措辞——把 grounding 门**事后重写**的一部分成本前置为自查（事后门是兜底不是主防线）。
- **T1-4 不确定性表达规范**：置信度语言映射表（"暂不判断 / 可能 / 较大概率 / 高置信"各对应什么判据），与 evidence review 的"置信度<0.5 ⇒ 暂不判断"（qd_grounding.py:40-45）对齐；消灭"应该大概差不多"类模糊措辞与"必然"类过度确定两个极端。
- **T1-5 few-shot 动态化**：从 T3-6 golden 答案库按任务类别取 1~2 条高分答案骨架注入（不是全量塞——token 敏感，tier_on 机制就是为此存在的）；示例必须与 T1-1 的格式契约同源生成。
- **T1-6 prompt 改动纪律（流程红线）**：任何 prompt 改动必跑 `python app/agent/scripts/qd_prompt_eval.py` 对 baseline diff（PASS→FAIL = 回归，非零退出）；改 task_plan.yaml system/user 还须 `python tests/_p9_preselect_baseline.py --save` 刷新（头注已有此规约，此处推广为全 prompt 通用纪律）。
- **T1-7 口径陷阱库按需裁剪**：finance_discipline.md（51 行）全量注入改为按任务类型裁剪（盘中 vs 收盘、选股 vs 复盘），减少无关纪律稀释关键纪律的注意力税。

#### T2 反思步骤（把"事后拦截"前移为"交付前自审"）

- **T2-1 evidence review 升级为结构化 verdict（默认开）**：现状是默认关（QD_EVIDENCE_REVIEW 显式=1 才开）+ 只 append 文本。升级：
  - verdict ∈ {可交付, 需补证(缺哪条), 暂不判断(理由)}；
  - "需补证" ⇒ 触发 **≤1 轮定向补取**（只补缺的那条，不是全文重写）；
  - "暂不判断" ⇒ 按此交付（敢说不知道，与 T1-4 措辞规范合流）；
  - 成本闸：仅含方向/交易结论的任务触发，纯数据查询跳过；反思 ≤2 次（与无进展断路器同源哲学——反思也会螺旋）。
- **T2-2 多空对照 pre-mortem**："列出反对本结论的最强 1~2 条证据/情形"强制进风险段。evidence_extract.md 的 falsifiers 是同一思想但只在事后 C3P 用——前置到答案生成（注：c3p.py:371-372 的证伪硬门保持不动，这是生成侧互补，不是重建）。
- **T2-3 计划-执行对账**：run 收尾对账 plan 步骤 vs 实际工具调用序列，跳过/改写步骤的偏差写进答案尾注（"留痕可复测"原则已有（qd_system 重活分发段），此处落地为机制）。
- **T2-4 反思结果留痕**：review verdict / pre-mortem 条目落 trace，供 T3-2 失败挖掘与归因（无留痕的反思无法被评估）。

#### T3 评估集（一切提智改动的证明装置 + 失败案例的唯一来源）

- **T3-1 trace 导入真实任务扩容**：`qd_bench import-traces`（命令已有）把 bench_tasks.yaml 从 25 seed 扩到 ≥50 真实任务，每类别 ≥10；seed 保留作 easy 层。
- **T3-2 失败案例挖掘环（"根据失败案例补能力"的数据源）**：从 qd_traces 自动筛 grounding_failed / 交付未覆盖 / 回炉>1 / fabricated_entity / 断路器触发案例 → 转 bench 任务 + 归因标签 → 这是 T1/T2 补丁的靶子。
- **T3-3 任务分层标签**：easy/medium/hard × 失败类型标签（编造类/螺旋类/口径类/误派类/截断类）——回归时能定位"哪类失败复发"。
- **T3-4 A/B 评测协议**：prompt 改动跑 N≥3 次取分数分布（温度/随机性），不单跑定生死；qd_prompt_eval 加 `--repeat N`。
- **T3-5 分数维度补"效率"**：工具调用数/步数/耗时 vs 同类基线——防"高分但烧 40 步"（现有 coverage/grounding/claims/structure 只量质量）。
- **T3-6 golden 答案库**：bench 高分答案沉淀为 few-shot 素材（与 T1-5 闭环）+ tests/golden 回归基线。
- **T3-7 评测频次制度**：prompt/护栏改动 → prompt_eval；每周 → bench 全量跑分趋势（qd_bench 只出单次分数，补趋势记录）。

### 循环引擎（五维乘法的放大器）

```
T3-2 挖失败 → 归因到五维（缺想法=提示词？缺证据=上下文？缺能力=工具？流程错？反馈断？）
  → 最小补丁（优先 T1/T2 文本改动，其次上下文/工具） → T3 回归验证 → T3-6 沉淀 golden
```

每轮循环只改一处、只验证一次增量——这是"智商"可测量增长的唯一通路，避免大重构无法归因。

### D 系列：按失败案例补上下文/工具/流程/反馈（数据驱动，后置）

> 下列各项何时启动，由 T3-2 挖出的失败类型分布决定；原 P2-1~P2-6 重编号并入对应维度。

- **上下文维度**：D-证据台账（运行中维护 {claim,value,source_tool,step,anchor} 结构化台账，压缩/回炉/续跑以台账为准——解决压缩丢真值/grounding 语料不刷新/回炉丢细节三问题）；D-教训注入（原 P2-2：_prefetch 增【近期教训】块，查 verdict=miss claim + failure_modes，≤3 条）；D-压缩保真（旧数字带 [历史·需复核]）。
- **工具维度**：D-span 数字溯源（原 P2-1，最大杠杆：逐数字 [来源:工具名#步号] 标签，软模式先上）；D-可行动错误（失败观测附正确参数+取值域+替代工具）；D-schema 契约（P1-4）；D-证据包 meta + drop-one 消融。
- **流程维度**：D-一致性 linter（原 P2-3：散文数字 vs 表格数字交叉比对）；D-动态再分解（大任务执行中再拆，不整轮回炉）；D-锻造回放验收（原 P2-4）。
- **反馈维度**：D-经验用腿（P1-1 邻域：link_outcomes→effective_weight→预选消费）；D-校准概率进结论（原 P2-6："看涨 62%（校准偏差±8pp）"）；D-p_base 代码自动关联（口径严格匹配的 claim 由代码直接挂冻结基线，契约 v3 拍板 frozen_baseline 是否进 Brier——参考《A股Agent能力提升_结论_20261123》§5.1 杠杆最大项）；D-实体解析合法源（原 P2-5）。

---

## 实施顺序与依赖

> **[OpenClaw 定稿同步 2026-12-13]** 两处按《Agent提智能力体系_通用与专用分层卡片化设计_20261213.md》§10 最终裁决对齐：①C4：评估基线改为**常驻机制**（metrics JSONL 从第 0 天起采集），不再表述为“第 4 波才立基线”；T3-1/T3-2 扩容仍按第 4 波滚动。②C6/R4：P1-3“重写轮每轮重取 corpus”是被台账 Phase 2 取代的临时止血，标注后勿双轨建设。原文保留备查。

```
第 1 波（互不依赖，可并行）：P0-1、P0-2、P0-4、P0-5、P1-6
第 2 波（依赖第 1 波）：P0-3（依赖 P0-2 观察 lint 恢复后行为）、P1-2、P1-3
第 3 波：P1-1、P1-4、P1-5
第 4 波（三件套·提智主线）：T3-1/T3-2 先立评估基线 → T1-1/T1-6（修示例 + 立改动纪律）
  → T2-1（反思升级）→ T1-2/T1-3/T1-4（提示词补强）→ T2-2/T2-3 → T3-3~T3-7
第 5 波（D 系列，按 T3-2 失败分布定优先级）：D-span 数字溯源 / D-教训注入 / D-一致性 linter 为候选首排
```

- **提智主线顺序理由**：评估基线先行（否则 T1/T2 改动无法归因）；T1-1 是已知失配必须先修；
  T2-1 反思升级杠杆大于继续堆提示词条目；提示词补强集中在 T1-2~T1-4 一次成型避免反复刷基线。
- 每波上线跑 `scripts/qd_smoke.py` 全量 + `qd_prompt_eval` 对 baseline + 抽 2~3 个真实问题人工核对 trace。
- 所有新闸配 env 总开关（默认先开观察或先关灰度，按条内【风险】定）。
- 工时估算：P0 批合计 ~2-3 天；P1 批 ~4-5 天；P2 批按条 1-3 天。

## 全局风险清单
1. R4/裁剪恢复后过裁 → 观察 trace `lint.pruned` 比例，异常回退开关。
2. 数字门加严误杀"方法论回答里的示例数字" → 方法论轮豁免/降级 guide。
3. FTS 口径迁移存量数据 → 回填脚本幂等 + 库副本演练。
4. prompt 改动（T1-1/T1-2）按项目规约重刷 p9 基线 + qd_prompt_eval baseline，避免基线漂移；
   提示词三件套一次改一批（T1-2~T1-4 合批）再刷，避免基线反复重置。
5. T2-1 反思默认开 → 成本上升（每次交付多 1 次轻量 LLM）→ 先仅方向/交易类任务开，观察成本再扩。
6. T3 A/B 协议 N≥3 次 → 评测成本×3 → 仅 prompt 改动时用，日常周跑单次即可。
7. 多人协同：以上改动均为增量修改、不删他人内容；改到共享文件（prompts/、qd_system）时保留原注释并在文件头 docstring 同步修改记录（署名+日期）。

---

## 附录：深度篇 —— 智商的五层深化架构

> 前提修正：「提示词×上下文×工具×流程×反馈」是**工程分解**；真正的智能来自三件事的乘积：
> **经验压缩成先验**（晶化智能）+ **不确定下的高效搜索**（流体智能）+ **校准的自知之明**（元认知）。
> 下面五层按此重排，每层给代码落点。三件套（T 系列）是地基，五层是地基上的建筑。

### 第 1 层 · 认知架构（怎么想）

1. **双过程架构（System 1/2）**：智能=直觉（模式识别）+ 深思（慢推理）的分工。
   - 任务指纹命中已知形状（forge_key 指纹可复用）→ **快通道**：直接 S 模式跑已验证路径，零规划开销；
   - 陌生/高风险任务 → **慢通道**：完整规划 + 启用下方 2~4 条。
   - 落点：plan/ 的 fast_route 雏形升级为正式双通道；拒绝所有任务一视同仁地用功。
2. **工作记忆外置（分析台账）**：科学家的实验记录本。执行中维护结构化 state：
   `{假设列表+各自证据±, open_questions, data_inventory, 口径声明}`——压缩/回炉/续跑以台账为准，不靠 messages 考古。一石三鸟：压缩丢真值、grounding 语料不刷新、回炉丢细节。**最值得的单点架构投资**。
3. **假设空间搜索 > 单路径生成**：现在是"生成→事后拦截"单轨。升级为 k 路候选分析（不同侧重）→ 证据打分 → 择优/合并。
   ⚠ 严格区分：self-consistency（同模型 k 采样）是**置信度估计器**不是独立证据（文档已禁"投票冒充证据"）；真多样性必须换信息或换程序（如红队视角 prompt 专司反驳）。
4. **信息价值（VOI）驱动取数**：智能的标志不是取全数据，而是"取最能改变结论的数据"。取数前自问：当前假设分歧点在哪？哪步输出能判别？判别力低的维度直接标"未获取"。
   落点：plan_text 执行流程段每步加"本步判别哪个分歧"——顺带砍掉大量无效取数（1.log 15 次取数管线的病根之一）。

### 第 2 层 · 认知免疫（少犯错）

5. **反模式库 DSL**：20+ 断路器从散落 if-else 补丁 → 声明式 `{触发器→对策→遥测}` 表，统一 trace/优先级/可测可演进；每条挂事故 id 可回溯。
6. **不确定性传播**：数据口径近似（approx/qfq/盘中）→ 结论置信度**显式衰减**（"方向性判断，因近似口径降一档"），不只靠引用时标口径词。
7. **会话内自洽检查**：跨轮矛盾检测（同标的上轮看多下轮看空且无新证据）→ 注入"你上轮说过 X，因为什么变了？"——多轮会话的智商品格。
8. **时效意识（staleness-aware）**：锚点数据带年龄；过盘中/收盘时点边界 → 主动重验（"关键锚点本轮复核"红线的机制化）。

### 第 3 层 · 晶化智能（越用越聪明）

9. **语言校准闭环**（把预测校准推广到全部表达）："较大概率/可能/高置信" ↔ 库中实际兑现频率对齐（outcome 统计已可算）。当 agent 说"较大概率"时历史兑现率真的 ≈70%——罕见且真正聪明的品性。
10. **结构化类比（CBR 升级）**：案例检索从文本相似 → **任务结构相似**（同工具序列/同交付形状/同失败模式）；成功轨迹直接当计划种子注入（procedural memory），不只是金例文本。
11. **启发式蒸馏**：skill_brewer 只酿"流程技能"。补酿**判断启发式**（带出处的 rules of thumb："资金与价格背离时信资金，因为 X 事故"）——专家的直觉就是被压缩的启发式库。
12. **失败聚类→对策匹配→自动注入→回归**（循环引擎工业化）：失败聚成模式 → 命名绑定对策 → 【近期教训】注入 → 回归集验证有效才固化。航空业 ASRS 的路子。

### 第 4 层 · 元认知（知道何时用功）

13. **自适应推理深度**：算力花在不确定处——高风险/低置信（分歧大/涉交易）→ k 路+互审+深反思；简单数据查询 → 快路径直出。
14. **终止判断**：主动收尾 = 边际信息增益 < 成本；交付缺口感知（哪些缺口可接受、哪些必须补）。"知道何时停"是智能的高级形态——现在全是硬阈值断路器，缺软的"够了"判断。
15. **用户模型 + 自我模型**：用户风险偏好/资金约束/视界习惯 → 输出适配（"买什么股"的正确答案是**决策框架**而非数据罗列）；agent 按域历史胜率知道自己擅长什么 → 没把握的域主动降置信。

### 第 5 层 · 评估深化（天花板）

16. **从形式检查到判别性评估**：keyword 检查（has_numbers/has_direction）只测形式，会教会模型"凑形式"（Goodhart）。升级：pairwise judge（旧 vs 新答案哪份好）+ human-anchored agreement 对账 + **alpha 化**（分析质量最终看 T+N 兑现，prediction_contract 链已有基建）。
17. **盲测集**：留出事故集永不进 few-shot/调参——防"背题"。
18. **智商仪表盘**：分维度可测定义——正确性（兑现率）/ 校准度（Brier + 语言-频率对齐）/ 效率（步数/token）/ 自洽（跨轮矛盾率）/ 复盘率（同失败复发率）。月度趋势 > 单次分数。

### 三条反直觉原则

- **更聪明 = 有时少答**：强制"暂不判断"出口；宁缺毋滥是智商品格，比凑满交付更高级。
- **删纪律比加纪律更提智**：提示词注意力是稀缺资源，每次加红线先做减法审计（T1-7 的推广）。
- **任务理解 > 数据完备**：意图理解（resolvers/ 雏形）比多拉 10 个工具更能提智——答对问题比答全数据重要。

### 与三件套的衔接（起手式）

| 层 | 起手式 | 依赖 |
|---|---|---|
| 1 认知架构 | 分析台账（#2）先行 | P0 修复完成后 |
| 2 认知免疫 | 反模式 DSL（#5）先整理现有断路器 | 无 |
| 3 晶化智能 | 失败聚类工业化（#12） | T3-2 挖掘环 |
| 4 元认知 | 自适应深度（#13）轻量版 | T2-1 verdict |
| 5 评估深化 | pairwise judge + alpha 化（#16） | T3 基线 |
