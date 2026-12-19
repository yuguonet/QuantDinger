# -*- coding: utf-8 -*-
"""预选管线的防降智测试（2026-10-13 P9）。

背景：`app/agent/plan/tool_plan.py` 是全仓**补丁痕迹密度最高**的模块
（21 处/830 行），是多版改版的典型沉积。整理它最大的风险不是写错，而是
**悄悄改了输出却不自知**——lint 多裁一个、补位少补一个，线上表现为"某类
问题工具面变窄"，极难归因。

故本测试的第一道防线是**基线逐键对拍**（`tests/fixtures/p9_tool_preselect_baseline.json`，
改造前采集），判据是精确相等而非容差：返回值里有中文告警文案进 trace 供人肉
归因，容差守不住"文案被改掉"。

第二道防线是**结构判据**：预选管线必须住在 `app/agent/plan/`（不是
`tools/` 自发现目录），且公开函数一个都不许进注册表。
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from tests._p9_planner_baseline import collect, diff, load_baseline  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PRESELECT_DIR = ROOT / "app" / "agent" / "plan"
TOOLS_DIR = ROOT / "app" / "agent" / "tools"

# 本次**有意**的行为变化（其余一律必须与基线逐键相等）
# ① 迁移：三个模块移出 tools/ 扫描目录 ⇒ `_NOT_TOOLS` 名单整体作废
# ② 补齐 parse_tool_names 容错链最后一环：结构化 JSON 无工具字段时回退逐字扫描
# ③ 【2026-10-14 G2】lint R4 **中间分支**（remain<MIN_FACE 但未达 R4b 门槛）补留痕：
#    原先不裁、不记、不告警 ⇒ trace 里 `pruned: []` 被读成"没发现零相关"，
#    实际是"发现了但决策被丢弃"。现补一条 warning（**行为仍是不裁**）。
#    ⚠ 基线连 `dirty` 一起变：保护名单场景原先 warnings 为空 ⇒ dirty=False，
#      现在多了留痕 ⇒ dirty=True。两者同源，一并登记。
EXPECTED_CHANGES = {
    "module",                                   # 新增探针：模块全名（迁移本身）
    "not_tools",                                # 名单作废 → 空
    "parse_tool_names.dict_names_in_goal",       # 容错链补齐 → 召回工具名
    "parse_plan.dict_names_in_goal.tools",      # 同上
    "lint.normal.trace.warnings",               # G2 留痕：多一条 R4 中间分支告警
    "lint.protected.trace.warnings",            # 同上（保护名单场景原先为空）
    "lint.protected.dirty",                     # 同源：warnings 非空 ⇒ dirty False→True
    # ④ 【2026-10-16 补登记】`check_domain_dict` 收录的可用工具名单发生变换：
    #    finance 域内工具合并（`run_backtest`→`agent_backtest_strategy`、
    #    `build_keyword_from_filters`→`agent_backtest_svc`、`daily` 摘除等）后
    #    基线未同步。核对方式：同一采集面在本轮改动前后对拍，落差条数恒为 8，
    #   仅此键未登记 ⇒ 与工具面改造（T1/T2/T4）无关，属前序工具合并的滞后项。
    "check_domain_dict",
    # ⑤ 【2026-10-17 P1-b】能力层目录**组面折叠**（`build_catalog_grouped`
    #    能力层段：40 行全列 ⇒ "capability（N 个）…例：代表6个+检索指针"）。
    #    动机：O2 残留（能力层 O(N)，300 工具爆掉）；P14 不变量保住：代表名
    #    仍可见 + list_tools(domain='capability') 指针可行动；env
    #    `QD_PRESELECT_CAP_FOLD=0` 回退全列（守卫 tests/test_v17i_*）。
    #    `catalog_grouped_kept`（合法点名集）**不变**——只缩呈现不缩合法集。
    "catalog_grouped",
    # ⑥ 【2026-10-20 提示词精简】preselect system 去掉诱导长推理的措辞：
    #    原「先想清楚这个任务要交付什么信息，再据此声明最小工具面」→
    #    现「直接声明最小工具面，不要展开推理」。动机：该措辞主动诱导长 CoT，
    #    实测预选单轮输出 544~3360 token（6 倍方差）、耗时 20.87~99.52s，
    #    隐藏推理占输出绝大多数。实质约束（最小工具面 / 关键链路不能断 /
    #    工具名逐字来自候选目录 / 已常驻无需再选）**一条未删**，只删引导展开
    #    推理的那半句。
    #    system 是 messages[0] ⇒ **所有含 system 的消息采集场景**都随之变化
    #    （8 个 _QUERIES 场景 + messages_no_hist 无历史分支，共 10 键）。
    #    故用**前缀豁免**而非逐个键登记（逐个登记不可维护：新增 _QUERIES
    #    场景就要回来补一条）。前缀口径不会误豁免真实的未登记变更——
    #    `messages` / `messages_no_hist` 这两个顶层键的**唯一**内容就是
    #    preselect 消息，不含 catalog / lint / parse_* 等其它采集面。
    # ⑦ 【2026-10-23 附录 AQ】schedule 域新建：5 个定时/告警工具从 common
    #    （必注入层）移入 tools/schedule/ 子目录走按需预选（用户裁定：窄场景
    #    工具不该每轮白占 ~3.8k 字符 schema）。`_PREFERRED`（域→首选工具）
    #    因此多出 `schedule: create_cron_job` 一条，其余键不变（工具总量 58
    #    不变、只换域）。必注入 schema 7,349→3,535 由设计机检 B8 对账。
    "preferred.schedule",
    # ⑧ 【2026-11-28 P5】plan 增 `domains` 声明域（解耦方案 §3.2：语义召回归
    #   那一次预选 LLM 调用）。parse_plan 返回字典因此**每条**采集都多一个
    #   `domains` 键（9 条 _RAW 场景逐键登记）；幻觉域名在 parse_plan 里按
    #   域注册表过滤，未解析场景为空数组。提示词（messages.*）已被 ⑥ 前缀
    #   豁免覆盖。lint/fallback/detect_domains 的融合入口均为默认参数，
    #   旧调用形态（不传 plan）输出逐字不变。
    "parse_plan.json_plan.domains",
    "parse_plan.fenced.domains",
    "parse_plan.bare_array.domains",
    "parse_plan.dict_no_tools.domains",
    "parse_plan.dict_alt_key.domains",
    "parse_plan.garbage.domains",
    "parse_plan.hallucinated.domains",
    "parse_plan.dict_names_in_goal.domains",
    "parse_plan.explicit_empty_tools.domains",
    # ⑨ 【2026-12-05 闸门退役】域特征闸门（has_domain_hint/_DEFAULT_HINTS 词表）
    #   整体退役（用户裁定：简洁性优先，宁可每问多付一次预选 LLM）。基线采集面
    #   里 `has_hint` 键（问句→词面命中 bool）随之消失——它是闸门专属观测，无
    #   存活消费方。管线其余采集面零变化（闸门在纯函数层之外，见 domain_state
    #   四的退役登记）。
    "has_hint",
    # ⑩ 【2026-12-15 P0-1】task_plan.yaml bash 规则重复段合并（一遍替代两遍）
    #    preselect system 模板随之简化；语义不变（bash 必须列入工具清单仍一字保留）。
    "messages_with_skills[0].content",
    # ⑭ 【2026-12-19 外部 plan 精简】G 改为事实底稿+高层执行阶段，user 示例同步更新；
    #    仅登记带技能目录的 user 消息，不刷新或放宽其它基线。
    "messages_with_skills[1].content",
    # ⑪ 工具改名滞后项：agent_backtest → agent_backtest_strategy（同 ④
    #    check_domain_dict 口径，finance 域内工具合并的基线未同步项）。
    "preferred.finance",
    # ⑫ 【2026-12-17 P1-1 对账】parse_plan 恢复 **JSON 形态容错**：模型无视
    #    markdown 模板、直接回裸数组 / plan JSON（旧契约）时，反引号扫描捞不到
    #    名字 ⇒ 白丢一次召回（smoke test_21 实测）。改为 body 形如 JSON 时回退
    #    `parse_tool_names`（整体 JSON → 首个 [...]/{...}，名字仍按注册表过滤；
    #    markdown 正文保持严格反引号口径，不在散文里乱捞）。
    #    受影响采集面 = 以下 _RAW 场景的 `.tools`（基线记的是旧行为空表）。
    "parse_plan.bare_array.tools",
    "parse_plan.dict_alt_key.tools",
    "parse_plan.fenced.tools",
    "parse_plan.hallucinated.tools",
    "parse_plan.json_plan.tools",
    # ⑬ 【2026-12-18 code 域落卡】`DATA_DOMAIN_TOOLS` 新增 `code` 域：编码 BaseTool
    #    （bash/write/edit/glob/grep）由装配层按类 `.domain` 补进域表，供组展开 /
    #    域兜底 / 组描述三通道使用（删 `coding` 私有组的前提）。
    #    `_PREFERRED`（域→首选工具）因此多出 `code: bash` 一条——其余键不变。
    "preferred.code",
}

# 前缀豁免（见 ⑥）：preselect system 变更波及的所有消息场景键。
EXPECTED_PREFIXES = ("messages.", "messages_no_hist")


def _is_expected_change(key: str) -> bool:
    """键是否属登记在案的变更（精确集合 ∪ 前缀豁免，见 ⑥）。"""
    return key in EXPECTED_CHANGES or key.startswith(EXPECTED_PREFIXES)


def test_baseline_parity_except_expected():
    """改造前后逐键对拍：除登记在案的 12 处有意变更，其余必须一字不差。"""
    bad = [d for d in diff(collect(), load_baseline())
           if not _is_expected_change(d.split(":")[0].strip())]
    assert not bad, "预选管线输出发生未登记的变化：\n  " + "\n  ".join(bad[:30])


def test_parse_falls_back_to_name_scan_when_no_tools_field():
    """结构化 JSON 里**没有**工具字段时，必须回退"目录逐字扫描"。

    旧实现只在这一分支（parsed 既非 list 也非 dict）才扫描；模型把工具名写进
    goal/deliverables 却省略 tools 字段时直接返回空 ⇒ 白丢一次召回。
    """
    from app.agent.plan import parse_tool_names

    names = ["get_realtime_quote", "_technical_analysis", "get_fund_flow"]
    raw = '{"goal":"用 get_realtime_quote 查现价和走势","deliverables":["现价"]}'
    assert parse_tool_names(raw, names, 5) == ["get_realtime_quote"]


def test_parse_respects_explicit_empty_tools():
    """模型**显式**声明 `"tools": []` 时必须尊重，不得从正文捞名字硬塞。

    这条是上一条的边界：宁可不补，不自作主张（预选设计红线 6"误杀比漏杀烦人"
    的另一面 —— 也不能反过来硬塞）。
    """
    from app.agent.plan import parse_tool_names

    names = ["get_realtime_quote", "_technical_analysis"]
    raw = '{"goal":"纯聊天，提到 get_realtime_quote 但不需要","tools":[]}'
    assert parse_tool_names(raw, names, 5) == []


def test_task_plan_g_uses_fact_scratchpad_and_high_level_phases():
    """G 只规划事实与高层阶段，不再向执行器预写参数、命令和逐步手册。"""
    from app.agent.plan.plan_io import PLAN_PROMPT, PLAN_SYSTEM

    g_block = PLAN_SYSTEM.split("【模式 G 输出格式】", 1)[1]
    for heading in ("## 已知事实", "## 待核事实", "## 待推导", "## 执行阶段"):
        assert heading in g_block
    assert "高层阶段目标" in g_block
    assert "## 执行流程" not in g_block
    assert "printf" not in g_block
    assert "heredoc" not in g_block
    assert "若历史含上一轮结论或未覆盖项" in PLAN_PROMPT


def test_parse_plan_strips_fact_scratchpad_from_executor_text():
    """事实底稿参与规划，但执行器只收目标、交付物、工具清单和高层阶段。"""
    from app.agent.plan import parse_plan

    raw = """## 使用场景
适用——单只股票行情诊断；不适用——收益承诺。
## 已知事实
- 用户指定 600519。
## 待核事实
- 最新价与近期走势。
## 待推导
- 趋势与主要风险。
## 交付物
- 含现价、趋势与风险的诊断报告。
## 工具清单
`get_realtime_quote`
## 执行阶段
1. 核验行情事实。
2. 归纳趋势与风险。
## 规划元信息
- 领域：finance
- 任务类型：数据
- 引用技能：无
"""
    out = parse_plan(raw, ["get_realtime_quote"], 5)
    assert out["plan_mode"] == "G"
    assert out["tools"] == ["get_realtime_quote"]
    assert out["deliverables"] == ["含现价、趋势与风险的诊断报告。"]
    assert out["task_mode"] == "数据"
    assert "适用——单只股票行情诊断" in out["goal"]
    for scratch in ("已知事实", "待核事实", "待推导", "用户指定 600519"):
        assert scratch not in out["plan_text"]
    assert "## 执行阶段" in out["plan_text"]
    assert "## 交付物" in out["plan_text"]


def test_pipeline_modules_outside_scan_dir():
    """预选管线必须在 `app/agent/plan/`，**不在** `tools/` 自发现目录下。

    ★ 这是 P9 的根治点：此前它们住在 tools/ 下，靠 `_NOT_TOOLS` 名单"声明自己
    不该被注册"。名单要手工同步，忘了是**静默**的 —— `preselect_stats` 只登记了
    2 个名字，于是 `reset` / `report` 等 5 个计数器函数实际一直是模型可调工具
    （等于把"清空观测计数器"开放给模型）。移出扫描目录 ⇒ 这洞不存在。
    """
    from app.agent.tools._base import ToolProvider

    registered = set(ToolProvider.get_or_build().get_tool_names())
    for mod_name in ("tool_plan", "domain_state", "tool_index",
                        "plan_io", "catalog", "plan_cooc", "plan_stats"):
        assert (PRESELECT_DIR / f"{mod_name}.py").is_file(), f"{mod_name} 不在 plan 包"
        assert not (TOOLS_DIR / f"{mod_name}.py").exists(), f"{mod_name} 仍在 tools/ 下"
        mod = __import__(f"app.agent.plan.{mod_name}", fromlist=["x"])
        assert mod.__name__ == f"app.agent.plan.{mod_name}"
        pub = {n for n, o in vars(mod).items()
               if inspect.isfunction(o) and getattr(o, "__module__", "") == mod.__name__
               and not n.startswith("_")}
        assert pub, f"{mod_name} 没扫到公开函数"
        assert not (registered & pub), \
            f"{mod_name} 的公开函数被注册成了工具：{sorted(registered & pub)}"


def test_no_dangling_relative_import_in_package():
    """`preselect/` 包内不得有**指向不存在模块**的相对导入。

    ★ 2026-10-13 真实断裂（P9 搬迁遗漏）
      `preselect_cooc.py` 里那句 `from .base import ToolProvider` 是从 `tools/`
      搬出来时**没跟着改**的残留 —— plan 包里根本没有 base.py。
      ImportError 被外层 `except Exception` 吞掉 ⇒ common 域与元工具永远进不了
      core 集合 ⇒ 召回统计口径偏大（注释写着"拼不齐就当空集 = 不剔除"）。
      **不报错、不崩、测试全绿**，只有对拍/静态扫描能抓。

    level 语义：level=1 是当前包，每 +1 上移一层。故目标目录 = 文件所在目录
    上移 (level-1) 层。
    """
    broken: list[str] = []
    for f in sorted(PRESELECT_DIR.glob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            base = f.parent
            for _ in range(node.level - 1):
                base = base.parent
            target = base if not node.module else base.joinpath(*node.module.split("."))
            if (target.with_suffix(".py")).is_file() or (target / "__init__.py").is_file():
                continue
            broken.append(f"{f.name}:{node.lineno} → {'.' * node.level}{node.module or ''}")

    assert not broken, (
        "preselect 包里有指向不存在模块的相对导入（ImportError 会被 except 吞掉 "
        "⇒ 口径静默失真）：\n  " + "\n  ".join(broken))


def test_no_not_tools_declaration_left():
    """三个模块都不该再**赋值** `_NOT_TOOLS`（不被扫描 ⇒ 名单是死代码）。

    只看 AST 赋值而不是字符串：注释里解释"为什么不再需要名单"是必要的，
    那正是防止后人把手写名单加回来的说明。
    """
    for mod_name in ("tool_plan", "domain_state", "tool_index",
                        "plan_io", "catalog", "plan_cooc", "plan_stats"):
        tree = ast.parse((PRESELECT_DIR / f"{mod_name}.py").read_text(encoding="utf-8-sig"))
        declared = [n for n in ast.walk(tree)
                    if isinstance(n, (ast.Assign, ast.AnnAssign))
                    and any(getattr(t, "id", None) == "_NOT_TOOLS"
                            for t in (n.targets if isinstance(n, ast.Assign) else [n.target]))]
        assert not declared, f"{mod_name} 仍声明 _NOT_TOOLS（已不被扫描，是死代码）"


def test_index_cache_validates_identity_not_just_id():
    """索引缓存必须校验**对象身份**，不能只认 `id()`。

    `id()` 是内存地址：旧 defs 被回收后，新 defs 完全可能拿到同一地址 ⇒ 命中
    上一份工具面的索引。症状极隐蔽 —— 新激活的工具不在索引里 ⇒ lint 判它"零
    相关" ⇒ 被裁掉。

    ★ 为什么用"预置幽灵条目"而不是真的制造 id 复用：后者依赖 CPython 的
    内存分配时机，时灵时不灵（变异检验里会出现"改了却没红"的假阴性）。
    预置一条「id 相同但对象不同」的缓存条目，把场景**确定地**构造出来。
    """
    from app.agent.plan import tool_plan as T

    def _defs(name: str) -> dict:
        return {name: {"function": {"name": name, "description": "唯一工具 " + name,
                                    "parameters": {"properties": {}}}}}

    # 同一对象 ⇒ 命中缓存（不重复建索引）
    stable = _defs("stable_tool")
    assert T.get_tool_index(stable) is T.get_tool_index(stable)

    target = _defs("beta_tool")
    ghost = _defs("alpha_tool")            # 活着的"旧工具面"，只为占住一个对象
    T._INDEX_CACHE[id(target)] = (ghost, {"tok": {"alpha_tool"}})   # 模拟 id 撞车
    try:
        idx = T.get_tool_index(target)
    finally:
        T._INDEX_CACHE.pop(id(target), None)
    names = {n for s in idx.values() for n in s}
    assert "beta_tool" in names, "新工具面的索引没建出来"
    assert "alpha_tool" not in names, "命中了 id 撞车的旧索引（只认 id 的经典症状）"


def test_capability_import_has_single_entry():
    """能力层符号导入必须只有**一处**，不得再退化成逐字重复的 try/except。

    2026-10-13 P9 前：`capability_domain` 与 `_near_dup` 各写了一份**完全相同的
    双层 try/except**（第二层永远不会给出不同结果，纯复制残留）。
    """
    # 2026-11-29 P7 拆分：_capability_symbol/_near_dup 判据随迁 catalog.py
    src = (PRESELECT_DIR / "catalog.py").read_text(encoding="utf-8-sig")
    hits = [n for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.ImportFrom)
            and (n.module or "").split(".")[0] == "capabilities"]
    assert len(hits) == 1, f"capabilities 导入点应为 1 处，实际 {len(hits)} 处"
    assert "_capability_symbol" in src


def test_preselect_package_reexports_call_sites():
    """`app/agent/plan/__init__` 必须覆盖 `qd_plan` 用到的全部名字。

    迁移后调用方写成 `from .plan import X`；若 __init__ 漏导出，ImportError
    会在运行到预选时才炸（fail-open 会把它吞成"预选没生效"，极难察觉）。
    """
    import app.agent.plan as pkg

    src = (ROOT / "app" / "agent" / "qd_plan.py").read_text(encoding="utf-8-sig")
    used: set = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom) and node.module == "plan":
            used |= {a.name for a in node.names}
    assert used, "没解析到 qd_plan 的预选导入"
    missing = sorted(used - set(pkg.__all__))
    assert not missing, f"plan 包未导出：{missing}"


@pytest.mark.parametrize("query,expected", [
    ("帮我看看 600519 的行情", []),   # 不传 plan ⇒ 无声明域 ⇒ R1 不补位（域源=plan，见 ⑫/审计 §3）
    ("今天北京天气怎么样", []),                            # 无域声明 ⇒ 宁可不补
    ("", []),
])
def test_lint_never_raises(query, expected):
    """lint 的纯 fail-open 底线：任何输入都不许抛（抛了就丢工具面）。

    R1 的**域补位**只吃 plan 声明域（一级域化后 `detect_domains` 恒 []，唯一事实源
    是预选 LLM 的 `plan["domains"]`，2026-12-17 接线）⇒ 不传 plan 时不补位
    （本用例预期 `[]`，只守 fail-open 与不误补；带域补位的正例见 qd_smoke.test_23）。
    """
    from app.agent.plan import lint_selection, apply_lint

    rep = lint_selection(query, [], available_names=["get_realtime_quote"],
                         index={}, plan_text="", parsed=False)
    assert apply_lint([], rep) == expected


# ═══════════════════════════════════════════════════════════════
# P0-1 语义基线（路线图，2026-12-15）——逐字对拍之外的关键面断言。
# 基线 = 模式 S/F/G 判定 / 任务类型声明 / 工具名合法性（selected ⊆ 候选目录）。
# 不锁文案（测试锁行为不锁文案——路线图验证与回滚§），锁**决策面**。
# ═══════════════════════════════════════════════════════════════

def test_semantic_baseline_mode_sfg():
    """语义基线①：模式判定 S/F/G —— 使用场景/交付物/工具清单签名完整。"""
    from app.agent.plan import parse_plan

    # 模式 G：有使用场景 + 交付物 + 工具清单（动态 skill 生成）
    raw = ("## 使用场景\n单只 A 股诊断\n## 工具清单\n`get_realtime_quote`\n"
           "## 执行流程\n### 1. 取价\n- 调用：`get_realtime_quote(codes=...)`")
    out = parse_plan(raw, ["get_realtime_quote"], 5)
    assert out["plan_mode"] == "G", out
    assert out["tools"] == ["get_realtime_quote"], out["tools"]

    # 模式 S：只有技能 + 交付物（无工具清单/执行流程）
    raw_s = ("## 使用场景\n选股类任务\n## 交付物\n- 入选名单\n"
             "## 规划元信息\n- 领域：finance\n- 引用技能：market-screener")
    out_s = parse_plan(raw_s, ["get_realtime_quote"], 5)
    assert out_s["plan_mode"] == "S", out_s


def test_semantic_baseline_task_type_declaration():
    """语义基线②：任务类型声明（方法论/数据）——机器判读门控。"""
    from app.agent.plan import parse_plan

    raw_m = ("## 规划元信息\n- 任务类型：方法论\n"
             "## 使用场景\n方法论问答\n## 交付物\n- 分析框架")
    out = parse_plan(raw_m, [], 5)
    assert out.get("task_mode") == "方法论", out

    raw_d = ("## 规划元信息\n- 任务类型：数据\n"
             "## 使用场景\n个股诊断\n## 交付物\n- 价格序列")
    out_d = parse_plan(raw_d, [], 5)
    assert out_d.get("task_mode") == "数据", out_d


def test_semantic_baseline_tool_name_legality():
    """语义基线③：工具名合法性——selected ⊆ 候选目录（幻觉名丢弃的红线）。"""
    from app.agent.plan import parse_tool_names

    valid = ["get_realtime_quote", "get_kline", "get_fund_flow"]
    raw = '["get_realtime_quote", "ghost_tool_xyz", "get_kline", 123, null]'
    names = parse_tool_names(raw, valid, 5)
    assert set(names) <= set(valid), f"幻觉工具名泄漏: {names}"
    assert names == ["get_realtime_quote", "get_kline"], names
