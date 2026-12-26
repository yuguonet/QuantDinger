# Tool Search（工具渐进披露）落地方案

> 来源：TraeCode / 2026-12-24 会话
> 目标：用「按需发现 + 按需加载」替代「plan 分域预选」，同时对齐 Anthropic 官方 Tool Search Tool。
> 前置结论：**项目已经实现了约 80%**，本方案只补 2 处差距，不重写。

---

## 一、结论摘要

| 结论 | 说明 |
|---|---|
| 不需要从零实现 Tool Search | `search_resources` / `activate_tools` / core+on_demand 分层 / 激活上限 都已存在 |
| 真正缺的是 2 件事 | ① 模型看不到「有哪些工具可搜」（缺 Layer 1 常驻摘要）；② plan 的域预选仍在驱动激活，与搜索并存 |
| 做完后 | `plan` 的域/工具预选职责可退役，plan 只剩（或整体删除）技能提示 |

---

## 二、现状盘点（已具备的能力）

| 能力 | 实现位置 | 状态 |
|---|---|---|
| 工具全量定义快照（name → schema） | `qd_tool_face.py::_sync_tool_tiers` (`_host._defs_by_name`) | ✅ 已有 |
| 分层：常驻层 / 按需层 | 同上（`_core_names` / `_on_demand_names`） | ✅ 已有 |
| 激活按需工具（带来源优先级淘汰） | `qd_tool_face.py::activate_tools(names, source=...)` | ✅ 已有 |
| 激活容量上限 | `max_active_domain_tools`（默认 20） | ✅ 已有 |
| 模型可见的「发现」入口 | `tools/resource_catalog.py::search_resources(query, kind, count)` | ✅ 已有 |
| 发现即自动激活 | 同上（注释：「tool 命中走自动激活纪律，与 search_tools 同一机制同一上限」） | ✅ 已有 |
| 按层浏览 | `resource_catalog.py::list_resources()` | ✅ 已有 |

**对照 Anthropic Tool Search Tool**：

| 官方能力 | 本项目的等价物 | 差距 |
|---|---|---|
| 不预加载全部 schema | `_on_demand_names` 分层 + `_docs_by_name` 懒取 | 无 |
| 搜索工具目录后加载 3–5 个 | `search_resources` + `activate_tools` | 无 |
| 默认最多加载 5 个 | `max_active_domain_tools`（20，可调） | 数量不同，可配置 |
| 后续轮次保留已加载工具 | `_activated` 常驻本轮 | 无 |
| **上下文里保留工具「摘要」** | **没有**（模型看不到工具清单，只能盲搜） | **① 缺** |
| `defer_loading` 不破坏 prompt cache | 无此概念 | 可选优化 |

---

## 三、两个真实差距

### 差距 ①：缺 Layer 1 —— 模型不知道"有什么可搜"

现在模型要发现工具，必须**先盲发一次** `search_resources(query)`。如果它连"项目里有个 `screen_candidates`"都不知道，就不会去搜。

Anthropic 的做法是：**工具目录（name + description + 参数名）常驻**，schema 按需。我们目前只常驻了 `_core_names`，按需层对模型完全不可见。

### 差距 ②：plan 的域预选与搜索并存（两套机制）

`plan_prerun` 用规则路由 + LLM 规划决定"激活哪些域工具"，而 `search_resources` 又能自己激活——两条路同时存在，行为不可预测，也是之前"plan 不选技能"类问题的根源之一。

---

## 四、具体代码实现

### 4.1 补 Layer 1：按需工具「名称 + 一句话描述」常驻

**落点**：`app/agent/qd_tool_face.py`（ToolFaceService 内新增一个方法）

```python
def tool_directory_summary(self, *, max_desc: int = 60, max_tools: int = 80) -> str:
    """Layer 1（对齐 Anthropic Tool Search 的工具目录）：按需层工具的
    「名称 + 一句话描述」常驻摘要，**不含参数 schema**。

    【为什么需要】现网模型要发现工具，必须先盲发一次 search_resources；
    若它根本不知道有 screen_candidates，就不会去搜。把目录摘要常驻，
    模型才能"看见 → 判断 → 按需激活"。

    【体积】按需层默认数十个工具 × (名字 + ≤60 字描述)
          ≈ 3~5k 字符（约 1.5~2.5k token），远小于全量 schema（5.5w+）。

    【不做什么】不拼参数 schema（那是 Layer 2，激活时由 _defs_by_name 取），
               否则等于把全量定义又塞回上下文。
    """
    defs = getattr(self._host, "_defs_by_name", {}) or {}
    names = list(getattr(self._host, "_on_demand_names", []) or [])[:max_tools]
    lines = []
    for name in names:
        fn = (defs.get(name) or {}).get("function") or {}
        desc = str(fn.get("description") or "").strip().replace("\n", " ")
        lines.append(f"- {name}（{desc[:max_desc]}）" if desc else f"- {name}")
    if not lines:
        return ""
    return (
        "[可按需调用的工具] 下面只是目录；**未激活前不占上下文**。"
        "需要时用 `search_resources(query)` 检索并自动激活，"
        "或 `activate_tools(names=[...])` 直接激活，之后正常调用。\n"
        + "\n".join(lines)
    )
```

**挂载点**：`qd_tool_face.py::get_model_query_kwargs`（或 agent 拼 system 的位置），
把返回值 append 到提示 parts：

```python
# get_model_query_kwargs 内，原有 parts 组装后：
_directory = self.tool_directory_summary()
if _directory:
    parts.append(_directory)
```

> 若担心体积：可用 `QD_TOOL_DIRECTORY_MAX`（默认 80）控制条数，
> 超出部分只提示"还有 N 个工具，用 search_resources 检索"。

### 4.2 退役 plan 的域/工具预选（开关化，可回退）

**落点**：`app/agent/qd_plan.py::plan_prerun`（约 243–363 行）与 LLM 段（约 584–639 行）

```python
# plan_prerun 开头，新增早退分支
import os as _os

if _os.getenv("QD_PLAN_TOOLPRESELECT", "1") == "0":
    # 工具预选交给模型（search_resources / activate_tools）。
    # plan 只保留"技能提示"所需的最小信息：不写域、不激活工具、不产 plan_text。
    # 这样 g=True（skill 为空）→ 走已有的 rank-only + 技能描述提示路径。
    return {"skill": "", "run_message": task if isinstance(task, str) else ""}
```

**同时在 `_run_external_plan` 的 LLM 调用处**（约 584–639）用同一开关包住：

```python
if _os.getenv("QD_PLAN_TOOLPRESELECT", "1") != "0":
    report = model.query(build_plan_messages(...))   # 原规划器调用
else:
    report = {}                                       # 不调 LLM，不产 plan_text
```

**为什么这样改是安全的**：

- `skill=""` → `qd_service.py:1705` 的 `g=True` → 自动落到今天已上线的
  「技能名单 + description 提示 + `read_skill` 按需」路径；
- 域不再写 → 工具面按「核心层 + 模型搜索激活」工作，走的是 `search_resources` 既有通路；
- 全程只加开关，**零删除**，`QD_PLAN_TOOLPRESELECT=1` 即完全回退。

### 4.3 验收代码（只读探针，放 tmp/）

```python
# tmp/check_tool_directory.py —— 验证 Layer 1 与激活链路
from app.agent.qd_tool_face import ToolFaceService

def check(host):
    svc = ToolFaceService(host)
    txt = svc.tool_directory_summary()
    assert txt, "Layer1 摘要为空"
    est_tokens = len(txt) // 1.6
    print(f"目录摘要 {len(txt)} 字符 ≈ {est_tokens:.0f} token，工具数={txt.count(chr(10)+'- ')}")
    assert est_tokens < 3000, "摘要超预算，需调 max_tools/max_desc"
    # 激活链路
    r = svc.activate_tools([host._on_demand_names[0]], source="named")
    assert r.get("activated") or r.get("already"), r
    print("激活链路 OK:", r)
```

---

## 五、分阶段实施与回退

| 阶段 | 动作 | 回退方式 | 验收 |
|---|---|---|---|
| **P1** | 加 `tool_directory_summary()` 并挂到提示 | 删 append 一行 | 摘要 token < 3k；模型日志出现 `search_resources` 调用 |
| **P2** | `QD_PLAN_TOOLPRESELECT=0` 旁路 plan 预选 | 置 1 | 工具激活覆盖率不降；答案结构正常 |
| **P3** | 观察 1 周后，删除 plan 的域/LLM 段与 `plan_text` 注入 | git 历史 | 回归测试 + 端到端 |

---

## 六、风险

| 风险 | 表现 | 对策 |
|---|---|---|
| 摘要占 token | Prompt 变大 | `max_tools=80` / `max_desc=60`；超限只提示条数 |
| 模型不主动搜 | 明明有工具却不用 | 摘要首句写死"需要时用 search_resources"；关键场景仍可用 `force_tools` 预激活 |
| 激活后遗忘 | 压缩后工具丢失 | 与 Anthropic 一致：压缩后重新搜索；`_activated` 需在压缩时重建 |
| 与技能提示重复占位 | 两段目录 | 技能与工具分两段，各自独立（技能已有 name+description 常驻） |
| 域信息丢失 | 某些按域才注册的工具搜不到 | 保留 `routing.hit_domains` 作为"默认激活集"提示，不强制 |

---

## 六点五、卡片兼容性（2026-12-24 修正，重要）

**上一版「连域都不用分」的结论是错的，此处更正。**

### 卡片链路的实际结构（只读排查结论）

| 事实 | 位置 |
|---|---|
| 卡片按 `ctx["domains"]` 匹配，域不匹配即跳过 | `cards/runtime.py:157-215` |
| `pre_plan` 在工具预选**之前**派发 | `qd_agent.py:1463-1512` |
| 故 `pre_plan` 卡片读不到本轮 plan 结果，只能读 `_qd_run_domains` | 同上 |
| `_qd_run_domains` 由 **`route_domains()` 规则路由**写入（非 LLM 规划器） | `qd_plan.py:322-363` |
| 卡片 hook 经统一 `HookRegistry` 注册；`_card_emit()` 注入 `domains` | `cards/runtime.py:80-95`、`qd_agent.py:528-550` |

### 结论

1. **退役 LLM 规划器不影响卡片**：卡片依赖的域来自规则路由，且 `pre_plan` 早于规划器。
2. **域不可删**：删域会让所有按域卡片静默失效。`route_domains()` 必须保留，
   它同时承担「卡片装配依据」与「工具默认激活集」两个职责。
3. **修正后的改造边界**：
   - ✅ 可动：工具面加载方式（core + 按需 + 模型搜索激活）；
   - ✅ 可动：LLM 规划段（`_run_external_plan` 的 `model.query`）；
   - ❌ 不可动：`routing.hit_domains()` / `_qd_run_domains` / 卡片 `domains` 契约。

### 前置缺口：卡片有效性目前无法验证

只读排查**未找到**与 `cards/` 对应的测试用例，也没有 trace 标记能证明某张卡片本轮命中。
→ **在 P2（关规划段）之前，必须先补**：`_card_emit()` 里记录 `card_id / hook / matched|skipped(reason)`，
写入 trace，使「卡片是否生效」可观测、可回归。

---

## 七、明确不做

- 不引入人工批准门（Claude/Codex 的 plan mode）——本项目无头服务，没人按 Shift+Tab。
- 不重写 `search_resources`（已实现且带自动激活纪律）。
- 不删除 `skill_events` 事件链（可复测基础）。
- 不动 skills/tools 的拔插结构。

---

## 八、一页流程图

```
启动
 ├─ _sync_tool_tiers()          → _core_names(常驻) / _on_demand_names(按需)
 ├─ tool_directory_summary()    → Layer1：名称+一句话描述 常驻（新增）
 └─ 技能 name+description 常驻   （已有）

模型回合
 ├─ 看 Layer1 目录 + 技能描述
 ├─ 判断需要某工具 → search_resources(query) ──→ 自动激活 → schema 入上下文
 ├─ 判断需要技能正文 → read_skill(name)        → 正文入上下文
 └─ 直接调用工具

（plan 域预选：QD_PLAN_TOOLPRESELECT=0 时旁路）
```

---

## 九、并行清理：`qd_agent_weights` 的 tool 层已退役（2026-12-24）

> 用户裁定原文："删除 工具权重 + 惩罚问责闭环"就是 `qd_agent_weights` 的 tool 层。这个 tool 层退役吧。
> 与上文的 P1/P2/P3 无依赖关系，是独立清理，已在本轮落地。

### 为什么退役

| 证据 | 结论 |
|---|---|
| `tools/_provider.py` 注释实锤：`qd_agent_weights(layer='tool')` 旧工具名行 = 0 | 该层从未积累过样本 |
| `get_tool_weights()` 的唯一消费者是 `skill_brewer` 的低权重工具提示段 | 读到恒空集 ⇒ 提示段永远"（暂无低权重工具）"，纯占位 |
| `query_low_weight_tools()` 注释自证死代码（仅定义 + `chain/__init__` 导出） | 无生产调用方 |
| `AGENT_DESIGN_v4.md` O-2 已裁定 `sample_count` 全 0、链路"跑了但没产出可用信息" | 与本次退役一致 |

### 改动清单（全部在 `app/agent` 内）

| 文件 | 改动 |
|---|---|
| `chain/store.py` | 删 `get_tool_weights()`、删死代码 `query_low_weight_tools()`；模块 docstring 记退役 |
| `chain/__init__.py` | 去掉上述两项导出 |
| `chain/evaluator.py` | 删 ①c「工具目录同步 → INSERT/DELETE tool 行」与 ⑥「按工具 correct 率写 tool 层」；`stats` 去掉 `tool_*` 三个键；docstring/日志/savepoint 注释同步 |
| `chain/weight_hints.py` | 快照层列表去掉 `tool`（现为 skill/chain/domain/domain_calib 四层）；`hint_text` 删「低权重工具」段 |
| `chain/skill_brewer.py` + `prompts/skill_brew.txt` | 删除 `get_tool_weights` 读取与 `{low_weight_tools}` 模板槽（只保留签名清单上下文） |
| `scripts/qd_smoke.py` | 低权重判定用例改用仍存活的 `chain` 层，并断言快照含四层 |
| `tools/_base.py`、`tools/_provider.py`、`plan/plan_io.py`、`qd_service.py` | 注释口径同步（不再声称 evaluator 会写/清 tool 层） |

### 刻意没动

- **`migrations/` 的 DDL 未改**：`qd_agent_weights_tool_layer.sql` 与 `chain_evaluation.sql` 里的
  `idx_agent_weights_tool` 索引保留。该层 0 行，索引无成本；删索引属破坏性 DDL，留给统一清理阶段。
- **`tests/` 只删一行桩**：`test_v41_skill_brewer_gates_20261019.py` 里
  `monkeypatch.setattr(st, "get_tool_weights", lambda: {})` 随函数删除而失效，按用户授权删除该行；
  其余断言（`test_v45` 的 "weight_hints 保留"、`test_closure_loop`/`test_passive_loop` 的 `hint_text`）
  均按行为断言，未受影响。

### 验证

- `python -m py_compile` 全绿（store / evaluator / skill_brewer / weight_hints / chain.__init__ /
  qd_smoke / tools/_base / tools/_provider / plan_io）。
- 定向 `pytest`：`test_v41_* / test_v45_* / test_closure_loop / test_passive_loop /
  test_v9_factor_weight_keys / test_v6_tools_base_split` = **67 passed**。
- 全量 `pytest -k "weight or evaluator or chain"` 的 20 个 collection error 与本改动无关
  （环境缺 `apscheduler`，`app/tasks/__init__.py` 导入即失败）。

### 行为影响

零。该层 0 行 ⇒ 旧读侧返回空字典、旧提示段恒为空占位；删除后行为逐字一致，
同时省掉盘后评估的两段 UPSERT/DELETE SQL 与一次工具目录扫描。

---

## 十、实施记录（2026-12-24，P0/P1/P2 已落地）

| 阶段 | 状态 | 落点 |
|---|---|---|
| **P0 卡片可观测**（P2 前置） | ✅ 已实施 | `cards/runtime.py::_note()`：每 run 每 `(hook, card_id, event)` 留一条 trace（`card_hit` 带 effective/effects，`card_skip` 带 reason=`disabled` / `domain_mismatch:<doms>`），去重集合随 `begin_turn`/`end_turn` 生命周期回收；失败 fail-open |
| **P1 Layer 1 目录** | ✅ 已实施 | `qd_tool_face.tool_directory_summary()`（名 + 一句话描述，无 schema）；挂在 **`_tool_map_text()` 末尾**（随既有 `[工具地图]` 进本轮 task 尾部，走 prompt-cache 友好的通道），未另起一段 |
| **P2 预选开关** | ✅ 已实施（**默认 0 = Claude 路线生效**，置 1 回退） | `qd_plan._tool_preselect_off()`；`plan_prerun` 早退（**先跑 `route_domains()` 并写 `_qd_run_domains`**，再跳过预选 LLM）+ `_run_external_plan` 顶部双重保险 |
| **P3 删除 plan 域/LLM 段** | ⏳ 未做（文档原定"观察 1 周后"） | 观察期后再裁 |

### 与方案的偏差（有意为之）

1. **目录挂载点**：方案写"append 到 `get_model_query_kwargs` 的提示 parts"，实际该函数只返回
   `{"tools", "tool_choice"}`，提示面在 `_dynamic_context_text()` → `_tool_map_text()`。
   故挂进 `[工具地图]` 末尾——同一份 per-turn 上下文，且避免两段目录各印一遍工具名。
2. **大域名单**：`_tool_map_text` 里原本"例：前 6 个"的分支改为"完整名单见下方[工具目录]"，
   名字只印一次（省 token，且与 Layer 1 同源）。
3. **P2 早退位置**：方案的早退在 `plan_prerun` 最开头；实际必须放在 `route_domains()` **之后**，
   否则 `_qd_run_domains` 为空 → 按域卡片全部静默跳过（§6.5 已写明域不可删）。
4. **`available_tools` 形参**：`weight_hints.hint_text` 的同名形参保留（tool 层退役，§九），
   本方案未改其签名，避免连带改 `tests/`。
5. **默认值翻转**（用户 2026-12-24 裁定「差异尽量向 Claude 靠齐」）：方案原文默认 `1`（旧路径不变），
   实际落地 **默认 `0`**（Claude 路线立即生效），回退改 `QD_PLAN_TOOLPRESELECT=1`。
   连带影响：4 个专测预选机制的用例显式 `setenv("QD_PLAN_TOOLPRESELECT", "1")`——
   `test_v17l::test_no_hint_query_still_calls_llm`、`test_v43::test_report_records_shadow_fields`、
   `test_domain_router::{test_plan_prerun_route_degraded_prefetches_reference,
   test_plan_prerun_plan_bad_replans_with_reference}`（机制仍在，只是不再默认走）。

### 验收口径

- 单测：`test_v17*` + `test_v43*` + `test_domain_router_20261219` + `test_v6_qd_agent_split` +
  `test_v6_tools_base_split` = **208 passed**；余 2 个失败是环境缺 `lxml`（`test_v17f` 财务取数），与本改动无关。
- `qd_smoke` test_17 新增三条 Layer 1 检查：目录非空且含按需工具名、**token 预算 < 3000**、
  目录确实进 `_tool_map_text()`。
- 实测量级（合成 95 工具）：默认 80 条 × ≤60 字 ≈ 4.5k 字符 ≈ 2.8k token；真实按需层
  ≈ 35–45 个工具 ⇒ ≈ 1.5k token，余量充足。
- P2 回滚：`QD_PLAN_TOOLPRESELECT=1`（默认）即完全回到预选路径，无代码删除。
  （**2026-12-24 用户裁定：默认改为 0 = Claude 路线生效**，回退置 1。）

### 实跑验证（虚拟环境 `D:\QuantDinger\.venv` + 真 LLM cli.py）

- 环境：`.venv\Scripts\python.exe`（Py 3.12.10，`lxml`/`apscheduler` 均已装）。
- 探针：`tmp/check_tool_directory.py`（只读，用 `ScriptedModel` 不烧真 token）⇒ **ALL PASS**：
  Layer1 3016 字符 ≈1885 token / 39 个按需工具 / 已并入 `[工具地图]` / 激活链路通 /
  `QD_PLAN_TOOLPRESELECT` 默认生效（`reason=模型自选工具`，`skill` 与 `plan_text` 为空，
  `domains=['code','finance']` 仍由路由产出，`preselect_calls=0`）。
- 真 LLM：`python -m app.agent.cli "…[工具目录] finance 前 5 个工具名…"` ⇒ 模型准确念出
  `agent_backtest_strategy / agent_backtest_svc / backtest / stock_daily_analysis / resolve_stock`
  并说明两个入口（`search_resources` / `activate_tools`），证明目录真实进了上下文。
- 真取数：`python -m app.agent.cli "600519 最近3个交易日的收盘价"` ⇒ 预选关闭下模型**自己**
  激活并调用 `get_kline`，给出 12-22/23/24 三根收盘（1526.75 最新），链路端到端可用。

### 实跑暴露并修掉的两个真 bug（探针价值）

1. **工具地图一直是空串**（严重）：`_deferred_group_desc` 写的是 `self._host._DEFERRED_DOMAIN_HINTS`，
   但该表是 `ToolFaceService` 自己的类属性（拆服务时搬走）⇒ 任何不在 `DOMAIN_LABELS` 里的组
   （common/kernel/other）都 `AttributeError`，被 `_tool_map_text` 的 fail-open 吞成 `""`
   ⇒ 模型整轮看不到分层与目录，且**无任何报警**。修法：改用 `self._DEFERRED_DOMAIN_HINTS`
   并给 `getattr` 兜底；同时 except 分支补 `logger.debug(exc_info=True)`，让下次能看见。
2. **卡片留痕 TypeError**：`trace.emit(event, **payload)` 的第一个位置参数名就叫 `event`，
   而 `_note` 又把 `event` 塞进 kwargs ⇒ `got multiple values for argument 'event'`，被
   fail-soft 吞掉（P0 留痕等于没落盘）。修法：payload 不再重复 `event` 键。
3. 回归：`qd_smoke` test_17 新增「工具地图非空」检查（这条事故此前无任何用例覆盖）。

### 工具组件全量体检（`tmp/check_tool_components.py`，FAIL=0 / WARN=1）

| 维度 | 结果 |
|---|---|
| A 导入完整性 | 工具模块导入失败登记表 = 空；注册函数 50 个 |
| B 注册表 ↔ 定义快照 | 51 条注册全部有定义、JSON 可序列化、name 与键一致、description 非空 |
| C 分区完整性 | core=11 / on_demand=39 / disabled=0 / **unavailable=['web_search']**，四态覆盖全部且无重叠 |
| D 域归属（约束16） | 全部 50 个函数工具的 `domain` 与文件位置一致（根=common / 子目录=域名） |
| E 参数 schema | 全部 `type=object`、`properties` 字典、`required ⊆ properties` |
| F 可用性探测 | `web_search` 不可用（ANYSEARCH/DEEPSEEK/BOCHA KEY 缺失、SEARXNG 未配置）——环境项，非代码缺陷 |
| G 执行正确性 | `list_resources` / `search_resources("kline")` / `python_calc` / `regex_test` / **`get_kline` 真取数**（600519 三根日线，12-22 收 1530.0）全部正确 |
| H 卡片留痕 | `_note` 可落盘、按 run 去重（验证当日 TypeError 已修） |

遗留告警（未改，属检查器与提示词规则的口径冲突）：启动日志
`[QDSkills] P6 依赖合同告警 market-screener: 正文引用了未声明的注册工具: ['read_skill']` ——
`skill_brew.txt` 明确要求元工具**不要**写进 `metadata.tools`，而 `lint_body_tool_refs` 又把
正文里的 `read_skill` 当"未声明工具"告警。属噪声级，修法应在 lint 侧豁免元工具
（`skill_state.skill_registry.meta_tools()` 的默认集不含 `read_skill`，扩它会影响
`test_v6_d11_whitelist_knobs` 的默认集断言），故本轮不动。