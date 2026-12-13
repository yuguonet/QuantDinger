# QuantDinger `app/agent` 缺陷·弱点·提智评估（总报告）

- 日期：2026-12-13 | 方法：代码为准（文档/注释只作线索，逐条用调用点验证）
- 范围：执行核（qd_agent/llm/grounding）+ 规划/工具层 + 记忆/学习闭环 + 技能/RAG/服务编排，共 ~77k 行
- 明细报告（均含 file:line 证据）：
  - `.openclaw/tmp/audit_core_loop.md`（执行核·主审计）
  - `.openclaw/tmp/audit_plan_tools.md`（规划+工具层）
  - `.openclaw/tmp/audit_memory_learning.md`（记忆+经验学习闭环）
  - `.openclaw/tmp/audit_skills_rag_service.md`（技能+RAG+服务编排）

---

## 0. 总体评估

**工程质量高于平均水平**：失败留痕、fail-open、事故注释、smoke 守卫、断路器体系都认真做过，run_skill 执行链（子进程隔离+看门狗）等局部达到生产级。

**但系统有三个结构性病灶，都在"智商"关键路径上：**

1. **"学"与"用"断裂**——记忆/经验/技能酿造大量代码在"记"，几乎没人"用"：长期记忆写进库永远不被注入、经验目录纯只写、技能淘汰是死胡同。闭环只有前半段。
2. **"防"与"导"失衡**——运行时护栏 20+ 个（断路器/熔断/门控），全是事故后的止损补丁；前置的规划/检索/示例这些决定答案上限的环节反而有 P0 级死代码/失效。
3. **"宣称"与"行为"脱节**——多处注释/文档宣称的防线在代码里是死的（lint 校正、域兜底、lint 减法、BM25 别名、数字门强度），trace 统计还在按"有这道防线"记账，误导后续迭代。

---

## 1. P0 缺陷 Top 10（按危害×频率）

| # | 缺陷 | 位置 | 危害 |
|---|------|------|------|
| 1 | **RAG 多路召回 RRF 融合把同路由文档坍缩成 1 条**（`_doc_key` 拿路由常量 source 当唯一 id）→ top_k=3 实际≈路由数，召回严重漏 | rag/retriever.py:20-25, 449-462 | 知识注入质量整体退化 |
| 2 | **规划 lint"确定性校正"整链永久失效**：`parse_plan` 恒返回 `parsed: False` → R4 零相关裁剪/R4b/低置信告警全是死代码，误选工具原样进工具面 | plan/plan_io.py:353 → qd_plan.py:454 → plan/tool_plan.py:374 | token 浪费+误选干扰（已抽查坐实） |
| 3 | **域兜底网不存在**：`detect_domains` 恒返回 `[]` → fallback/R1 补位/目录收窄分支全死；预选空手后只剩 search_tools 自救 | plan/domain_state.py:181-194（已抽查坐实） | 预选塌缩时无确定性补位 |
| 4 | **单标的问法（"分析600519"）预选目录被缩到 1 个工具**：`_PREFERRED`=字典序最小工具、默认集恒 1 个 → 工具召回塌缩，最常见问法受伤最重 | plan/tool_plan.py:175-206, plan/catalog.py:242-252 | 覆盖面最大的高频场景 |
| 5 | **长期记忆"写得进、取不出"**：`remember` 写 long_term_memory 命名空间，预取只读本会话近 6 条，跨 session 过滤把它全丢 | tools/memory_tools.py:17,36 / qd_service.py:296,357（已抽查坐实） | 记忆闭环断裂 |
| 6 | **中文全文检索召回≈恒空**：查询侧切字/bigram、文档侧 `to_tsvector('simple')` 索引原文，口径不一致 gram 永远命不中 | memory/postgres_memory.py:39-49 vs 162/196（已抽查坐实） | 中文知识/历史检索失效 |
| 7 | **数字溯源门对"零工具调用纯幻觉"不设防 + 比例式漏放单点编造**：无语料整个跳过；≥4 数字才查、30%/50% 比例门；`numbers_match` /100 变体假匹配（3.2 借 320 溯源） | qd_grounding.py:156-158, utils/grounding.py:259-305 | 量化系统可信度根基 |
| 8 | **溯源整改指引教模型"洗数字"**："标注来源或'估算'"让编造合法化过门 | utils/grounding.py guide 话术② | 幻觉被制度化 |
| 9 | **技能修订读写标记不对称 + 淘汰死胡同**：`from root_id=` vs `origin_root_id=` 读不到 → 第 2 次起修订退化全量历史反复强化；give_up 不落库、`set_lifecycle` 零调用 → 坏技能无限修订烧钱 | chain/skill_brewer.py:545/629/727-733, skill_registry.py:544 | 技能库不能自我净化 |
| 10 | **`grounding_failed` 被服务层忽略**：数字违规答复原样下发用户（营销短语路径有替换、数字路径没有） | qd_service.py:1754-1757 | 门形同虚设的最后一环 |

**其余值得单列的缺陷**（详见子报告）：任务规划 few-shot 教的是解析器读不出的格式（task_mode 恒回落"数据"→方法论问题跑成取数管线，B9/B10 两报告独立发现同一根因）；grounding 重写轮语料不刷新+步数归零（误伤真数据/预算旁路）；交易确认闸 registry 异常即放行（应 fail-closed）；`_qd_plan_g/f` 挂 service self 跨会话竞态；schema description 尾部截 1024 把 Returns 契约切掉；工具失败 1 次即全 run 禁用不可解除（瞬时故障封死整个维度）；`reset_weights` 无 layer 过滤误伤 brew_state；claim 抽取校验后抽空不回退规则通道。

---

## 2. 弱点画像（不是 bug，但压智商上限）

1. **断路器堆叠场**：execute_action 270 行 7+ 个事故补丁无统一优先级，组合行为靠人肉推理；控制信道靠 `add_message('user',…)` 注入十余处纠偏指令，marker 清理靠字符串前缀，模型转述即漏清。
2. **学习管道数据质量失真**：activate_tools 超容量淘汰后 trace 虚报"已激活"、补位截断旋钮 no-op、曝光 kind 索引错位——pairs/cooc/skill_events 全吃 trace，学到的权重系统性偏移。
3. **归因信号层层稀释**：root.correct 平摊到链上每个工具、多技能 root 一律 unattributable、weight_of 限幅 [0.9,1.1] 仅重排——T+N 反馈链真实接线但效果可能小到测不出（缺度量）。
4. **案例库热路径**：每条消息全表拉 2000 行 embedding + 外部 embed 调用，老案例静默不可见，表只增不减。
5. **多轮续接脆弱**：RAG 相关度二元组闸对指代追问（"那第二只呢"）必 0 分 → 记忆/检索全不注入；意图门控 `intent=""` 恒不触发（死代码）。
6. **上下文压缩可能把旧数字洗成事实**：压缩规则要求 [参考资料] 块 verbatim 保留，与"历史数字必须复核"纪律有张力。
7. **主链路 LLM 调用无独立超时/重试控制**（tenacity 硬编码 5 次，自述 timeout=5 实测 52.9s）；预选 LLM 37~152s 无预算。
8. **25+ per-run 状态手工逐个重置**，漏一个=跨 run 泄漏（历史事故同型）。

---

## 3. 提智路线图（ROI 排序）

### 第一梯队（修了立刻变聪明，1-2 天/条）
1. **逐数字来源标注（span-level grounding）替代比率式**——输出模板强制每个数字带 [来源:tool#step] 或算式；锚定基建已有（`_observation_out_files`+anchor 短路），从可选变默认；空 corpus 加严；删掉"标估算即过"话术。**量化可信度最大杠杆。**
2. **修 P0 三连：RRF 去重键 / lint `parsed` 判据 / 单标的默认集**——三处都是一行到几行的修复，直接恢复"检索-规划"两条主防线。
3. **错误复盘注入 prompt**：本轮 miss claim / grounding_failed / 断路器触发事件 → 下轮 prefetch 注入【近期教训】≤3 条"勿重蹈"。数据已采集（case_memory failure_modes），零新表，从"止损"变"预防"。
4. **修记忆三断点**（长期记忆注入 + 中文 FTS 同口径分词 + recall 走 search）——"记住该记的"才有意义。

### 第二梯队（结构性，3-5 天/条）
5. **给经验闭环补"用"腿**：link_outcomes 接 sync_outcome_from_resolution、实现 effective_weight、预选消费 validated 经验；否则 evaluation_store 是纯成本中心。
6. **技能淘汰/修订闭环补全**：give_up 落终态+set_lifecycle 接线+预选消费 lifecycle；修订增量基准推进到上次修订。
7. **结构化交付前验证**：evidence review（已有雏形默认关）升级为逐 deliverable 的 verifiable claim + 复核工具，不过自动续跑；"暂不判断"传导为置信标注。
8. **few-shot 与解析器格式对齐**（规划器是全链第一跳，示例错一处=系统性误派）+ 收窄目录改"plan 声明域∪共现 top-M∪词面命中"。

### 第三梯队（基建质量）
9. 学习质量指标面板（claim 抽取丢弃率/案例命中率/weight 翻转率落 JSONL 接 stat_mining）——没有度量，所有闭环无法证明有效。
10. 护栏事件回归集（每条事故进 qd_smoke，护栏改动跑回归）；Guard pipeline 统一声明式规则表。
11. 案例库粗排/去重/归档；RAG reranker 接线+量纲归一；主链路 LLM 超时旋钮回灌。
12. 衍生数字强制走代码计算（百分比/均值必须 runner 算出带算式），机制上消灭心算错误。

---

## 4. 复核记录（2026-12-13 二审，独立回代码验证）

| 论断 | 复核结论 | 验证点 |
|------|---------|--------|
| lint `parsed` 恒 False | ✅ 坐实 | plan_io.py:353 无置 True 路径；tool_plan.py:374 `if …and parsed…` 永不进 |
| `detect_domains` ≡ [] 打死兜底 | ✅ 坐实（表述修正） | domain_state.py:181-194 恒 `return []`；⚠ docstring 自称"设计而非退化"（一级域化）——缺陷实为**下游兜底/统计叙事与之矛盾**，三层兜底网确不存在 |
| 单标的预选缩到 1 工具 | ✅ 坐实 | `_SINGLE_STOCK_DOMAINS=("finance",)` → `_PREFERRED[dom]=sorted(names)[0]`（字典序首）→ shrink_catalog `return list(default_set)[:limit]` |
| schema 描述截尾丢 Returns 契约 | ✅ 坐实 | _schema_gen.py: `description += "\n"+_comp` 后 `[:1024]` 硬截，Returns/⚠ 段在尾部先被切 |
| 技能 BM25 别名硬编码 None | ✅ 坐实 | skills_adapter.py:1024 `_skill_aliases(name, None)` 全仓唯一调用点 |
| RAG RRF 去重键坍缩 | ✅ 坐实 | `_doc_key` 依序取 id→doc_id→source_id→url→source；doc_item metadata 无 id、source=路由常量；fused[key] 按 key 累加（retriever.py:470-493） |
| 长期记忆写得进取得不出 | ✅ 坐实 | remember→`long_term_memory` 命名空间；_memory_block 只读本会话 get_history(limit=6)；_rag_block 跨 session 全丢 |
| 中文 FTS 查询/索引口径不一致 | ✅ 坐实 | 查询侧 `_tokenize_chinese`（gram）用于 tsquery；INSERT/回填 `to_tsvector('simple', content)` 原文 |
| 修订标记读写不对称 | ✅ 坐实 | 初酿写 `from root_id=`（brewer:464）、修订写 `origin_root_id=`（:629）、修订读 `from root_id=`（:545）→ 第 2 次修订 since_id=None 全量历史 |
| 技能淘汰死胡同 | ✅ 坐实 | give_up 仅 append+continue 不落库（:727-733）；`set_lifecycle` 全仓零调用方（grep 空） |
| reset_weights 无 layer 过滤 | ✅ 坐实 | reset.py:162-175 UPDATE 无 WHERE，brew_state 语义列同毁 |
| claim 抽取校验后抽空不回退 | ✅ 坐实 | 回退仅在校验前 `if not items`（:366-370）；校验循环后 `return out`（:515）空也无回退 |
| grounding_failed 服务层忽略 | ✅ 坐实 | qd_service 仅特判 `_ProbeInterrupt`（:1755），grounding_failed 零消费 |
| _qd_plan_g/f 跨会话共享态 | ✅ 坐实 | 写 :1630-1634 / 读 :1267,1304 均挂 service self，chat() 并发 _run_sync |
| numbers_match /100 假匹配、空 corpus 跳检、比例门漏单点 | ✅ 坐实（主审计自核） | utils/grounding.py:200-210, 259-305；qd_grounding.py:156-158 |

**修正 1 处**：B2 的"域兜底失效"定性不变，但 `detect_domains≡[]` 本身是 2026-12-04 一级域化的**有意退役**（docstring 有明文），真正的问题是：① 下游 fallback/R1/收窄分支没跟着退役成为死代码；② plan_stats/文档仍按"三层兜底网"叙事给处置指引。修复方向二选一：接通 plan 声明域替代，或明确删防线并改文档，别留双叙事。

## 5. 提智增补建议（第二轮思考，在既有路线图之外）

### A. 契约式生成 > 运行时拦截（架构级方向）
当前 20+ 护栏本质是"生成自由文本→事后判违规"。把**结论输出改成结构化契约**（逐数字带 source span、逐结论带 confidence+falsifier、逐交付带 verifiable claim），校验就从"猜"变"查"——护栏从 20 个启发式缩成几个 schema 校验器。这与提智 1（span-level grounding）同源，但应推广到整个交付格式。

### B. 文内一致性 linter（便宜、确定性、立刻有用）
LLM 常见失败：摘要文字与表格数字对不上（10 倍错位事故已在 _history_headline 注释出现过）。加一个纯确定性检查：结论散文中的数字 vs 表格/JSON 数字交叉比对，不一致即重写。不需要 LLM，与 grounding 引擎同基建。

### C. 锻造技能"历史用例回放"验收
publish_forged_skill 目前只做结构门禁。发布前拿 1~2 个历史已答问题 dry-run 新技能，与已知结论比对（覆盖率+数字一致性），过了才入库。技能库质量的源头闸门，比事后修订（B3/B4 病灶区）便宜得多。

### D. 运行中"证据台账"替代会话史依赖
执行中维护结构化 evidence table（{claim, value, source_tool, step, file_anchor}），压缩/回炉/续跑都以台账为准而非 messages 考古。同时解决：压缩丢真值、grounding 语料不刷新（B4）、回炉摘要丢细节三个问题。

### E. 实体解析器纳入合法源
虚构标的护栏（run_skill 6 位码）会误伤"用户说名称、模型解析出代码"的合法路径。把 resolvers/ 的名称→代码解析结果登记为合法源（与用户消息并列），并把护栏覆盖面从 run_skill 扩到所有工具参数——误杀和漏杀同时修。

### F. 预测-校准闭环输出置信度
chain/ 已有 prediction_contract/calibration/judge_stats 基建（但多处只统计不生效）。把校准后的概率直接输出到结论（"看涨 62%（历史校准偏差 ±8pp）"），并用 Brier 分数驱动校准更新——量化投研的答案应该带可检验的概率，而不是定性形容词。

### G. 观测层"摘要+原件"双层已有雏形，向模型端推广
_observe 已做落盘原件+截断。建议工具返回值统一"结构化摘要在前、原件路径在后"，并把 `_qd_render_params` 式的"可行动错误"扩展为常规（失败时给正确参数+替代工具+取值域）——直接降低换参螺旋和熔断后的维度空洞。

### H. 会话级 A/B 与回归门禁
qd_bench/qd_smoke 已有规模（3365 行 smoke）。把事故回归用例化后，prompt/护栏/规划模板的任何改动跑 golden 对比（tests/golden 已有雏形）——现在提智改动的效果只能靠体感，这是所有后续提智的"证明装置"。

## 6. 已核实"不是问题"（防重复审计）

- evaluator 权重→weight_hints→planner 反馈链真实接线；技能事件链（record_selection→mark_injected→mark_run_outcome→aggregate_feedback）调用点齐全；案例记忆四路接线真实。
- run_skill 执行链（子进程隔离+超时/停滞看门狗+同参去重）工程质量好。
- 预算/步数熔断、瞬态控制消息清理、空回复轻推等容错语义经多轮事故打磨，自洽。
