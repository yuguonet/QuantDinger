"""
跨模块配置常量的单一事实源（2026-09-24 提智阶段 0.10，审计 B2）。

背景：env `AGENT_MAX_STEPS` 曾有三个消费点、三个互不一致的默认值——
agent.py 6（CodeAgent 引擎轮数初值）/ agents/task_agent.py 20（planner 预算上钳）/
nodes.py 5（单段 step_budget 硬上限）。实测盘点后的真实图景：**6 和 20 都是死值**
（引擎初值随即被 nodes.py 的 `agent.max_steps = step_budget` / `= sum_budget` 覆盖；
planner 上钳 20 随后又被节点的 5 再钳一次），真实生效的只有 5。这就是审计 B2 说的
"三个读、三个样"——env 未配置时各自为政，配置后一个变量承载三种语义。

统一语义（单一）：**单次 CodeAgent 执行的步数上限**——planner 预算上钳与单段
step_budget 硬上限派生自同一值；引擎 max_steps 由预算覆盖（nodes.py），链条自洽。
默认 5：保持现役真实行为零漂移，并与"单段 ≤5 步、步数不够拆阶段"纪律
（nodes.py 2026-09-23 实测注记）一致。要放宽：.env 设 `AGENT_MAX_STEPS`——
一个旋钮管三处，正是本模块存在的目的。

易错点：
- 新增步数类消费点必须读本函数，禁止再写 `os.getenv("AGENT_MAX_STEPS", ...)`
  ——那就是本 bug 的复发形态；
- 语义变更（如拆分"引擎轮数/预算"两个概念）时，先改本模块头注释再改代码，
  并同步 AGENT_DESIGN.md §5.1（该节旧文案"默认 6"记录的是死值，已随本次修正）。
"""

import os

# ── 原生编码工具标签（2026-11-28 解耦方案 P3）──────────────────────
# coding 组两个消费方的**单一事实源**：
#   · `preselect/tool_groups.CODING_NATIVE_TOOLS`（组展开用名字集，由本表派生）
#   · `qd_tool_face.ToolFaceMixin._DEFERRED_NATIVE_LABELS`（系统提示地图用名字→文案）
# 此前两份分头维护、靠 v17i 测试锁键集漂移——合并后无同步义务。
# 改名/增删原生工具只改本表（及其自身注册处），两消费方自动跟上。
CODING_NATIVE_TOOL_LABELS = {
    "task": "派子 agent 执行独立子任务",
    "bash": "执行 shell 命令（装包/跑脚本/调试/批量处理）",
    "edit": "精确字符串替换修改文件",
    "write": "整文件写入/覆盖",
    "read": "读取文件内容",
    "glob": "按文件名模式查找",
    "grep": "按内容正则检索",
    "compact": "压缩上下文",
}

_DEFAULT_AGENT_MAX_STEPS = 5


def get_agent_max_steps() -> int:
    """AGENT_MAX_STEPS 统一解析（下限 1；env 缺省/非法值回落默认，不炸启动）。"""
    raw = (os.getenv("AGENT_MAX_STEPS") or "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return _DEFAULT_AGENT_MAX_STEPS


# ── 常设：agent 侧 env 声明清单（与 os.getenv 对账用，standing_checks）──
AGENT_ENV_KEYS = (
    "AGENT_CODE_REPAIR", "AGENT_ENV", "AGENT_EVAL_DUMP", "AGENT_JSONL_ENABLED",
    "AGENT_LLM_MODEL", "AGENT_LLM_SEED", "AGENT_LLM_TEMPERATURE", "AGENT_MAX_STEPS",
    "AGENT_MEMORY_MAX_HISTORY", "AGENT_PANEL_FILE", "AGENT_PLAN_BEST_OF_N",
    "AGENT_PLAN_CRITIC", "AGENT_ROUTING_DOWNGRADE", "AGENT_RUN_WALL_TIMEOUT",
    "AGENT_RUN_TOKEN_BUDGET", "AGENT_RUN_TOOL_CALL_BUDGET", "AGENT_DAY_TOKEN_QUOTA",
    "AGENT_TRACE_FILE", "AGENT_TRACE_MAX_CHARS", "AGENT_TYPE", "AGENT_UPGRADE_TOOL_CALLS",
    "CAPABILITIES_ENABLED", "CASE_MEMORY_ENABLED", "CASE_SIM_MIN", "CASE_DUP_SIM",
    "CLI_RUN_TIMEOUT", "LOG_LEVEL", "MEMORY_BACKEND",
)
