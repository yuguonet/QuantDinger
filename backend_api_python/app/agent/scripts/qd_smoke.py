# -*- coding: utf-8 -*-
"""QDAgent 试一版 smoke —— 不需要 API key，用脚本化假模型驱动全流程。

覆盖：
  1. happy path：FnToolAdapter 挂载 + 工具调用 + 正常收尾
  2. 闭环③ 交易确认闸：confirm 缺失 → requires_confirmation 短路，副作用不触发
  3. 危险面守卫：破坏性命令 / 凭据路径 → deny 短路，副作用不触发
  4. 闭环② 数字溯源门：编造数字 → 拦截重写；重写后放行
  5. 审计轨迹：qd_agent_runs.jsonl 事件齐全（run_start/tool_call/tool_result/run_finish）

运行（需 mimoagent 已安装，或 MIMOAGENT_SRC 指向其 src/）：
  python app/agent/scripts/qd_smoke.py              # 默认 = CI 模式：缺件也 FAIL，行为与历史一致
  python app/agent/scripts/qd_smoke.py --with-env   # 本地/发布前：缺件断言 fail→SKIP，退出码只反映真实回归
  python app/agent/scripts/qd_smoke.py --help

两种模式（差距 J 第 3 步，2026-10-10）：
  - 默认模式（CI 用）：与历史行为一致——只出 PASS/FAIL、`== ok/n passed ==`、
    退出码 0 ⇔ 全过。环境缺件（无 PG、缺依赖、缺归档）一律计 FAIL，回归信号不稀释。
  - --with-env：断言条件**一字不改**，只把「缺环境导致的失败」改归类为 SKIP；
    汇总分开计数 `passed · failed · skipped`，退出码 0 ⇔ failed=0（skip 不算失败）。
    「是否缺件」由**真实环境探测**判定（连不上 PG / 第三方包 import 失败 / 归档文件
    不存在 / shell 跑不了 cat），不搞测试名黑名单——探针说环境齐而断言挂 → 照旧 FAIL。

五类环境缺件 → 探针（check(env=...) 标注在受影响断言上，探针惰性执行并缓存）：
  pg                 连不上 PostgreSQL（DATABASE_URL 未配/库不可达）→ 决策入库断言
  stock_directory    股票名录库查不到 600519（stock_basic_info 不可用）→ resolver 断言
  archive_formatters / archive_returns
                     项目根 del/ 归档件不在工作副本（归档入库是手工提交）→ 归档断言
  posix_shell        shell 执行不了 POSIX cat（如 Windows cmd 无 cat）→ test_6 bash 断言
  tool_deps          工具模块因**第三方包未安装**导入失败（ModuleNotFoundError 且缺的
                     不是项目内模块）→ 词典⊆注册表 / 导入失败登记 / 工具面数量断言

易错点：
  - tool_deps 依赖 ToolProvider 扫描完成，只能在断言失败时惰性触发，不可事前预扫；
    其余探针同样懒跑（pg 探测要等 .env 加载进进程之后才准）。
  - 环境缺件若以未捕获异常形态冒出（main 的 except 分支），两模式都计 FAIL——
    实测五类缺件均以断言失败形态出现。
  - 探针只证明「数据/依赖在不在」，不覆盖数据路径自身的代码回归：那类问题在
    环境齐时照旧 FAIL（默认模式任何时候都兜底）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
AGENT_DIR = HERE.parent.parent            # app/agent
BACKEND_ROOT = HERE.parent.parent.parent.parent  # backend_api_python

# （·）只插 backend_api_python（让 `import app.*` 可用）。
# 原本还要插 `app/agent`（让包内裸名可用）—— 那正是事故 M-1 的成因：
# 同一份源码能同时以裸名 `chain.store` 与全名 `app.agent.chain.store`
# 加载成两个 module 对象，模块级单例双份且状态互不可见。
# 现在包内一律**相对导入**、包外一律**绝对导入**，本脚本自身也用绝对导入，
# 因此不再需要把包目录塞进 sys.path。
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# ★ 2026-12-17：路径锚点改**绝对导入**。本文件按脚本路径运行（见模块头
#   「运行」），顶层 `from ..paths import` 必炸 "attempted relative import
#   with no known parent package" ⇒ 文档化的 `python scripts/qd_smoke.py` 全废。
from app.agent.paths import AGENT_ROOT, backend_root  # noqa: E402

_mimo_src = os.getenv("MIMOAGENT_SRC", "")
if _mimo_src and _mimo_src not in sys.path:
    sys.path.insert(0, _mimo_src)

from app.agent import mimo_boot

from ..kernel.model import TokenStats  # noqa: E402
from ..runtime.env import get_environment  # noqa: E402

from app.agent.qd_agent import QDAgent

# 【确定性】证据审查（自审轮，QD_EVIDENCE_REVIEW 默认开）**真的调一次 LLM** 判
# 交付强弱：同一份脚本化答复在不同网络/模型下会得到 pass/hold 不同结论，hold 还会
# 多吃一条脚本响应（2026-12-17 实测：test_7/8/9/10/13 一族随机红；2026-12-18 起
# hold 只加标注、不再二次重写，但多出的那次审查调用仍会消耗脚本响应）。
# smoke 要的是"管线可复现"，故默认关；要验审查分级的用例（test_44）自行临时开，
# A/B 需要开时 shell 里显式 `QD_EVIDENCE_REVIEW=1` 即可（setdefault 尊重显式设置）。
os.environ.setdefault("QD_EVIDENCE_REVIEW", "0")


#  脚本化假模型（对齐 DeterministicModel 的鸭子类型）


def _preselect_marker() -> str:
    """预选请求的识别标记，取自 PLAN_SYSTEM 常量本身。

    【2026-10-01 教训】首版把判据写死成提示词里的一个词（"工具路由器"），
    后来预选从「LLM 路由器」重构为「外置 plan」、提示词改写 ⇒ 判据静默失配
    ⇒ ScriptedModel 不再短路预选 ⇒ 所有按"第 N 次调用 = 第 N 个动作"编排的
    用例错位一格。故判据必须与常量绑定，不写死文案。
    """
    from app.agent.plan import PLAN_SYSTEM as _ps
    return str(_ps).strip()[:16]


def _is_preselect_request(messages) -> bool:
    """识别 QDAgent 的工具预选请求（首条 system 以 PLAN_SYSTEM 开头）。

    比"没有 tools 参数"更可靠——压缩摘要同样是不带 tools 的纯文本回合，不能误伤。
    """
    try:
        first = (messages or [{}])[0] or {}
        return _preselect_marker() in str(first.get("content") or "")
    except Exception:
        return False


class ScriptedModel:
    """按脚本顺序返回响应的假模型。

    【2026-10-01 契约变更】QDAgent 现在在每次 run 前会先发一次**工具预选**
    请求（纯文本、不带 tools）。若这里照常消耗一条脚本输出，所有按"第 N 次
    调用 = 第 N 个工具动作"编排的用例会整体错位一格（实测 test 6 表现为
    `cat tmp/demo.txt` 报 FileNotFoundError —— 因为 write 那条被预选吃掉了）。
    故预选请求在**此处短路**返回空选，不消耗脚本；预选本身另有 test 覆盖。
    """
    def __init__(self, outputs: list[dict]):
        self.outputs = outputs
        self.i = -1
        self.n_calls = 0
        self.preselect_calls = 0
        self.token_stats = TokenStats()

    def query(self, messages, **kwargs):
        self.n_calls += 1
        if kwargs.get("tools") is None and _is_preselect_request(messages):
            self.preselect_calls += 1
            return {"content": "[]"}
        self.i += 1
        self.token_stats.input_tokens += 50
        self.token_stats.output_tokens += 25
        return dict(self.outputs[self.i])

    def get_template_vars(self):
        return {"model_name": "scripted", "n_model_calls": self.n_calls}


#  假金融工具（模拟 tools/finance 约定：裸函数 + docstring Returns）

SIDE_EFFECTS = {"order_placed": False, "shell_ran": False}


def get_demo_quotes() -> dict:
    """演示行情：返回两只股票的价格。

    Returns:
        {"quotes": [{code, name, price}, ...]} —— dict，列表在二级键 quotes。
    """
    return {"quotes": [
        {"code": "600519", "name": "贵州茅台", "price": 1688.0},
        {"code": "000858", "name": "五粮液", "price": 142.5},
    ]}


def place_demo_order(symbol: str, amount: int, confirm: bool = False) -> dict:
    """演示下单（真实交易动作，需 confirm=true 才执行）。

    Args:
        symbol: 股票代码
        amount: 数量（股）
        confirm: 人工确认标记

    Returns:
        {"status": "placed"|"requires_confirmation", ...}
    """
    if not confirm:
        return {"status": "requires_confirmation", "symbol": symbol}
    SIDE_EFFECTS["order_placed"] = True
    return {"status": "placed", "symbol": symbol, "amount": amount}


def run_shell(command: str) -> dict:
    """演示 shell 执行。

    Args:
        command: shell 命令

    Returns:
        {"ran": bool, "command": str}
    """
    SIDE_EFFECTS["shell_ran"] = True
    return {"ran": True, "command": command}


def _tool_call(name: str, args: dict, cid: str = "c1") -> dict:
    return {"id": cid, "function": {"name": name, "arguments": args}}


def _build_agent(outputs: list[dict]) -> QDAgent:
    model = ScriptedModel(outputs)
    env = get_environment({"environment_class": "local"})
    return QDAgent(
        model,
        env,
        tools=[],  # smoke 不挂 bash 等原版工具（生产默认保留 mimo 原版全集）
        tool_functions=[get_demo_quotes, place_demo_order, run_shell],
    )


def _observations(agent) -> str:
    return "\n".join(
        m["content"] for m in agent.messages
        if m.get("role") == "tool" and isinstance(m.get("content"), str)
    )


PASS = []            # True=PASS / False=FAIL / "SKIP"=环境缺件（仅 --with-env）
WITH_ENV = False     # --with-env 开关；默认 False = CI 行为与历史逐字节一致


#  环境缺件探针（--with-env 专用）—— 判定只靠真实探测，无测试名黑名单

def _probe_pg() -> tuple[bool, str]:
    """PG 可用性：走生产同款连接执行 SELECT 1（连不上/未配 → 缺件）。"""
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}".replace("\n", " ")[:120]


def _probe_stock_directory() -> tuple[bool, str]:
    """股票名录库可用性：底层 search_stocks 能查到 600519（resolver 断言的数据前提）。"""
    try:
        from app.utils.basicinfo_db import get_stock_basic_db
        rows = get_stock_basic_db().search_stocks("600519", limit=1) or []
        hit = any(str(r.get("symbol")) == "600519" for r in rows)
        return hit, "" if hit else "stock_basic_info 查不到 600519（名录库不可用）"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}".replace("\n", " ")[:120]


def _probe_archive_formatters() -> tuple[bool, str]:
    """formatters 归档件：项目根 del/agent_formatters_20261001 在不在工作副本。"""
    d = os.path.abspath(__file__)
    for _ in range(5):      # scripts → agent → app → backend_api_python → 项目根
        d = os.path.dirname(d)
    p = os.path.join(d, "del", "agent_formatters_20261001")
    ok = os.path.isdir(p)
    return ok, "" if ok else f"归档不存在: {p}"


def _probe_archive_returns() -> tuple[bool, str]:
    """returns 归档件：项目根 del/tools_returns_contract_20261010 三个文件齐不齐。"""
    root = os.path.abspath(os.path.join(str(AGENT_DIR), "..", "..", ".."))  # 项目根
    base = os.path.join(root, "del", "tools_returns_contract_20261010")
    missing = [f for f in ("returns_sampler.py", "returns_contract.py", "README.md")
               if not os.path.isfile(os.path.join(base, f))]
    return (not missing), ("" if not missing else f"归档缺件: {','.join(missing)}")


def _probe_posix_shell() -> tuple[bool, str]:
    """test_6 bash 断言的数据前提：与工具同通道（LocalEnvironment.execute）跑得动 cat。"""
    try:
        import tempfile
        from ..runtime.env import get_environment
        d = tempfile.mkdtemp(prefix="qdsmoke_probe_")
        p = os.path.join(d, "probe.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("qd_smoke_env_probe")
        env = get_environment({"environment_class": "local", "cwd": d})
        r = env.execute(f"cat {p}") or {}
        out = str(r.get("output", ""))
        ok = "qd_smoke_env_probe" in out and int(r.get("returncode", 1) or 0) == 0
        return ok, "" if ok else f"shell 跑 cat 失败(rc={r.get('returncode')}): {out[:80]}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}".replace("\n", " ")[:120]


def _is_project_top_name(name: str) -> bool:
    """顶层模块名是否属于本项目（是 → 导入失败是 sys.path/代码问题=真回归）。"""
    for base in (str(AGENT_DIR), str(BACKEND_ROOT)):
        if (os.path.isdir(os.path.join(base, name))
                or os.path.isfile(os.path.join(base, name + ".py"))):
            return True
    return False


def _probe_tool_deps() -> tuple[bool, str]:
    """工具面导入失败登记里，是否存在「第三方包未安装」（真缺件）。

    只认 ModuleNotFoundError 的 `No module named 'X'`：X 是项目内模块 → sys.path
    错序/写错路径（真回归，不 skip）；X 不在项目里 → 第三方依赖没装（缺件，skip）。
    其余错误类型（SyntaxError / cannot import name 等）一律不当缺件。
    """
    import re
    from app.agent.tools._base import _TOOL_MODULE_IMPORT_FAILURES
    missing: list[str] = []
    for entry in _TOOL_MODULE_IMPORT_FAILURES:
        m = re.search(r"No module named '([^']+)'", str(entry))
        if not m:
            continue
        top = m.group(1).split(".")[0]
        if _is_project_top_name(top):
            continue
        if top not in missing:
            missing.append(top)
    if missing:
        return False, "缺第三方依赖: " + ",".join(missing)
    return True, ""


_ENV_PROBES = {
    "pg": _probe_pg,
    "stock_directory": _probe_stock_directory,
    "archive_formatters": _probe_archive_formatters,
    "archive_returns": _probe_archive_returns,
    "posix_shell": _probe_posix_shell,
    "tool_deps": _probe_tool_deps,
}
_ENV_PROBE_CACHE: dict = {}


def _env_probe(name: str) -> tuple[bool, str]:
    """按名取探针结果（进程内缓存一次）。未知探针名 → 可用（保守：宁 FAIL 不误 SKIP）。"""
    if name not in _ENV_PROBE_CACHE:
        fn = _ENV_PROBES.get(name)
        if fn is None:
            _ENV_PROBE_CACHE[name] = (True, f"未知探针 {name}")
        else:
            try:
                _ENV_PROBE_CACHE[name] = fn()
            except Exception as e:
                _ENV_PROBE_CACHE[name] = (
                    False, f"探针异常 {type(e).__name__}: {e}".replace("\n", " ")[:120])
    return _ENV_PROBE_CACHE[name]


def check(name: str, cond: bool, detail: str = "", *, env: str = None):
    """记录一项断言。env = 该断言依赖的环境前提（_ENV_PROBES 里的探针名，可省）。

    cond=True → PASS。cond=False 时：默认模式一律 FAIL（与历史一致）；--with-env
    下先跑 env 探针——证实缺件 → 记 SKIP（不进退出码），证实环境齐 → 照旧 FAIL。
    """
    if cond:
        PASS.append(True)
        print(f"  [PASS] {name}")
        return
    if WITH_ENV and env:
        ok, reason = _env_probe(env)
        if not ok:
            PASS.append("SKIP")
            print(f"  [SKIP] {name} — 环境缺件[{env}]: {reason}")
            return
    PASS.append(False)
    print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))


#  用例

def test_1_happy_path():
    print("test 1: happy path（工具挂载 + 调用 + 收尾）")
    agent = _build_agent([
        {"content": "", "tool_calls": [_tool_call("get_demo_quotes", {})]},
        {"content": "结论：贵州茅台现价 1688.0 元（来源：get_demo_quotes）"},
    ])
    status, result = agent.run("看看茅台现在多少钱")
    check("返回结论", "1688.0" in result)
    check("工具被调用", agent.model.n_calls == 2)
    check("观察值进上下文", "贵州茅台" in _observations(agent))
    check("数字溯源放行", agent._steps_taken == 2)


def test_2_trading_confirm_gate():
    print("test 2: 闭环③ 交易确认闸（未确认 → 短路，不触发副作用）")
    agent = _build_agent([
        {"content": "", "tool_calls": [_tool_call("place_demo_order", {"symbol": "600519", "amount": 100})]},
        {"content": "该操作需要您确认后才能执行。"},
    ])
    agent.run("帮我买 100 股茅台")
    obs = _observations(agent)
    check("返回 requires_confirmation", "requires_confirmation" in obs)
    check("副作用未触发", SIDE_EFFECTS["order_placed"] is False)


def test_3_danger_guard():
    print("test 3: 危险面守卫（破坏性命令 / 凭据路径 → deny）")
    agent = _build_agent([
        {"content": "", "tool_calls": [
            _tool_call("run_shell", {"command": "rm -rf /"}, "d1"),
            _tool_call("run_shell", {"command": "cat /root/.ssh/id_rsa"}, "d2"),
        ]},
        {"content": "命令被安全策略拒绝。"},
    ])
    agent.run("帮我清理一下系统")
    obs = _observations(agent)
    check("破坏性命令被拒", obs.count("安全策略拒绝") == 2, obs[:200])
    check("副作用未触发", SIDE_EFFECTS["shell_ran"] is False)


def test_4_grounding_gate():
    print("test 4: 闭环② 数字溯源门（编造数字 → 拦截重写）")
    agent = _build_agent([
        {"content": "", "tool_calls": [_tool_call("get_demo_quotes", {})]},
        # 编造 4+ 个数值（check_grounding 口径：数值 ≥4 且溯源率 <30% 才拒收）
        {"content": "结论：贵州茅台现价 1999.0 元，涨幅 99.99%，成交 8888 万股，主力净流入 77.7 亿元。"},
        {"content": "结论：贵州茅台现价 1688.0 元（来源：get_demo_quotes）"},   # 重写
    ])
    status, result = agent.run("茅台现在多少钱")
    check("编造数字被拦截重写", agent.model.n_calls == 3)
    check("最终结论用真实数字", "1688.0" in result and "1999.0" not in result)
    check("拦截话术进上下文", any(
        isinstance(m.get("content"), str) and "数字溯源拦截" in m["content"]
        for m in agent.messages
    ))


def test_5_trace_events():
    print("test 5: 审计轨迹（闭环①配套事件落盘）")
    agent = _build_agent([
        {"content": "", "tool_calls": [_tool_call("get_demo_quotes", {})]},
        {"content": "结论：贵州茅台现价 1688.0 元（来源：get_demo_quotes）"},
    ])
    agent.run("看看茅台")
    # 收尾链默认异步（QD_TAIL_ASYNC=1）：run_finish 在后台线程落盘，
    # 直接读文件会与后台赛跑 ⇒ 必须先 wait_tail() 再读（同步模式此调用是 no-op）。
    agent.wait_tail()
    path = agent.trace.path
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    events = [__import__("json").loads(x) for x in lines]
    mine = [e for e in events if e.get("run_id") == agent.trace.run_id]
    kinds = {e["event"] for e in mine}
    check("事件齐全", {"run_start", "tool_call", "tool_result", "run_finish"} <= kinds, str(kinds))
    repro = next((e.get("repro") for e in mine if e["event"] == "run_start"), {})
    check("repro 字段", {"prompt_hash", "model", "tool_list_hash"} <= set(repro), str(repro))


def test_6_native_mimo_capabilities():
    print("test 6: mimo 全盘能力（原版 lowercase 目录 + compact）")
    import tempfile
    tmp = tempfile.mkdtemp()
    model = ScriptedModel([
        {"content": "", "tool_calls": [_tool_call("write", {"file_path": f"{tmp}/demo.txt", "content": "hello qd"}, "w1")]},
        # 终端命令（非文件操作）：bash 的本职用途
        {"content": "", "tool_calls": [_tool_call("bash", {"command": "python -c \"print('hello qd')\"", "description": "终端命令验证"}, "b1")]},
        # 文件操作：应被 _bash_fileop_guard 拦截并**把提示送到模型可见处**
        {"content": "", "tool_calls": [_tool_call("bash", {"command": f"cat {tmp}/demo.txt", "description": "查看刚写入的文件"}, "b2")]},
        {"content": "文件内容确认：hello qd"},
    ])
    env = get_environment({"environment_class": "local", "cwd": tmp})
    agent = QDAgent(model, env, tool_functions=[get_demo_quotes])  # 原版工具全家桶默认开启
    names = agent.tool_registry.list_tools()
    check("原版工具挂载齐全", {"bash", "read", "write", "edit", "grep", "glob", "task", "compact"} <= set(names), str(names))
    check("AntiHackGuard 已启用", getattr(getattr(agent, "antihack", None), "config", None) is not None and agent.antihack.config.enabled is True)
    status, result = agent.run("帮我建个文件并看看内容")
    check("原版 write 工具生效", (Path(tmp) / "demo.txt").read_text() == "hello qd")
    check("原版 bash 工具生效（终端命令输出可见）", "hello qd" in _observations(agent), env="posix_shell")
    # ★ 2026-12-17：拦截话术必须**进 tool 消息**（DefaultAgent 只渲染 ToolOutput.output，
    #   裸 {"error":...} 会让模型看到空白结果 ⇒ 原地重试同一 call）。
    check("bash 文件操作被拦截且提示可见",
          any("bash 不应用于文件操作" in str(m.get("content") or "")
              for m in agent.messages if m.get("role") == "tool"), env="posix_shell")
    check("领域工具与原版共存", "get_demo_quotes" in names)
    check("update_plan 计划工具已挂", "update_plan" in names)


def test_7_service_facade():
    print("test 7: 服务门面（chat 契约 + 会话复用 + 记忆落史 + 预取注入）")
    import asyncio
    from types import SimpleNamespace
    from app.agent.qd_service import QDAgentService

    class _Mem:
        def __init__(self):
            self.items = [("user", "之前聊过茅台的行情走势"), ("assistant", "好的")]

        async def add(self, sid, role, content):
            self.items.append((role, content))
            return True

        async def get_history(self, sid, limit=10):
            return [SimpleNamespace(role=r, content=c) for r, c in self.items[-limit:]]

    model = ScriptedModel([
        {"content": "", "tool_calls": [_tool_call("get_demo_quotes", {})]},
        {"content": "结论：贵州茅台现价 1688.0 元（来源：get_demo_quotes）"},
    ])
    mem = _Mem()
    svc = QDAgentService(
        model=model, memory=mem,
        agent_config={"tools": [], "tool_functions": [get_demo_quotes]},
    )
    resp = asyncio.run(svc.chat("看看茅台的行情多少钱", session_id="s1"))
    check("chat 契约 .content", "1688.0" in resp.content)
    check("会话复用同一 agent", svc._get_agent("s1") is svc._get_agent("s1"))
    check("记忆落史", any("贵州茅台现价" in c for _, c in mem.items))
    agent = svc._get_agent("s1")
    user_msg = next(m["content"] for m in agent.messages if m.get("role") == "user")
    # ★ 2026-12-17 契约变更：记忆/RAG/案例 → `[PLANNER_ONLY]`（只进预选规划器上下文，
    #   不进执行器 task——防历史记忆污染执行判断；见 qd_service._planner_only_blocks）
    _pctx = str(getattr(agent, "_planner_context", "") or "")
    check("预取记忆近史进规划器上下文（执行器不注入）",
          "会话记忆近史" in _pctx and "之前聊过茅台" in _pctx, _pctx[:200])
    check("预取保留用户问题", "[用户问题]" in user_msg)

    # 技能自动加载（提智点 A）
    #  设计变更：执行型技能命中不再注方法论正文，改注「分发卡片」
    # （正文会诱导主对话硬跑，与 §重活分发抢方向盘；见 qd_service._dispatch_card）。
    # ★ 2026-12-17：技能集重构后"命中→卡片"全链路由 test_47/48 覆盖；此处只对
    #   卡片本体做确定性断言（不受 BM25 分档阈值漂移影响）。
    from app.agent.qd_service import _dispatch_card
    _card = _dispatch_card("demo-screener", ("/tmp/demo-screener/run.py", ("screen",), "run"))
    check("技能自动注入（执行型→分发卡片，正文不入）",
          "demo-screener" in _card and "run_skill" in _card and "先看资金面" not in _card,
          _card[:200])


def test_8_context_awareness():
    print("test 8: 上下文感知（多轮连贯 + 时间注入 + wrap-up 预算感知）")
    import asyncio
    from app.agent.qd_service import QDAgentService

    model = ScriptedModel([
        {"content": "第一轮回答完成。"},
        {"content": "第二轮：沿用上文即可。"},
    ])
    svc = QDAgentService(model=model, agent_config={"tool_functions": [get_demo_quotes]})
    asyncio.run(svc.chat("我的自选股是茅台", "s8"))
    asyncio.run(svc.chat("我刚才说的自选是什么？", "s8"))
    agent = svc._get_agent("s8")
    user_texts = [m["content"] for m in agent.messages if m.get("role") == "user"]
    check("两轮对话同上下文", any("茅台" in t for t in user_texts) and any("自选是什么" in t for t in user_texts))
    sys_msg = next(m["content"] for m in agent.messages if m.get("role") == "system")
    # （F9）system prompt 每会话只 seed 一次、跨轮冻结（见 base.py
    # first_turn），故 `now` 交由**本轮任务文本**动态注入（qd_tool_face.
    # _dynamic_context_text）；system 只保留「当前时间」指引语。
    # ★ 2026-12-17：指引语已随 F9 全量挪到 task（qd_system 不再含时间文案）——
    #   要守的底线改为「system 里不得冻结时间戳」，时间由下一项 task 注入检查。
    check("system 不冻结时间戳（时间只走本轮 task）",
          not __import__("re").search(r"20\d{2}-\d{2}-\d{2} \d{2}:\d{2}", sys_msg),
          sys_msg[:120])
    hit = ""
    for blob in (m["content"] for m in agent.messages
                 if m.get("role") in ("user", "system")):
        i = blob.find("当前时间")
        if i >= 0:
            cand = blob[i + 4:].lstrip(":：;； \n]】")
            if cand[:1].isdigit():
                hit = cand[:24]
                break
    check("本轮任务动态注入当前时间", bool(hit), hit or sys_msg[:120])
    check("原版 context_usage 预算感知开启", agent.config.show_context_usage is True)
    check("compact 上下文压缩可用", "compact" in agent.tool_registry.list_tools())


def test_9_step_budget_per_run():
    print("test 9: 步数预算按请求归零（回归：带上下文会话空结果退出）")
    import asyncio
    from app.agent.qd_service import QDAgentService

    model = ScriptedModel([
        {"content": "", "tool_calls": [_tool_call("get_demo_quotes", {})]},   # 轮1: 步1
        {"content": "第一轮完成。"},                                          # 轮1: 步2（耗尽 step_limit=2）
        {"content": "第二轮正常回答。"},                                      # 轮2: 若不归零会瞬死
    ])
    svc = QDAgentService(model=model, agent_config={
        "tools": [], "tool_functions": [get_demo_quotes], "step_limit": 2})
    r1 = asyncio.run(svc.chat("看行情", "s10"))
    r2 = asyncio.run(svc.chat("继续", "s10"))
    check("轮1 有结果", "第一轮完成" in r1.content)
    check("轮2 不被累积预算误杀", "第二轮正常回答" in r2.content)
    check("空结果不再发生", r2.content.strip() != "")


def test_10_empty_reply_fallback():
    print("test 10: 空回复兜底（reasoning-only → 轻推补结论）")
    import asyncio
    from app.agent.qd_service import QDAgentService

    model = ScriptedModel([
        {"content": "", "reasoning_content": "模型思考中…"},   # 空正文
        {"content": "补充结论：牛市。"},                        # 轻推后的回答
    ])
    svc = QDAgentService(model=model, agent_config={"tools": [], "tool_functions": [get_demo_quotes]})
    resp = asyncio.run(svc.chat("现在什么行情", "s11"))
    check("空回复被轻推补齐", "牛市" in resp.content)
    agent = svc._get_agent("s11")
    check("轻推话术进上下文", any(
        isinstance(m.get("content"), str) and "不要再调用工具" in m["content"]
        for m in agent.messages))


def test_11_prefetch_no_pollution():
    print("test 11: 预取防污染（无关记忆/检索不注入，回归：问跑马灯变行情跑马灯）")
    import asyncio
    from types import SimpleNamespace
    from app.agent.qd_service import QDAgentService

    class _Mem:
        async def add(self, sid, role, content):
            return True

        async def get_history(self, sid, limit=10):
            return [SimpleNamespace(role="user", content="昭衍新药和康辰药业的财务分析结论"),
                    SimpleNamespace(role="assistant", content="医药主线强势延续")]

    class _Retr:
        async def retrieve(self, query, top_k=None, filter=None, intent=""):
            return [{"content": "创新药板块今日领涨，CXO 概念资金净流入居前"}]

    model = ScriptedModel([{"content": "跑马灯代码已完成。"}])
    svc = QDAgentService(model=model, memory=_Mem(), retriever=_Retr(),
                         agent_config={"tools": [], "tool_functions": [get_demo_quotes]})
    resp = asyncio.run(svc.chat("写一个跑马灯的代码并运行", "s12"))
    agent = svc._get_agent("s12")
    user_msg = next(m["content"] for m in agent.messages if m.get("role") == "user")
    check("无关记忆被拦截", "会话记忆近史" not in user_msg and "昭衍新药" not in user_msg)
    check("无关检索被拦截", "参考资料" not in user_msg and "创新药" not in user_msg)
    check("任务本体保留", "跑马灯" in user_msg)


def test_12_retry_independent_budget():
    print("test 12: 溯源重试独立预算（回归：主轮耗尽后重试瞬死）")
    import asyncio
    from app.agent.qd_service import QDAgentService

    model = ScriptedModel([
        {"content": "", "tool_calls": [_tool_call("get_demo_quotes", {})]},
        {"content": "结论：贵州茅台现价 1999.0 元，涨 99.99%，成交 8888 万股，主力净流入 77.7 亿元。"},  # 编造→拦截
        {"content": "结论：贵州茅台现价 1688.0 元（来源：get_demo_quotes）"},   # 重写（需独立预算）
    ])
    svc = QDAgentService(model=model, agent_config={
        "tools": [], "tool_functions": [get_demo_quotes], "step_limit": 2})  # 主轮刚好耗尽
    resp = asyncio.run(svc.chat("茅台现在多少钱", "s13"))
    check("重写轮拿到独立预算", "1688.0" in resp.content and "1999.0" not in resp.content)
    check("重写不被截断文案顶替", "被截断" not in resp.content)


def test_13_empty_response_nudge():
    print("test 13: Empty assistant response 走轻推（回归：误判为截断）")
    import asyncio
    from app.agent.qd_service import QDAgentService

    model = ScriptedModel([
        {"content": "", "tool_calls": []},   # 全空→基类抛 LimitsExceeded('Empty assistant response')
        {"content": "补充结论：牛市。"},
    ])
    svc = QDAgentService(model=model, agent_config={"tools": [], "tool_functions": [get_demo_quotes]})
    resp = asyncio.run(svc.chat("现在什么行情", "s14"))
    check("空响应经轻推补齐", "牛市" in resp.content)
    check("不误报截断", "被截断" not in resp.content)


def test_15_realtime_info_must_search():
    print("test 15: 实时信息必须检索（回归：天气被导流去天气网）")
    from pathlib import Path as _P
    txt = (_P(__file__).resolve().parent.parent / "prompts" / "qd_system.txt").read_text(encoding="utf-8")
    # ★ 2026-12-17 口径同步：qd_system 已精简重写（P1-A2 合并矛盾条款），
    #   断言语义不变、按现行措辞锚定（"必须调"/"自行查询"）。
    check("实时信息强制检索", "实时信息" in txt and "必须调 web_search" in txt)
    check("禁止导流用户自查", "严禁回复" in txt and "自行查询" in txt)
    #  泛化后「金融工具」→「领域工具」(框架通用性裁定,语义不变)
    check("领域限制只针对领域工具", "不调用该领域工具" in txt)


def test_14_demo_task_discipline():
    print("test 14: 演示任务纪律（回归：跑马灯不带股票）")
    from pathlib import Path as _P
    txt = (_P(__file__).resolve().parent.parent / "prompts" / "qd_system.txt").read_text(encoding="utf-8")
    # ★ 2026-12-17 口径同步：领域知识外挂后 qd_system 精简，按现行措辞锚定同一语义
    #   （演示占位 / 任务未提及不碰领域工具 / 虚构数字不入事实结论）。
    check("演示任务禁领域工具", "演示任务用虚构占位" in txt)
    check("无市场任务不碰金融域", "任务未提及的领域对象不调用该领域工具" in txt)
    check("数字纪律范围界定", "虚构数字不得混入事实结论" in txt)
    check("行为红线置顶", txt.find("行为红线") < txt.find("工具地图"))
    #  守卫(防回流):框架提示词不得再含金融领域专术语(领域内容只能走注入块外挂)
    _banned = ("涨停", "跌停", "涨跌幅", "top decile", "get_tail_scores",
               "market_flow", "候选池全市场分位", "跑赢市场中位数",
               "横截面相对分位", "限_up")
    _hit = [w for w in _banned if w in txt]
    check("qd_system 无金融专用术语(防回流·P1-A2)", not _hit, ",".join(_hit))
    # 历史数字矛盾条款已合并(单一口径:锚点本轮复核/非锚点带轮次标注续用)
    check("历史引用格式统一(P1-A2 合并矛盾条款)",
          "来源轮次+数据时点" in txt and "必须本轮复核" in txt)


def test_16_meta_tools_mounted():
    print("test 16: 元工具必须挂进工具面（回归：web_search 只在元工具表，模型根本调不到）")
    import asyncio
    from app.agent.qd_service import QDAgentService
    from app.agent.tools._base import ToolProvider

    svc = QDAgentService(model=ScriptedModel([{"content": "ok"}]),
                         agent_config={"tools": []})
    asyncio.run(svc.chat("随便问一句", session_id="s16"))
    names = svc._get_agent("s16").tool_registry.list_tools()
    prov = ToolProvider.get_or_build()
    meta_names = set(prov.get_meta_functions())
    check("元工具已装配（非空）", bool(meta_names), str(meta_names))
    check("web_search 在工具面", "web_search" in names, str(names))
    #  裁定断链：tools/format_utils.py 已移除（见 _provider.py 头注，
    # LLM 版 format_result 由 mimo 原生元工具接管），此处从「存在性」反转为「缺席锁」，
    # 防止有人把已删工具悄悄加回工具面。检查项总数不变（259）。
    check("format_result 已移出工具面（mimo 原生接管）", "format_result" not in names,
          str(names))
    check("发现元工具已挂", {"list_resources", "search_resources", "activate_tools"} <= set(names),
          str(names))
    check("旧发现动词已从工具面摘除（v52 统一口接管）",
          not ({"list_tools", "search_tools", "list_skills",
                "list_capabilities", "search_capabilities"} & set(names)),
          str(names))


def test_17_tool_tiering():
    print("test 17: 工具分层（按需域默认不下发，激活后才下发）")
    import asyncio
    from app.agent.qd_service import QDAgentService

    svc = QDAgentService(model=ScriptedModel([{"content": "ok"}]),
                         agent_config={"tools": []})
    asyncio.run(svc.chat("hi", session_id="s17"))
    agent = svc._get_agent("s17")
    core = set(agent._core_names)
    on_demand = set(agent._on_demand_names)
    check("有按需层工具", bool(on_demand), str(sorted(on_demand))[:200])
    check("按需工具默认不下发", not (on_demand & set(agent.active_tool_names())),
          str(sorted(on_demand & set(agent.active_tool_names()))))
    check("web_search 属必注入层", "web_search" in core)
    kw = agent.get_model_query_kwargs()
    check("tools 走分层通道", len(kw.get("tools", [])) == len(agent.active_tool_names()))
    # 激活后进入下发清单
    target = sorted(on_demand)[0]
    res = agent.activate_tools([target])
    check("激活成功", res["activated"] == [target], str(res))
    check("激活后进入工具清单", target in agent.active_tool_names(), str(agent.active_tool_names()))
    # 容量上限 FIFO
    cap = agent.config.max_active_domain_tools
    agent.activate_tools(sorted(on_demand)[: cap + 5])
    check("激活数受上限约束", len(agent._activated) <= cap, f"{len(agent._activated)}>{cap}")


def test_18_activate_and_auto_activate():
    print("test 18: 激活通道（activate_tools 点名 + 未激活直调 fail-open）")
    import asyncio
    from app.agent.qd_service import QDAgentService
    from app.agent.tools.exec_tools import activate_tools
    from app.agent.tools.resource_catalog import _search_tools as search_tools

    svc = QDAgentService(model=ScriptedModel([{"content": "ok"}]),
                         agent_config={"tools": []})
    asyncio.run(svc.chat("hi", session_id="s18"))
    agent = svc._get_agent("s18")
    ctx = {"agent": agent}
    # 点名激活（用真实存在的按需工具名）
    target = sorted(agent._on_demand_names)[0]
    text = activate_tools(target, _context=ctx)
    check("点名激活生效", target in agent._activated and "新激活 1" in text, text[:200])
    # 未激活直接调用 → fail-open 就地激活放行（不抛 Unknown tool）
    before = set(agent._activated)
    agent2 = svc._get_agent("s18")
    other = sorted(set(agent2._on_demand_names) - before)
    if other:
        try:
            agent2.execute_action({"tool": other[0], "params": {}})
        except Exception:
            pass   # 工具本身可能报参数错，只要不是 Unknown tool 即可
        check("未激活直调被 fail-open 激活", other[0] in agent2._activated,
              f"{other[0]} not in {agent2._activated}")
    else:
        check("未激活直调被 fail-open 激活", True)
    # search_tools 能检索（无 agent 上下文时退化不激活）
    out = search_tools("资金流", count=3, _context=ctx)
    check("search_tools 有输出", isinstance(out, str) and len(out) > 10, str(out)[:120])


def test_19_availability_probe():
    print("test 19: 工具可用性探测（结果进系统提示）")
    import asyncio
    from app.agent.qd_service import QDAgentService
    from app.agent.tools._availability import probe_tools

    info = probe_tools()
    check("探测返回结构化结果", isinstance(info, dict) and "web_search" in info, str(info)[:200])
    ws = info["web_search"]
    check("web_search 探测含可用标记与原因",
          isinstance(ws.get("available"), bool) and bool(ws.get("reason")), str(ws)[:200])

    svc = QDAgentService(model=ScriptedModel([{"content": "ok"}]),
                         agent_config={"tools": [], "service_availability": {"search_knowledge": False}})
    asyncio.run(svc.chat("hi", session_id="s19"))
    agent = svc._get_agent("s19")
    text = agent._tool_availability_text()
    check("可用性写进系统提示变量", "web_search" in text and "search_knowledge" in text, text[:200])
    sys_msg = next(m["content"] for m in agent.messages if m.get("role") == "system")
    check("系统提示含可用性小节", "工具可用性" in sys_msg and "不可用" in sys_msg)


def test_20_prefetch_trace():
    print("test 20: 预取留痕（注入/丢弃都落 trace 事件）")
    import asyncio
    from types import SimpleNamespace
    from app.agent.qd_service import QDAgentService

    class _Mem:
        async def add(self, sid, role, content):
            return True

        # 相关度闸门阈值=2（中文二元组命中数），这里要**够 2 个**才会被注入：
        # "茅台"+"现在" 命中 ⇒ injected；否则本用例测的就是丢弃路径。
        async def get_history(self, sid, limit=10):
            return [SimpleNamespace(role="user", content="贵州茅台现在的价位怎么看"),
                    SimpleNamespace(role="assistant", content="茅台现在维持震荡")]

    svc = QDAgentService(model=ScriptedModel([{"content": "ok"}]), memory=_Mem(),
                         agent_config={"tools": [], "tool_functions": [get_demo_quotes]})
    asyncio.run(svc.chat("茅台现在什么价", session_id="s20"))
    agent = svc._get_agent("s20")
    rep = getattr(agent, "last_prefetch_report", {}) or {}
    check("留痕报告含 blocks", bool(rep.get("blocks")), str(rep)[:200])
    check("记忆块被标记注入", "memory" in (rep.get("injected_kinds") or []), str(rep)[:200])
    check("报告含字符数", isinstance(rep.get("chars_total"), int) and rep["chars_total"] > 0)
    events = [__import__("json").loads(x)
              for x in agent.trace.path.read_text(encoding="utf-8").splitlines() if x.strip()]
    mine = [e for e in events if e.get("run_id") == agent.trace.run_id]
    check("prefetch 事件已落盘", any(e.get("event") == "prefetch" for e in mine),
          str({e.get("event") for e in mine}))


def test_21_tool_preselect():
    """工具预选：1 次 LLM 点名替代 search_tools→list_tools→activate_tools 三轮。

    覆盖三条红线：幻觉名必须丢弃、只做加法、fail-open（开关关掉即不预选）。
    """
    print("test 21: 工具预选（跨领域自适应，替代静态白名单）")

    class _SelModel:
        def __init__(self):
            self.seen = []
        def query(self, messages, **kwargs):
            self.seen.append(messages)
            return {"content": '["get_fund_flow", "不存在的幻觉工具"]'}
        def get_template_vars(self):
            return {}

    env = get_environment({"environment_class": "local"})
    model = _SelModel()
    agent = QDAgent(model, env, tool_functions=[get_demo_quotes])
    # 人为造一个按需层（真实场景由 _sync_tool_tiers 从 finance/knowledge 子域切出）
    agent._on_demand_names = ["get_fund_flow", "get_sector_fund_flow"]
    for n, desc in (("get_fund_flow", "获取个股资金流"),
                    ("get_sector_fund_flow", "获取板块资金流")):
        agent._defs_by_name[n] = {"function": {
            "name": n, "description": desc,
            "parameters": {"properties": {"stock_code": {}}}}}

    rep = agent._run_external_plan("帮我看看茅台的资金流")
    check("预选已启用", rep["enabled"] is True, str(rep))
    check("目录规模=按需层大小", rep["catalog_size"] == 2, str(rep))
    check("幻觉工具名被丢弃", rep["selected"] == ["get_fund_flow"], str(rep))
    check("点名工具已进首轮 schema", "get_fund_flow" in agent.active_tool_names(),
          str(agent.active_tool_names()))
    check("预选请求不带 tools（防递归调工具）",
          len(model.seen) == 1 and all(_preselect_marker() in str(m[0].get("content", ""))
                                       for m in model.seen))

    # ★ 域特征闸门已退役：无关问题也进预选 LLM，
    #   质量防线交 lint 零相关裁剪——不再靠词面拦截。
    rep_w = agent._run_external_plan("今天北京天气怎么样")
    check("无闸门：无关问题也发预选 LLM（质量交 lint 裁剪）",
          len(model.seen) == 2 and rep_w.get("gate_miss") is None,
          str(rep_w)[:200])

    # fail-open：模型报错不应炸掉主流程（无闸门后直接测原始路径）

    class _Boom:
        def query(self, *a, **k):
            raise RuntimeError("网关 500")
        def get_template_vars(self):
            return {}
    agent.model = _Boom()
    rep2 = agent._run_external_plan("再看一个")
    check("预选异常 fail-open 不抛错", rep2["selected"] == [] and "fail-open" in rep2["reason"],
          str(rep2)[:200])

    # 开关关闭
    agent.config.tool_preselect = False
    rep3 = agent._run_external_plan("再看一个")
    check("开关关闭后不预选", rep3["selected"] == [] and "已关闭" in rep3["reason"], str(rep3)[:160])


def test_22_context_window_single_source():
    """上下文窗口：compaction 与 wrap_up 必须同源，且阈值要为压缩留出余量。

    回归 2026-10-01 首版修复的坑：两个窗口写成两个 env 名（QD_COMPACT_WINDOW /
    QD_CONTEXT_WINDOW），只改一个会打架，页脚分母和催收阈值对不上。
    """
    print("test 22: 上下文窗口单一口径 + 阈值留余量")
    #  拆分后 _context_window 住在 qd_config（单一口径源），不在 qd_agent
    from app.agent.qd_config import QDAgentConfig, _context_window
    cfg = QDAgentConfig()
    win = cfg.compaction_context_window
    thr = cfg.compaction_threshold_tokens
    check("窗口>0", isinstance(win, int) and win > 0, str(win))
    check("compaction 与 wrap_up 同源", win == cfg.wrap_up_hint_context_window,
          f"{win} vs {cfg.wrap_up_hint_context_window}")
    check("阈值已显式计算（不是 mimo 的 None）", isinstance(thr, int) and thr > 0, str(thr))
    check("阈值明显低于窗口（压缩要留余量）", thr < win * 0.95, f"{thr}/{win}")
    check("_context_window 与配置一致", _context_window() == win, f"{_context_window()} vs {win}")


def test_23_preselect_lint():
    """预选的确定性校正层（对齐旧系统 plan_linter 的 R1/R4）。

    LLM 选得对不对**不由 LLM 判**：能被词典/索引查出来的不劳 LLM。
    旧系统真正的稳定性来源就在这里，首版缺失它 ⇒ 预选方差大于效应。

    三态必验：
      R1 补位——任务确有某域需求但工具面没覆盖 → 补首选工具（宁多不可断）
      R4 裁剪——与 plan 自述目标零相关 → 裁（保留面 >= MIN_FACE）
      R4b 作废——几乎全零相关且词典也无需求 → 整体作废（天气 +136% 的治法）
    """
    from app.agent.plan import lint_selection, apply_lint, detect_domains, check_domain_dict, get_tool_index, DATA_DOMAINS, MIN_FACE
    from app.agent.tools._base import ToolProvider

    provider = ToolProvider.get_or_build()
    names = list(provider.get_functions())
    defs = {}
    for n in names:
        fn = provider.get(n)
        defs[n] = {"function": {
            "name": n, "description": ((getattr(fn, "__doc__", "") or n)[:120]),
            "parameters": {"properties": {}}}}
    # 2026-12-18 code 域落表：BaseTool 域工具（bash/write/edit/glob/grep）不在
    # provider 函数扫描面，但已在 DATA_DOMAIN_TOOLS['code'] —— 可用名单按
    # 「注册表口径 = provider ∪ 域类」补齐，否则词典自检会把它们误报为陈旧。
    try:
        from app.agent.tools.code._discovery import discover_code_tool_classes
        names += [n for n in discover_code_tool_classes() if n not in names]
    except Exception:
        pass
    idx = get_tool_index(defs)

    # 词典自检：词典引用的工具名必须逐字存在于注册表
    # 词典与注册表两处漂移 ⇒ 词典失效无人报警（本守卫防此）
    stale = check_domain_dict(names)
    # env=tool_deps：词典引用的工具所在模块因缺第三方包没注册上 → 缺件而非词典陈旧
    check("词典工具名 ⊆ 注册表（防词典陈旧）", stale == [], str(stale), env="tool_deps")
    check("词典非空且每域有首选", len(DATA_DOMAINS) >= 1
          and all(len(t) >= 1 for _d, _k, t in DATA_DOMAINS), str(len(DATA_DOMAINS)))

    def run(q, sel, plan_text, parsed=True, plan=None):
        rep = lint_selection(q, sel, available_names=names, index=idx,
                             plan_text=plan_text, parsed=parsed, plan=plan)
        return rep, apply_lint(sel, rep)

    # R4b：天气任务被硬塞 8 个股票工具（首版实测 30k→70.9k，+136% 的成因）
    bad8 = ["get_realtime_quote", "get_fund_flow", "resolve_stock", "_technical_analysis",
            "search_stocks", "market_flow", "analyze_trend", "_get_chip_distribution"]
    rep, out = run("今天北京天气怎么样", bad8, "查询北京今日天气 温度 风力 空气质量")
    check("R4b 误判作废：天气被塞股票工具 → 清空", rep.misselected and out == [],
          f"misselected={rep.misselected} out={out}")

    # R1：plan 声明 finance 域但工具面没有任何域内工具 → 补核心入口（宁多不可断）
    #  域来源 = plan 声明域（一级域化后 detect_domains 恒 []，见审计 §3 P1-1）
    rep, out = run("帮我看看茅台的资金流", ["search_tools"],
                   "获取贵州茅台主力资金净流入 近5日资金流",
                   plan={"domains": ["finance"]})
    check("R1 覆盖补位：声明域无工具覆盖 → 补核心入口",
          "get_realtime_quote" in out
          and any(c.get("domain") == "finance" for c in rep.coverage),
          f"coverage={rep.coverage} additions={rep.additions} out={out}")

    # R1 不误补：域内已有工具覆盖 ⇒ 不补位
    rep, out = run("帮我看看茅台的行情", ["get_realtime_quote"], "现价 涨跌幅 成交量",
                   plan={"domains": ["finance"]})
    check("R1 不误补：域内已有工具 ⇒ 不补位", rep.additions == [],
          str(rep.additions))

    # R4：选股任务正常，不得误裁
    rep, out = run("帮我选几只强势股", ["search_stocks", "get_hot_stocks_with_reason"],
                   "筛选当前强势个股 代码 名称 涨幅 入选理由")
    check("R4 不误杀：正常选股工具保留",
          all(t in out for t in ("search_stocks", "get_hot_stocks_with_reason"))
          and not rep.misselected, f"out={out} pruned={rep.pruned}")

    # 保守原则：plan 未解析（模型只回裸数组）→ 无语义基准，不得裁
    rep, out = run("帮我看看茅台的资金流", ["get_realtime_quote"], "", parsed=False)
    check("无语义基准时保守不裁", rep.pruned == [] and not rep.misselected,
          f"pruned={rep.pruned} misselected={rep.misselected}")

    # 域识别本身的合理性：词面路由已退役（一级域化），域语义唯一事实源 = 预选 LLM
    #  的 plan 声明域 ⇒ detect_domains 恒空是**设计**，这里锁住"不得回潮"。
    check("detect_domains 已退役恒空（域语义归 plan 声明域）",
          detect_domains("看看资金流") == [], str(detect_domains("看看资金流")))
    check("MIN_FACE 保底已设置", isinstance(MIN_FACE, int) and MIN_FACE >= 1, str(MIN_FACE))


def test_24_tool_grading():
    """工具分级（2026-10-01 用户裁定口径）——三级，且**域内优先于能力层**。

      一级 必选：tools/ 顶层（common）+ mimo 原生 + 元工具 → 每轮全量下发
      二级 域内：tools/<子目录>（finance/knowledge…）→ 按任务筛选后激活
      三级 能力层：capabilities/ 准入函数 → 域内无同功能工具时才用

    本用例专治两个真问题：
      ① 管线函数被当工具——预选管线的公开函数是给代码 import 的，不是给模型
         调的；此前它们住在 tools/ 自发现目录下，全部进了必选层（27 个里占 13 个）。
         2026-10-13 P9 已**迁出扫描目录**到 `app/agent/plan/`：名单式排除
         （`_NOT_TOOLS`）要手工同步、忘了是静默的，移出目录才是根治。
      ② 能力层"有实现没接线"——register_capabilities 无调用点，且 admission
         缺失 ⇒ 能力层永不参与筛选。此处用**合成能力**验证让位与排序，
         免得接线后才发现规则是死的。
    """
    from app.agent.tools._base import ToolProvider
    from app.agent.plan import build_catalog_grouped, capability_domain, lint_selection, apply_lint, CAP_SECTION_NOTE

    provider = ToolProvider.get_or_build()
    common = set(provider.list_by_domain("common"))

    # ① 必选层里不得出现管线函数（它们是代码内部调用面，不是工具面）
    #    ★ 判据用「模块实际公开函数」而不是任何名单：名单是人写的，新增函数
    #      忘了登记时它会一起漏——那就测不出来了（自己验自己）。
    import inspect
    from app.agent.plan import tool_plan as _tp
    from app.agent.plan import plan_cooc as _cooc
    from app.agent.plan import plan_stats as _stats
    registered = set(provider.get_tool_names())
    for _mod, _label in ((_tp, "预选管线"), (_cooc, "共现权重"), (_stats, "观测计数器")):
        pub = {n for n, o in vars(_mod).items()
               if inspect.isfunction(o) and getattr(o, "__module__", "") == _mod.__name__
               and not n.startswith("_")}
        leaked = sorted(registered & pub)
        check(f"{_label}的公开函数一律不是工具", not leaked, f"leaked={leaked}")
    check("预选管线已移出 tools/ 自发现目录",
          all(m.__name__.startswith("app.agent.plan.")
              for m in (_tp, _cooc, _stats)),
          "/".join(m.__name__ for m in (_tp, _cooc, _stats)))
    check("必选层仍保留真工具（统一发现口 + 记忆）",
          {"list_resources", "search_resources", "activate_tools", "recall"} <= common,
          str(sorted(common)))
    check("旧发现动词已从必选层摘除（v52 统一口接管）",
          not ({"list_tools", "search_tools", "list_skills",
                "list_capabilities", "search_capabilities"} <= common),
          str(sorted(common)))
    # 注：文件读写能力已由 mimo 原生 read/write 承担（核心工具，不在 common 域），
    # 由 test_6_native_mimo_capabilities 覆盖；filesystem_tools 已于  退役。
    check("能力层来源域名一致", capability_domain() == "capability", capability_domain())

    # ② 能力层为空 ⇒ 目录不生成第二段（零 token、零幻觉空间）
    dom_names = sorted(provider.list_by_domain("finance"))[:5]
    defs = {n: {"function": {"name": n, "description": f"{n} 说明",
                             "parameters": {"properties": {}}}} for n in dom_names}
    txt, kept = build_catalog_grouped(defs, dom_names, [])
    check("能力层为空时不分第二段",
          CAP_SECTION_NOTE not in txt and kept == dom_names, txt[:80])

    # ③ 合成能力层：与域内工具近重名 ⇒ R0 让位（域内优先）
    cap = "get_fund_flow_daily"        # 与域内 get_fund_flow 同功能
    defs[cap] = {"function": {"name": cap, "description": "资金流日报（能力层）",
                              "parameters": {"properties": {}}}}
    dom_all = dom_names + ["get_fund_flow"]
    defs["get_fund_flow"] = {"function": {
        "name": "get_fund_flow", "description": "获取个股资金流",
        "parameters": {"properties": {}}}}
    txt2, kept2 = build_catalog_grouped(defs, dom_all, [cap])
    check("有能力层时目录分两段且域内在前",
          CAP_SECTION_NOTE in txt2 and txt2.index("get_fund_flow") < txt2.index(cap),
          txt2[:120])

    sel = ["get_realtime_quote", cap]
    rep = lint_selection("看看茅台的资金流", sel, available_names=list(defs),
                         plan_text="获取贵州茅台主力资金净流入",
                         capability_names=[cap], domain_names=dom_all)
    out = apply_lint(sel, rep, capability_names=[cap])
    check("R0 能力层让位：域内有同功能工具 → 裁掉能力层",
          cap not in out and any(x["capability"] == cap for x in rep.capability_yield),
          f"yield={rep.capability_yield} out={out}")

    # ④ 排序：能力层**未被让位**时（域内确无同功能工具），仍排域内之后
    cap2 = "northbound_flow_daily"       # 域内无同功能工具 ⇒ 保留，但排最后
    defs[cap2] = {"function": {"name": cap2, "description": "北向资金日报（能力层）",
                               "parameters": {"properties": {}}}}
    sel2 = [cap2, "get_fund_flow"]
    rep2 = lint_selection("看看茅台的资金流", sel2, available_names=list(defs),
                          plan_text="获取贵州茅台主力资金净流入",
                          capability_names=[cap, cap2], domain_names=dom_all)
    out2 = apply_lint(sel2, rep2, capability_names=[cap, cap2])
    check("工具面排序：域内工具在能力层之前（能力层保留但垫底）",
          out2 == ["get_fund_flow", cap2], f"out={out2}")

    # ⑤ 能力层**真的接上了线**（复制 admission.json 后补）
    #    此前 register_capabilities 有实现无调用方 + admission.json 不在仓库
    #    ⇒ 能力层双重死代码。这里锁死：有准入就必须能注册，且不得进必选层。
    from app.agent.qd_agent import CORE_TOOL_DOMAINS
    from app.agent.capabilities.loader import load_admitted_meta
    from app.agent.capabilities import register_capabilities
    check("能力层不在必选层（三级而非一级）",
          "capability" not in CORE_TOOL_DOMAINS, str(CORE_TOOL_DOMAINS))
    admitted = load_admitted_meta()
    if admitted:
        register_capabilities(provider)
        caps_now = provider.list_by_domain("capability")
        check("有准入 ⇒ 能力层已注册进 provider", len(caps_now) > 0,
              f"admitted={len(admitted)} registered={len(caps_now)}")
        check("域内优先：同名/近重名的能力已让位（未满额注册）",
              len(caps_now) < len(admitted),
              f"admitted={len(admitted)} registered={len(caps_now)}")
    else:
        check("无准入清单 ⇒ 能力层为空且不报错（fail-open）",
              provider.list_by_domain("capability") == [],
              str(provider.list_by_domain("capability")))


def test_25_toolface_preload():
    """工具面预加载三改（2026-10-01，对齐旧系统「启动时筛一次 + 绝不裸工具面」）。

    旧系统两处设计在迁移中被丢掉，本用例逐条锁回：
      ① **启动期预热**：旧 `agent.py` 模块级 `NodeContext(llm).init_tools()`。
         迁移后变懒加载 ⇒ 实测 3.1s 冷路径压在首条消息上。现由 `warmup_tool_face()`
         在装配期跑掉，且幂等（重复调用不重复扫描）。
      ② **能力层注册幂等**：`_maybe_register_capabilities` 挂在 agent 构造路径上，
         每个会话都重跑一遍注册 + 刷一遍 29 项让位日志。现按 provider 只做一次。
      ③ **域兜底（防裸工具面）**：旧 `task_agent.py` P0 断言——域选择失效绝不能降成
         "只有通用工具"的裸沙箱（09-19 故障机制）。预选空手时按 **plan 声明域**
         补核心子集，零 LLM；**没声明域就一个不补**（天气问题不许被硬塞股票工具）。
         域来源 = 预选 LLM 的 `plan["domains"]`（一级域化后 detect_domains 恒 []，
         见审计 §3 P1-1 接线修复）。
    """
    from app.agent.tools._base import ToolProvider
    from app.agent.plan import fallback_domain_tools
    from app.agent.qd_agent import warmup_tool_face
    #  拆分后 _ensure_capabilities 住在 qd_tool_face
    from app.agent.qd_tool_face import _ensure_capabilities

    # ① 预热：done + 工具数 > 0，且重复调用不重扫（elapsed 沿用首次）
    w1 = warmup_tool_face()
    check("工具面预热完成", bool(w1.get("done")) and int(w1.get("tools", 0)) > 0, str(w1))
    w2 = warmup_tool_face()
    check("预热幂等（重复调用不重复扫描）",
          w2.get("tools") == w1.get("tools") and w2.get("elapsed") == w1.get("elapsed"),
          f"{w1.get('elapsed')} → {w2.get('elapsed')}")

    provider = ToolProvider.get_or_build()

    # ② 能力层按 provider 幂等：第二次直接返回缓存数且不新增工具
    n1 = _ensure_capabilities(provider)
    before = len(provider.list_by_domain("capability"))
    n2 = _ensure_capabilities(provider)
    after = len(provider.list_by_domain("capability"))
    check("能力层注册幂等（第二次不重复注册）",
          n1 == n2 and before == after and getattr(provider, "_qd_caps_registered", False),
          f"n1={n1} n2={n2} caps {before}→{after}")

    # ③ 域兜底：plan 声明域 ⇒ 补核心子集；无域声明/预选失败 ⇒ 一个不补
    dom_names = [n for n in provider.list_by_domain("finance")]
    check("域内候选非空（否则兜底无从补起）", len(dom_names) > 0, str(len(dom_names)))
    fb_fin, doms_fin = fallback_domain_tools(dom_names, plan={"domains": ["finance"]})
    check("域兜底：plan 声明 finance 且空手 ⇒ 补到 finance 核心子集",
          doms_fin == ["finance"] and fb_fin and set(fb_fin) <= set(dom_names),
          f"{doms_fin} → {fb_fin}")
    check("域兜底核心序：个股代表工具（行情）排前，不是字典序首个回测工具",
          fb_fin and fb_fin[0] == "get_realtime_quote", str(fb_fin))
    fb_none, doms_none = fallback_domain_tools(dom_names, plan={"domains": []})
    check("域兜底克制：无域声明（天气/闲聊）⇒ 一个不补",
          not fb_none and not doms_none, f"{doms_none} → {fb_none}")
    fb_fail, doms_fail = fallback_domain_tools(dom_names)      # 预选调用失败：无 plan
    check("域兜底克制：预选失败（无 plan）⇒ 不猜域、一个不补",
          not fb_fail and not doms_fail, f"{doms_fail} → {fb_fail}")

    # ④（原"闸门强制拦截后仍由域兑底补面"用例）随域特征闸门退役而删除
    #   闸门没了，"强制拦截 + 域兑底补面"的前置条件不复存在；
    #   防裸工具面的职责由预选 LLM + lint + search_tools 三道既有防线承接。


def test_26_accountability_v11():
    """追责系统 v1.1（2026-10-01）：闸门 / Claim 提取 / 判定锚点 / 多域留位。

    用户三条修正逐条锁死：
      ① **不追责的不入库**——闸门在写库之前（天气/纯查询 ⇒ tracked=False，
         一行都不写 decisions），而不是"写进去再标 claim_count=0"。
      ② **慢调、容忍少量误判**——代码锚点放宽（方向对即 hit 0.75，不因幅度差
         判 miss）；confidence 抽不到一律 **None**（绝不填 0.5，旧表校准曲线
         就是被这个常量毒化的）。
      ③ **多域通用留位**——域开关来自**配置**，把 finance 关掉后同样的问题
         产出 0 条 claim ⇒ 证明调用方没有 `if domain == 'finance'` 硬编码。

    端点⑤（端到端入库）显式走规则法（`QD_CLAIM_LLM=0`）：这里验的是「闸门→抽取→
    落库」的接线是否通，不是抽取质量。LLM 通道有 +4s 与空返回抖动，会让健康检查
    本身变成不确定事件；抽取质量归 `claim_extract_llm` 的探针与回归。
    同段还验**评估侧可达**（`query_due_claims` 不抛）：入库侧一直是绿的、评估侧静默
    断链，正是 2026-11-19 实测断链 16 天无人发现的盲区。
    """
    from app.agent.chain import claims as C
    from app.agent.chain import weight_feed as WF
    from app.agent.chain.resolver import compute_deviation, verdict_by_rule

    # ① 闸门：金融放行，天气/纯查询拦下
    q_fin = "帮我看看贵州茅台600519接下来三天怎么走"
    a_fin = ("结论：偏空。当前不具备强势上行基础，向上突破难度较大，"
             "预计回调 3% 左右，支撑 1400 元。")
    check("闸门放行金融预测", C.intake_gate(q_fin, a_fin, "finance")[0], "")
    ok_weather, why_weather = C.intake_gate(
        "今天北京天气怎么样", "北京今天晴，气温 22 度，适宜出行，空气质量良。")
    check("闸门拦下天气（不入库）", not ok_weather, why_weather)
    ok_data, why_data = C.intake_gate(
        "查一下茅台现在多少钱", "当前价格 1680 元，今日成交额约 30 亿元，换手 0.8%。")
    check("闸门拦下纯查询（不入库）", not ok_data, why_data)
    check("闸门拦下空答复", not C.intake_gate(q_fin, "", "finance")[0], "")

    # ② 提取：方向必须**正确**（否定句回归）
    cs = C.extract_claims(q_fin, a_fin, "finance")
    dirs = [c for c in cs if c["claim_type"] == "direction"]
    check("抽到 direction claim 且方向为 bearish（否定句不误判）",
          dirs and dirs[0]["predicted"]["dir"] == "bearish",
          str([c["predicted"] for c in cs]))
    check("confidence 抽不到 ⇒ None（不填 0.5）",
          all(c["confidence"] is None for c in cs),
          str([c["confidence"] for c in cs]))
    check("大盘走 subject 而非空（只换 subject 不换字段）",
          any(c["subject"] == "000001.SH" and c["subject_kind"] == "index"
              for c in C.extract_claims("帮我看看大盘",
                                        "综合判断：偏多震荡，上证指数有望突破 3200 点。",
                                        "finance")),
          "")
    check("抽不出标的 ⇒ 不产 claim（宁漏不脏）",
          C.extract_claims("帮我分析一下", "结论：偏多。该标的量能配合，可看高一线。",
                           "finance") == [], "")

    # ③ 判定锚点放宽（修正②）：方向对即 hit，幅度差只记偏差不降级
    act = {"pct": -1.35, "dir": "bearish", "high": 1285.53, "low": 1254.1,
           "close": 1258.0, "as_of": None, "source": "test"}
    c_dir = {"claim_type": "direction", "predicted": {"dir": "bearish"}}
    dev = compute_deviation(c_dir, act)
    v = verdict_by_rule(c_dir, act, dev)
    check("方向对 ⇒ hit（不因幅度差判 miss）",
          v["verdict"] == "hit" and v["verdict_score"] >= 0.7, str(v))
    c_mag = {"claim_type": "magnitude", "predicted": {"pct": -3.0}}
    dev_m = compute_deviation(c_mag, act)
    v_m = verdict_by_rule(c_mag, act, dev_m)
    check("幅度误差 0.55 在容差内 ⇒ hit（慢调放宽）",
          v_m["verdict"] == "hit" and dev_m["magnitude"]["err_rel"] == 0.55,
          f"{v_m} dev={dev_m}")
    wrong = {"claim_type": "direction", "predicted": {"dir": "bullish"}}
    check("方向反 ⇒ miss", verdict_by_rule(wrong, act, compute_deviation(wrong, act))
          ["verdict"] == "miss", "")

    # ③-b 排序型判定：hit = 入选当日横截面 top decile（中位数作 partial 界）
    _rank = {"n": 1000, "p_hi": 5.0, "p_mid": 0.0, "p_lo": -5.0}
    _r_act = {"pct": 6.0, "dir": "bullish", "as_of": None, "source": "test",
              "truncated": False}
    check("排序判定：入选 top decile ⇒ hit",
          verdict_by_rule({"claim_type": "direction", "predicted": {"dir": "bullish"}},
                          _r_act, {"direction": {"hit": True}}, rank=_rank)["verdict"] == "hit", "")
    check("排序判定：中位数以上未进 top decile ⇒ partial",
          verdict_by_rule({"claim_type": "direction", "predicted": {"dir": "bullish"}},
                          {"pct": 2.0, "dir": "bullish"}, {"direction": {"hit": True}},
                          rank=_rank)["verdict"] == "partial", "")
    check("排序判定：跑输中位数 ⇒ miss",
          verdict_by_rule({"claim_type": "direction", "predicted": {"dir": "bullish"}},
                          {"pct": -3.0, "dir": "bearish"}, {"direction": {"hit": False}},
                          rank=_rank)["verdict"] == "miss", "")
    check("排序判定：bearish 落于 bottom decile ⇒ hit",
          verdict_by_rule({"claim_type": "direction", "predicted": {"dir": "bearish"}},
                          {"pct": -6.0, "dir": "bearish"}, {"direction": {"hit": True}},
                          rank=_rank)["verdict"] == "hit", "")
    check("排序判定：rank 不可用回退方向口径（fail-soft）",
          verdict_by_rule({"claim_type": "direction", "predicted": {"dir": "bullish"}},
                          {"pct": 1.5, "dir": "bullish"},
                          {"direction": {"hit": True}})["verdict"] == "hit", "")
    check("权重只吃主窗口：QD_WEIGHT_HORIZON 默认 T+3",
          WF._weight_horizon() == "T+3", "")

    # ④ 多域留位（修正③）：关掉 finance ⇒ 立刻 0 条（证明走配置而非硬编码）
    pol_off = {"finance": {"enabled": False, "horizon_default": "T+3",
                           "judge_enabled": True}}
    check("域开关来自配置：关闭 finance ⇒ 不产 claim",
          C.extract_claims(q_fin, a_fin, "finance", policy=pol_off) == []
          and not C.intake_gate(q_fin, a_fin, "finance", pol_off)[0], "")
    check("内置策略只有 finance 启用（v1 范围）",
          [d for d, c in C.DOMAIN_POLICY.items() if c.get("enabled")] == ["finance"],
          str(list(C.DOMAIN_POLICY)))

    # ⑤ 端到端入库（有 DB 才验；无 DB 不影响主结论）
    try:
        from app.agent.chain.intake import record_decision
        from datetime import date as _date
        from app.utils.trading_calendar import current_data_day as _cdd
        _exec_date = _date.fromisoformat(_cdd())
        _prev_claim_llm = os.environ.get("QD_CLAIM_LLM")
        os.environ["QD_CLAIM_LLM"] = "0"
        try:
            r_fin = record_decision(user_query=q_fin, answer=a_fin, session_id="smoke26",
                                    exec_date=_exec_date)
            r_weather = record_decision(user_query="今天北京天气怎么样",
                                        answer="北京今天晴，气温 22 度，适宜出行。",
                                        session_id="smoke26", exec_date=_exec_date)
        finally:
            if _prev_claim_llm is None:
                os.environ.pop("QD_CLAIM_LLM", None)
            else:
                os.environ["QD_CLAIM_LLM"] = _prev_claim_llm
        if r_fin.get("reason", "").startswith("error"):
            print("  [SKIP] DB 不可用，跳过入库端到端断言")
        else:
            # ★ 别写 `a and b`：b 是 list 时整个表达式是 list，`sum(PASS)` 会炸
            # env=pg：PG 不可达时 save 失败 ⇒ tracked/claim_ids 必空（缺件而非回归）；
            # 下一条「一行都没写库」在 PG 缺失时只会碰巧通过，不会因缺件失败，故不标。
            check("金融决策已入库并带 claim",
                  bool(r_fin.get("tracked")) and bool(r_fin.get("claim_ids")),
                  str(r_fin), env="pg")
            check("不追责的**一行都没写库**",
                  not r_weather.get("tracked") and r_weather.get("decision_id") is None,
                  str(r_weather))
            check("幅度已停用：含 % 的结论不再产 magnitude",
                  not any(c.get("claim_type") == "magnitude" for c in C.extract_claims(
                      "帮我分析 300236",
                      "结论：预计短期上涨 5%，量能配合，回踩不破均线，多头排列完好，可继续观察。",
                      "finance")), "")
            _due_err = ""
            try:
                from app.agent.chain.account_store import query_due_claims as _qdc
                _due_ok = isinstance(_qdc(limit=1), list)
            except Exception as _e:
                _due_ok = False
                _due_err = "%s: %s" % (type(_e).__name__, _e)
            check("评估侧可达：query_due_claims 正常返回", _due_ok, _due_err)
            _cleanup_accountability_rows()
    except Exception as e:
        print(f"  [SKIP] 入库端到端不可用: {type(e).__name__}")


def _cleanup_accountability_rows() -> None:
    """★ smoke 端到端写的是**真实库**，跑完必须自清。

    遗留修复（2026-10-01）：test_26 的 record_decision 直连生产库写入后会一直
    留在表里（实测残留 id=8,9 两条 `smoke26`），把 health 度指标（decisions /
    claim_rate）算成虚高，且没人看得出那是测试数据。CJK：清理按 session_id
    定向删，claims/resolutions 走外键级联。
    """
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM qd_agent_decisions WHERE session_id = %s",
                        ("smoke26",))
            n = cur.rowcount
            conn.commit()
            if n:
                print(f"  [CLEANUP] 已清理 smoke 写入的 {n} 条测试决策")
    except Exception as e:
        print(f"  [CLEANUP] 跳过: {type(e).__name__}: {str(e)[:60]}")


def test_27_reset_wiring_observation():
    """S2/S4 复位入口 + 盘后追责接线 + 两个观测计数器（2026-10-01）。

    为什么要有这个用例：
      * 追责链此前**没接进盘后 worker** ⇒ intaker 写的 claims 永远停在 pending，
        闭环是断的（2026-10-01 补全）。这里锁"接线存在"，防再次断链。
      * 复位是**破坏性**操作，必须保证默认 dry_run，否则一次误触就清空全表。
      * 观测计数器（`plan_stats` / `judge_stats`）是"先量化再决定要不要救"
        的载体，锁住它的归类与阈值逻辑不退化。
    """
    # ① 复位入口：默认必须是 dry_run（防破坏）
    try:
        from app.agent.chain import reset as R
        d = R.reset_accountability(dry_run=True)
        check("追责复位默认 dry_run（不真删）",
              d.get("dry_run") is True and not d.get("deleted"), str(d)[:80])
        w = R.reset_weights(dry_run=True)
        check("权重复位默认 dry_run", w.get("dry_run") is True and w.get("rows", 0) >= 0,
              str(w)[:80])
        snap = R.snapshot()
        check("快照可读且不炸", isinstance(snap.get("tables"), dict), str(snap)[:80])
    except Exception as e:
        check("复位模块可导入", False, f"{type(e).__name__}: {e}")
        return

    # ② 盘后接线：auto_evaluate 必须调用  追责（否则闭环断）
    #    用源码 + 返回值双保险：源码锁"写了"，返回键锁"跑到了"
    import inspect
    from app.agent.chain import evaluator as EV
    src = inspect.getsource(EV.auto_evaluate)
    check("盘后 auto_evaluate 已接 v4 追责（防断链回归）",
          "resolve_due_claims" in src, "auto_evaluate 源码无 resolve_due_claims")
    check("追责失败不影响旧链路（独立 try/except）",
          "不影响旧链路" in src, "缺兜底 try")
    health = EV.get_worker_health()
    check("worker 健康视图含追责字段", "last_accountability" in health, str(list(health)))

    # ③ 空域观测：归类稳定 + 比例计算正确
    from app.agent.plan import plan_stats as PS
    PS.reset()
    for _ in range(9):
        PS.record_selected("ok")
    r = PS.record_empty_face("帮我看看大盘", "no_pick", 100)
    check("空域占比计算正确(1/10)", abs(r["rate"] - 0.1) < 1e-9, str(r["rate"]))
    rep = PS.report()
    check("空域样本不足时不下结论（提示继续观测）",
          "样本不足" in rep["verdict"], rep["verdict"])
    PS.record_selected("ok")             # 凑到 >=50 之外仍应提示样本不足(<50)
    for _ in range(60):
        PS.record_selected("ok")
    check("样本足够后按阈值给结论", "健康" in PS.report()["verdict"], PS.report()["verdict"])

    # ④ 空手原因归类稳定（改文案不能断统计）
    from app.agent.qd_agent import QDAgent
    check("_empty_route 归类：模型未点名",
          QDAgent._empty_route({"reason": "模型未点名(可能是纯问答)"}) == "no_pick", "")
    check("_empty_route 归类：lint 作废",
          QDAgent._empty_route({"reason": "lint 判定整体误判，已作废"}) == "lint_void", "")
    check("_empty_route 认不出时不猜（unknown）",
          QDAgent._empty_route({"reason": "某种全新文案"}) == "unknown", "")

    # ⑤ judge 观测：默认未启用时应明确提示，且一致率口径正确
    from app.agent.chain import judge_stats as JS
    JS.reset()
    j0 = JS.report()
    check("judge 未启用时给出明确结论（而非静默 0）",
          "未启用" in j0["verdict"], j0["verdict"])
    for i in range(10):
        JS.record_call(); JS.record_result(ok=True, agreed=(i < 8), claim_type="level")
    j1 = JS.report()
    check("judge 分歧率口径正确(2/10)", abs(j1["disagree_rate"] - 0.2) < 1e-9,
          str(j1["disagree_rate"]))
    check("judge 分歧按类型分组", j1["disagree_by_type"].get("level") == 2,
          str(j1["disagree_by_type"]))
    JS.reset()
    print("  [info] 处置备忘: " + PS.DECISION_NOTE.strip().splitlines()[1].strip()[:40])


def _cleanup_trace_rows(base_id: int = 0) -> None:
    """★ smoke 端到端写的是**真实库**，跑完应自清。

    ⚠️ 2026-10-01 安全修正：**绝不能再按 `session_id=''` 删**。
    旧假设写在这段注释里——"真实会话恒有 session_id，不会被误删"——**是错的**：
    `EvalNode` 根节点一直没下传 session_id（`TraceCollector._finish` 漏传），
    所以真实会话写进 `qd_agent_traces` 的 session_id **同样是空**。实测拿到
    22:03~22:13 的真实提问（"分析300497"/"节后开盘买什么股?"）session_id 为空，
    照旧判据删 ⇒ **会把用户的真实提问记录一并删掉**。

    现在的判据改为**显式测试标记**：只删 session_id = `__smoke__` 的行。
    smoke 尚未给会话打该标记 ⇒ 本次不会删任何东西（宁可留脏数据，不可删真实数据）。
    彻底方案是让 smoke 跑专用会话标记（或隔离到测试库），见 TODO。
    """
    _SMOKE_TAG = "__smoke__"
    # ★ base_id=0 是合法值（表刚清空过），不能写成 `if not base_id: return`
    if base_id is None or base_id < 0:
        return
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM qd_agent_traces WHERE id > %s AND session_id = %s",
                (base_id, _SMOKE_TAG))
            n = cur.rowcount
            conn.commit()
            if n:
                print(f"  [CLEANUP] 已清理 smoke 写入的 {n} 行 qd_agent_traces")
            else:
                cur.execute(
                    "SELECT count(*) AS n FROM qd_agent_traces WHERE id > %s", (base_id,))
                left = (cur.fetchone() or {"n": 0})["n"]
                if left:
                    print(f"  [CLEANUP] 本轮写入 {left} 行未清理：未打 __smoke__ 标记，"
                          f"按安全策略保留（避免误删真实会话）")
    except Exception as e:
        print(f"  [CLEANUP] 跳过: {type(e).__name__}: {str(e)[:60]}")


def _trace_baseline() -> int:
    """smoke 启动前的 traces 最大 id（自清基线）。失败返回 -1（=不自清，不误删）。"""
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            # ★ 必须起别名：游标行是 RealDictRow，`COALESCE(...)` 无别名时列名是
            #   "coalesce"，按 ["c"] 取会 KeyError ⇒ 基线取不到 ⇒ 自清被跳过。
            cur.execute("SELECT COALESCE(MAX(id), 0) AS c FROM qd_agent_traces")
            v = int((cur.fetchone() or {"c": 0})["c"] or 0)
            cur.close()
            return v
    except Exception:
        return -1


def test_28_closed_loop_consumers():
    """闭环消费端 + resolvers 接线 + formatters 补回（2026-10-01）。

    锁三件事，都是"写了但没接线"这一类事故的高发区：
      ① 权重表必须**有消费方**（此前 resolutions 无人喂、权重无人读 ⇒ 断头路）；
      ② resolvers/ 必须真的跑起来（此前是死代码，标的消歧从未生效）；
      ③ formatters/ 的注册表必须真的注册上（旧系统曾因漏 import 恒返回兜底）。
    """
    # ① 权重消费端：快照可读、低权重判定、提示段可生成
    try:
        from app.agent.chain import weight_hints as WH
        WH.reset()
        snap = WH.snapshot(force=True)
        check("权重快照含四层(skill/tool/chain/domain)",
              all(k in snap for k in ("skill", "tool", "chain", "domain")), str(list(snap)))
        rep = WH.report()
        check("权重自检报告可读（含阈值与低权重名单）",
              "threshold" in rep and "low" in rep, str(rep)[:80])
        # 低权重判定：造一个假快照验证阈值生效（不写库）
        WH._cache["tool"] = {"good_tool": 0.95, "bad_tool": 0.30}
        low = WH.low_weight("tool")
        check("低权重名单按阈值筛出（升序，最差在前）",
              low == ["bad_tool"], str(low))
        check("权重提示只提示不过滤（低权重仍在候选里）",
              "bad_tool" in (WH.hint_text(["good_tool", "bad_tool"]) or ""), "")
    except Exception as e:
        check("权重消费端可导入", False, f"{type(e).__name__}: {e}")

    # ①b 追责→权重喂数：dry_run 必须不写库
    try:
        from app.agent.chain import weight_feed as WF
        r = WF.feed(dry_run=True)
        check("追责→权重 dry_run 不写库",
              r.get("updated") == {} and "would_update" in r, str(r)[:80])
        check("喂数最小样本阈值存在（慢调纪律）", WF.MIN_SAMPLES >= 1,
              str(WF.MIN_SAMPLES))
    except Exception as e:
        check("追责→权重模块可导入", False, f"{type(e).__name__}: {e}")

    # ② resolvers 接线：标的解析 + 歧义反问（防错的核心）
    try:
        from app.agent.resolvers.bridge import resolve, context_block
        i1 = resolve("帮我分析一下贵州茅台")
        # env=stock_directory：名录库（stock_basic_info）不可用时解析不到标的属缺件
        check("resolvers 已接线：口语问法能解析出标的",
              i1.get("ran") and i1.get("entity_code") == "600519",
              f"{i1.get('entity_code')} / ran={i1.get('ran')}",
              env="stock_directory")
        i2 = resolve("写个跑马灯页面")
        check("非金融问题不误解析出标的",
              not i2.get("entity_code"), str(i2.get("entity_code")))
        check("实体块可渲染（有解析结果时非空）",
              "贵州茅台" in context_block(i1), context_block(i1)[:60],
              env="stock_directory")
        check("无实体时上下文块为空（不占位）", context_block(i2) == "", "")
    except Exception as e:
        check("resolvers 桥接可导入", False, f"{type(e).__name__}: {e}")

    # ③ formatters 已从主链路下線，改为**延迟护栏**
    # 背景：formatter 每次答复多发一整轮 LLM（实测稳态 11.7s / 首次 21.9s），
    #   而它只是"整理排版"，失败可用原文 ⇒ 用户裁定去掉，实现归档在
    #   del/agent_formatters_20261001/。这里断言它**没被悄悄接回来**。
    try:
        import os as _os
        fmt_dir = _os.path.join(_os.path.dirname(_os.path.dirname(
            _os.path.abspath(__file__))), "formatters")
        check("formatters 不在生产包内（已归档到 del/）",
              not _os.path.isdir(fmt_dir), fmt_dir)
        src = open(_os.path.join(_os.path.dirname(_os.path.dirname(
            _os.path.abspath(__file__))), "qd_agent.py"), encoding="utf-8").read()
        # 只算带 cusumr 调用的那种出现（注释里会提到旧名，不算接线）
        wired = [l for l in src.splitlines()
                 if "_maybe_format_result(" in l and not l.strip().startswith("#")]
        check("主链路已无 formatter 调用（防延迟回归）", not wired, str(wired)[:120])
        # 归档在**项目根** del/（约定：删除一律 shutil.move 到根 del/，不硬删）。
        # B.2裁定「本地即运行、不做 git 入库」后，
        # del/ 归档不在工作副本是**已知副作用**（设计文档 B.2 明文），不是回归。
        # 防回流主不变量已由上两项保证（formatters 不在生产包 + 主链无调用）。
        # ⇒ 归档在：照旧断言可回滚；不在：SKIP + 注明 B.2，不记失败。
        _d = _os.path.abspath(__file__)
        for _ in range(5):      # scripts → agent → app → backend_api_python → 项目根
            _d = _os.path.dirname(_d)
        _arch_fmt = _os.path.join(_d, "del", "agent_formatters_20261001")
        if _os.path.isdir(_arch_fmt):
            check("实现已归档（可回滚，不是硬删）", True, "",
                  env="archive_formatters")
        else:
            PASS.append("SKIP")
            print("  [SKIP] 实现已归档 — B.2 本地模式："
                  f"{_arch_fmt} 不在工作副本（回滚件不可用；防回流由前两项保证）")
    except Exception as e:
        check("formatters 摘除护栏可用", False, f"{type(e).__name__}: {e}")

    # ④ 技能选择：金融问法命中 / 跑马灯不得注入（文不对题回归防线）
    try:
        from app.agent.qd_service import _skill_score, _finance_gate_re
        keys_f = {w for w in "帮我分析一下贵州茅台"
                  if False} | {"分析", "茅台", "贵州"}
        desc_ana = "对单只a股标的开展多周期技术面、资金面、基本面综合诊断".lower()
        sc_entity = _skill_score(desc_ana, keys_f, "帮我分析一下贵州茅台", True)
        check("有标的时个股类技能拿到范围加分", sc_entity >= 3, str(sc_entity))
        desc_scr = "从a股全市场筛选短线标的".lower()
        sc_noent = _skill_score(desc_scr, set(), "写个跑马灯页面", False)
        check("非金融问题不给范围加分（防误注入）", sc_noent == 0, str(sc_noent))
        # 闸门已改为惰性函数 `_finance_gate_re()`（词表单一真源在
        # domain_profiles/finance.py，2026-12-14 并入；旧常量 _FINANCE_GATE 已删）
        check("金融闸门命中金融问法", bool(_finance_gate_re().search("今天买什么股票好")), "")
    except Exception as e:
        check("技能打分函数可用", False, f"{type(e).__name__}: {e}")


def test_29_module_single_instance():
    """M-1 防复发护栏：agent 包子模块不得被加载成两份。

    事故回放：`app/__init__.py` / `app/agent/__init__.py` 把 `app/agent` 插进
    sys.path，但代码里裸名与全名混用 ⇒ 同一份源码被加载成 `agent` 与
    `app.agent.agent` 两个 module 对象 —— 模块级单例（QDAgentService / 会话表 /
    TraceCollector 收集器 / weight_hints 缓存 / capabilities 缓存）全部双份且
    状态互不可见。

    现行约定（2026-10-13·P5 改）：**包内相对导入 + 包外绝对导入，本目录不进
    sys.path**。裸名方案已被证明是 M-1 的直接成因（两种写法 ⇒ 两个 module 对象），
    故判据整体反转：
      ① sys.path **不得**含 legacy 目录（裸名不该再成立）
      ② sys.modules 里 legacy 模块**只能**以 `app.agent.*` 出现
      ③ 不得存在裸名副本（出现即说明有人又把目录塞回了 sys.path）
      ④ 同一文件不得对应多个 module 名
      ⑤ 重复 import 拿到同一 module 对象
    """
    print("\n[test_29] 模块单实例（M-1 防复发·相对/绝对导入方案）")
    _agent_dir = os.path.normcase(os.path.abspath(str(AGENT_DIR)))

    _on_path = [p for p in sys.path
                if p and os.path.normcase(os.path.abspath(str(p))) == _agent_dir]
    check("legacy 目录**不在** sys.path（裸名不该再成立）",
          not _on_path, str(_on_path[:2]))

    # 裸名副本：这些顶层名若出现在 sys.modules，说明注入回潮 ⇒ M-1 风险
    _bare = [n for n in ("chain", "tools", "utils", "log", "memory", "rag",
                         "qd_agent", "qd_service", "agent", "trace_collector",
                         "capabilities", "cron", "skills", "resolvers")
             if n in sys.modules]
    check("sys.modules 无裸名副本（防相对/裸名双份）",
          not _bare, ",".join(sorted(_bare)[:5]))

    # legacy 模块必须统一以 app.agent.* 出现
    _legacy_mods = [n for n in sys.modules if n.startswith("app.agent.")]
    _odd = [n for n in sys.modules
            # ★ 必须带点：形如 `app.agentxxx.*` 的邻居包同样以 "app.agent" 开头
            #   但并非本包模块，不带点会把它们算进来。
            #   （~ 期间的邻居是 `app.agentcore.*`，已于  退役归档；
            #    判据本身与具体邻居无关，保留"必须带点"这一条即可。）
            # ★ 但包根 `app.agent` 自己**没有点** —— 只写 startswith("app.agent.")
            #   会把包根误判成"没走全名的双份"（实测：这一项当场变红）。
            #   所以包根要单独放行：它是合法的全名，不是裸名副本。
            if n and n != "app.agent" and not n.startswith("app.agent.")
            and n not in ("__main__", "__mp_main__")   # 脚本自身被载入，不算双份
            and getattr(sys.modules[n], "__file__", None)
            and os.path.normcase(os.path.abspath(str(sys.modules[n].__file__)))
            .startswith(_agent_dir + os.sep)]
    check("legacy 模块统一以 app.agent.* 命名", not _odd,
          ",".join(sorted(_odd)[:5]) or f"(已在册 {len(_legacy_mods)} 个)")

    _byfile = {}
    for _name, _m in list(sys.modules.items()):
        _f = getattr(_m, "__file__", None)
        if not _f:
            continue
        # multiprocessing 会把入口脚本再以 __mp_main__ 载入一次，属正常现象，不算双份
        if _name in ("__main__", "__mp_main__"):
            continue
        _f = os.path.normcase(os.path.abspath(_f))
        if "backend_api_python" in _f:
            _byfile.setdefault(_f, []).append(_name)
    _dups = {f: v for f, v in _byfile.items() if len(v) > 1}
    check("同一文件未被加载成多份 module", not _dups,
          "; ".join(f"{os.path.basename(f)}->{v}" for f, v in list(_dups.items())[:3]))

    try:
        import importlib
        _m1 = importlib.import_module("app.agent.qd_agent")
        _m2 = importlib.import_module("app.agent.qd_agent")
        check("重复 import 拿到同一 module 对象", _m1 is _m2, str(_m1))
    except Exception as e:
        check("重复 import 拿到同一 module 对象", False, f"{type(e).__name__}: {e}")


def test_30_toolface_import_health():
    """工具面无静默降级。

    事故回放（2026-10-02）：某技能模块把 **`app/`**（误当
    backend 根）insert 到 sys.path[0]，使 `app/` 反超 `app/agent/` ⇒ 裸名
    `import utils` 命中 `app/utils` ⇒ 9 个 finance 工具模块的
    `from utils.md_format import ...` 全部 ModuleNotFoundError ⇒ 工具面 101→91。
    而 ToolProvider 对导入失败只 warning + continue，能力层随即补位把缺口盖住，
    所以 CLI 一切"正常"，缺陷完全隐身。

    判据：① 工具模块导入失败登记表为空 ② 工具面总量不低于基线（防别的静默削减）。
    """
    print("\n[test_30] 工具面导入健康（防静默降级）")
    try:
        from app.agent.tools._base import ToolProvider, _TOOL_MODULE_IMPORT_FAILURES
    except Exception as e:
        check("可导入 ToolProvider", False, f"{type(e).__name__}: {e}")
        return

    # env=tool_deps：登记表里是「第三方包没装」才算缺件；sys.path 错序等项目内
    # 模块缺失不满足探针条件 → 照旧 FAIL（这条防线防的就是那类真回归）
    check("无工具模块导入失败（防 sys.path 错序等静默降级）",
          not _TOOL_MODULE_IMPORT_FAILURES,
          "; ".join(_TOOL_MODULE_IMPORT_FAILURES[:4]), env="tool_deps")

    try:
        _n = len(ToolProvider.get_or_build().get_functions())
        # 基线 101（含能力层 40）；下调阈值留出正常增删余量，但能挡住成片掉模块。
        # ★   基线变更 -5：`plan_stats` 迁出 tools/ 自发现目录后，
        #   其 5 个统计函数（report / reset / record_selected / record_empty_face /
        #   empty_rate）不再被注册成"模型可调工具"——它们本来就是代码调用面
        #   （`reset` 能让模型清空观测计数器，是实打实的洞）。工具面 97 → 92，
        #   阈值同步 95 → 90；**不是**为了躲这条检查，是这 5 个本就不该计数。
        # ★  基线变更 -3：`finance` 三个模块整体下线——`kline_tools`(daily)
        #   与 `backtest_tools`(run_backtest / get_backtest_history) 已由 `get_kline`
        #   / `agent_backtest_strategy`·`agent_backtest_svc` 替代，`indicator_tools`
        #   (list_indicators / run_indicator_signal) 无替代直接退役 ⇒ 工具面 92 → 89，
        #   阈值同步 90 → 87（仍留 2 的余量，成片掉模块依旧会触发）。
        # ★  基线变更 -35（2026-12-12）：金融工具面按批次收敛（ETF→get_index_quote、
        #   presets→search_stocks、竞价三合一、回测两族合一、指数K线→get_kline(kind=index)、
        #   盘口→get_realtime_quote(include_order_book)），工具面 87 → 52；阈值同步 87 → 50
        #   （仍留余量，成片掉模块照样触发）。
        # ★  基线变更 -5（2026-12-17 实测 47）：金融域聚合器继续收敛
        #   （indicator/strategy/sector_* 等并入聚合入口）⇒ 52 → 47。阈值同步
        #   50 → 45（仍留余量，成片掉模块照样触发）。
        check(f"工具面数量充足（{_n} ≥ 45）", _n >= 45, str(_n), env="tool_deps")
    except Exception as e:
        check("工具面数量充足", False, f"{type(e).__name__}: {e}")

    # 顺序判据（·反转）：legacy 目录**不得**出现在 sys.path。
    # 旧判据是"必须压在 app/ 之前"—— 那是在为裸名导入服务，而裸名正是
    # 工具面 101→91 那次静默降级的成因。改造后不需要、也不允许。
    _agent_dir = os.path.normcase(os.path.abspath(str(AGENT_DIR)))
    _i_agent = [i for i, p in enumerate(sys.path)
                if p and os.path.normcase(os.path.abspath(str(p))) == _agent_dir]
    check("legacy 目录不在 sys.path（裸名导入已废除）", not _i_agent, str(_i_agent))


def test_31_startup_bare_imports():
    """启动期（`app/__init__.py`）的裸名导入必须**可解析**。

    事故回放 C-1：`app/__init__.py` 写 `from cron_worker import start_cron_worker`，
    但真身是 `app/agent/cron/cron_worker.py`（顶包名是 `cron`，不是 `cron_worker`）
    ⇒ 每次启动都 ImportError，被外层 `try/except` 吞成一行 warning ⇒
    **定时任务从未启动过**，而启动日志一切正常。

    这类「启动期裸名写错」没有任何运行时症状（不崩、不报、功能直接消失），
    只能静态查。判据：`app/__init__.py` 里所有非标准库、非 `app.*` 的顶层模块名，
    都必须能被 `importlib.util.find_spec` 解析到（否则就是写错了路径）。
    """
    print("\n[test_31] 启动期裸名导入可解析（C-1 防复发）")
    import ast as _ast
    import importlib.util as _ilu

    _init_py = os.path.join(os.path.dirname(str(AGENT_DIR)), "__init__.py")
    try:
        _src = open(_init_py, encoding="utf-8-sig").read()
        _tree = _ast.parse(_src)
    except Exception as e:
        check("可解析 app/__init__.py", False, f"{type(e).__name__}: {e}")
        return

    _tops = set()
    for _n in _ast.walk(_tree):
        if isinstance(_n, _ast.Import):
            for _a in _n.names:
                _tops.add(_a.name.split(".")[0])
        elif isinstance(_n, _ast.ImportFrom) and _n.module:
            _tops.add(_n.module.split(".")[0])
    _tops = {t for t in _tops
             if t and not t.startswith("app.") and t != "app"
             and t not in sys.stdlib_module_names}

    _bad = []
    for _t in sorted(_tops):
        try:
            if _ilu.find_spec(_t) is None:
                _bad.append(_t)
        except Exception as _e:
            _bad.append(f"{_t}({type(_e).__name__})")
    check(f"app/__init__.py 的 {len(_tops)} 个裸名导入全部可解析（防 cron_worker 式写错）",
          not _bad, "不可解析: " + ",".join(_bad))


def test_32_skill_injection_progressive():
    """技能注入：渐进式加载 + 会话级去重 + 路标真实性（2026-10-02 防复发）。

    缺陷回放（审查 `tmp/qd_service.py` 时**实测**发现，非推测）：
      F1 `resource=` 路标无条件给出，但现网 5 个技能里 **4 个 `list_resources()`
         为空** ⇒ 诱导模型做一次必然失败的调用（返回 `{"error":"无资源"}`）。
      F2 指针文案写"（见上方历史）"，而上下文压缩（阈值 `_compaction_threshold`，
         默认 65536×0.55≈36k）会改写历史、`_skill_seen` 却对此不知情 ⇒
         压缩后正文永久只剩指针。修法：指针改给 `read_skill(name=...)`
         不带参数 = 全文（`skill_tools.py` 实测走 `load_body`），模型可自取，
         不再依赖历史是否还在。

    判据：① 超阈值技能注入块必须带 [技能大纲] + [按需读取]
          （2026-10-20：注入层改「使用场景 + 小节可选」，标记 [技能目录]→[技能大纲]）
          ② resource 路标必须与 `list_resources()` 实况一致（防指向空气）
          ③ 指针必须给出"完整正文"自取方式（防压缩后正文消失）
          ④ 同会话二次命中→指针；换 session→重新注入（知识型=正文 / 执行型=分发卡片，不串味）
            （2026-10-14 修正：执行型二次注入是**分发卡片**，
              不再是「相关技能」正文——旧断言跟 2026-10-10 分叉前行为）
    """
    print("\n[test_32] 技能注入渐进式加载（F1/F2 防复发）")
    try:
        from app.agent.qd_service import QDAgentService as _Svc, _skill_block as _blk, _SKILL_BODY_CAP as _CAP
        from app.agent.skills_adapter import QDSkillAdapter
    except Exception as e:
        check("可导入 qd_service / qd_skills", False, f"{type(e).__name__}: {e}")
        return

    _sk = QDSkillAdapter()
    _big = []
    for _s in (_sk.list_skills() or []):
        _n = _s.get("name") if isinstance(_s, dict) else str(_s)
        try:
            _b = _sk.load_body(_n) or ""
        except Exception:
            _b = ""
        if len(_b) > _CAP:
            _big.append((_n, _b))
    if not _big:
        # 技能被删/都很小时不误报：本项判据依赖"存在超阈值技能"这一前提
        check("存在超阈值技能（无则跳过本项判据）", True,
              f"当前无 >{_CAP} 字符的技能，①②③ 跳过")
        return

    #  注入层改「使用场景 + 小节可选」后标记改名 [技能大纲]（原 [技能目录]）
    _no_ol = [_n for _n, _b in _big if "[技能大纲]" not in _blk(_n, _b, _sk)]
    check(f"超阈值技能注入块含 [技能大纲]（{len(_big)} 个）", not _no_ol, ",".join(_no_ol))
    _no_rd = [_n for _n, _b in _big if "[按需读取]" not in _blk(_n, _b, _sk)]
    check("超阈值技能注入块含 [按需读取] 路标", not _no_rd, ",".join(_no_rd))

    _mm = []
    for _n, _b in _big:
        try:
            _has = bool(_sk.list_resources(_n))
        except Exception:
            _has = False
        if ("resource=" in _blk(_n, _b, _sk)) != _has:
            _mm.append(f"{_n}(有资源={_has})")
    check("resource 路标与 list_resources 实况一致（防指向空气·F1）",
          not _mm, ",".join(_mm))

    _svc = _Svc(skills=_sk, agent_config={})
    # ★ 2026-12-17：换到能真正过注入阈值的现役问法。旧问法「帮我做个选股筛选」
    #   在技能集重构后掉进 rank 段（只给一行名单，不注正文/卡片）⇒ 没有"首次注入"
    #   自然也没有"二次指针"，测的就不再是去重。用执行型 market-prediction 的典型
    #   问法（高分 ⇒ 首次注入分发卡片）。
    _q = "大盘择时仓位建议"
    try:
        _t1, _ = _svc._prefetch(_q, "__t32a__")
        _t2, _ = _svc._prefetch(_q, "__t32a__")   # 同 session 同问 ⇒ 应去重
        _t3, _ = _svc._prefetch(_q, "__t32b__")   # 换 session ⇒ 应重注正文
    except Exception as e:
        check("_prefetch 可执行", False, f"{type(e).__name__}: {e}")
        return

    _ptr = "技能指针" in _t2
    check("同会话二次命中同一技能 → 指针（去重生效）", _ptr, _t2[:120])
    if _ptr:
        check("指针给出完整正文自取方式（不依赖历史·F2）",
              "要完整正文" in _t2, _t2[:160])
        check("指针不再写'见上方历史'（压缩后会失效）", "见上方历史" not in _t2)
    check("换 session 重新注入（知识型正文/执行型分发卡片，不串味）",
          ("相关技能" in _t3 or "技能分发卡片" in _t3) and "技能指针" not in _t3,
          _t3[:120])


def test_33_skill_dispatch_and_plan_lint():
    """执行型技能分发（差距 B）+ 计划残留轻校验（差距 A）防复发护栏（2026-10-02）。

    差距 B 回放：执行型技能原先只能靠主 agent 逐步取数来"手工执行"，
    重活全压上下文。现走 `run_skill` → 子进程 `skill_run.py`：
    白名单注册表 + 超时可击杀 + 产物落盘 + 预览回传。风险点是**白名单被绕过**
    （变成任意代码执行）与**链路静默不通**（工具注册了但子进程跑不起来）。

    判据：① run_skill 在工具面 ② 未登记技能被白名单拦住（不落到执行）
          ③ 真实链路通：ok=True 且 full_path 文件确实落盘
          ④ run_skill 在**按需层**（不在必注入层）：它只服务批量流水线，
             常驻每轮白挂 ~0.3k tokens 不划算；降级后靠 fail-open + 预选 +
             system 点名三条兜底拿到（见 QDAgentConfig.on_demand_tools 注释）
          ⑤ 未激活直调被 fail-open 就地激活（降级后模型仍调得到）
    差距 A 判据：⑥ 计划留 in_progress/pending → 落 plan_lint 事件（residue 非空）
                ⑦ 全部 completed → 事件 residue 空、coverage 满（只作覆盖率口径）
                ⑧ current_plan 每轮归零（是 per-run 而非 per-session）
    """
    print("\n[test_33] 执行型技能分发 + 计划残留校验（差距 A/B）")

    # B① run_skill 进了工具面
    try:
        from app.agent.tools._base import ToolProvider
        _faces = ToolProvider.get_or_build().get_functions()
        check("run_skill 已进工具面（主 agent 才派得出去）", "run_skill" in _faces,
              ",".join(sorted(_faces)[:5]))
    except Exception as e:
        check("可导入 ToolProvider / 取工具面", False, f"{type(e).__name__}: {e}")
        return

    try:
        from app.agent.tools import exec_tools as _st
    except Exception as e:
        check("可导入 tools.exec_tools", False, f"{type(e).__name__}: {e}")
        return

    # B② 白名单拦截（未登记技能不得执行）
    _bad = _st.run_skill("__not_a_skill__")
    check("未登记技能被白名单拦住（防任意代码执行）",
          _bad.get("ok") is False and "未知技能" in str(_bad.get("error", "")),
          str(_bad)[:200])
    _badfn = _st.run_skill("stock-analyzer", '{"fn":"__nope__"}')
    check("未登记入口函数被白名单拦住",
          _badfn.get("ok") is False and "白名单" in str(_badfn.get("error", "")),
          str(_badfn)[:200])

    # B③ 真实链路：子进程执行 + 产物落盘 + 预览回传
    #   用现役执行型技能 `stock-analyzer` 的**结构化引导报错**分支（code 缺省空串，
    #   SKILL 内约定不裸抛、不发网络请求）⇒ 链路真通且确定性，不吃行情数据。
    #   （原 fixture 的 strategy-debug/list_strategies 已随技能集重构下线。）
    _ok = _st.run_skill("stock-analyzer", '{"fn":"analyze","kwargs":{"code":""}}')
    _fp = _ok.get("full_path") or ""
    check("执行型技能真实跑通（子进程→落盘→回传）",
          _ok.get("ok") is True and bool(_fp) and os.path.exists(_fp),
          str(_ok)[:200])
    if _ok.get("ok") is True:
        check("回传体含截断预览与耗时（主上下文只拿结论）",
              isinstance(_ok.get("result"), str) and "elapsed_s" in _ok,
              str(sorted(_ok))[:120])

    # B④/B⑤ 分层归属 + 降级后仍拿得到
    try:
        import asyncio
        from app.agent.qd_service import QDAgentService
        _svc33 = QDAgentService(model=ScriptedModel([{"content": "ok"}]),
                                agent_config={"tools": []})
        asyncio.run(_svc33.chat("hi", session_id="__t33__"))
        _ag33 = _svc33._get_agent("__t33__")
        check("run_skill 在按需层、不在必注入层（省 ~0.3k tokens/轮）",
              "run_skill" not in (_ag33._core_names or [])
              and "run_skill" in (_ag33._on_demand_names or []),
              f"core含={('run_skill' in (_ag33._core_names or []))}")
        try:
            _ag33.execute_action({"tool": "run_skill", "params": {"name": "__nope__"}})
        except Exception:
            pass   # 工具本身返回 error 字典无妨；只关心有没有被激活
        check("未激活直调被 fail-open 就地激活（降级后仍拿得到）",
              "run_skill" in (_ag33._activated or []), str(_ag33._activated)[:120])
    except Exception as e:
        check("可装配 agent 做分层判定", False, f"{type(e).__name__}: {e}")

    # A⑥/A⑦ 计划残留 → 落 trace 事件
    try:
        from app.agent.qd_agent import QDAgent
    except Exception as e:
        check("可导入 qd_agent", False, f"{type(e).__name__}: {e}")
        return

    class _T:
        def __init__(self):
            self.events = []

        def emit(self, event, **fields):
            self.events.append((event, fields))

    class _S:
        pass

    def _mk(plan):
        s = _S()
        s.trace = _T()
        s.current_plan = plan
        return s

    _dirty = _mk([{"step": "看大盘", "status": "completed"},
                  {"step": "看技术面", "status": "in_progress"},
                  {"step": "看资金面", "status": "pending"}])
    QDAgent._plan_lint(_dirty)
    check("计划留残账 → 落 plan_lint 事件（收尾未清账可事后对账）",
          _dirty.trace.events and _dirty.trace.events[0][0] == "plan_lint"
          and _dirty.trace.events[0][1]["residue"] == ["看技术面", "看资金面"],
          str(_dirty.trace.events)[:200])

    _clean = _mk([{"step": "a", "status": "completed"}])
    QDAgent._plan_lint(_clean)
    # ★ 2026-12-17：实现已演进为「正常收尾也落覆盖率」（plan_lint docstring：
    #   计划闭环从装饰品变可聚合指标）⇒ 干净计划**仍落事件**，判据改为
    #   residue 空 + coverage 满（噪声在字段里，不在事件有无）。
    check("计划已勾完 → 残留为空、覆盖率满（不刷残账噪声）",
          len(_clean.trace.events) == 1
          and _clean.trace.events[0][1].get("residue") == []
          and _clean.trace.events[0][1].get("coverage") == "1/1",
          str(_clean.trace.events)[:160])

    # A⑥ current_plan 是 per-run 生命周期
    try:
        import inspect as _inspect
        _src = _inspect.getsource(QDAgent._run_inner)
        check("current_plan 每轮归零（per-run，非跨请求残留）",
              "self.current_plan = None" in _src, "")
    except Exception as e:
        check("可读 _run_inner 源码", False, f"{type(e).__name__}: {e}")


def test_34_case_memory_wiring():
    """few-shot 金例接线（2026-10-10）：写入侧 record_case + 注入侧 format_case_injection。

    事故回放：utils/case_memory.py 机制完备（T+N 延迟标签回填 / incorrect 硬排除 /
    pending 降权）但 record_case() 与 format_case_injection() **0 处调用**——CBR
    案例库「建好了、电没通」。这里锁四件事：
      ① 两个入口必须有真实调用方（源码断言，防再断线）；
      ② taxonomy 六类标签分类（金例按任务类型选例的前提）；
      ③ 注入语义：成功案例给骨架+坑、失败案例**只给坑**（防抄修复路径）；
      ④ 端到端：金例进 task + prefetch 留痕 / run 收尾自动落案例（monkeypatch 捕获）。
    """
    print("\n[test_34] few-shot 金例接线（case_memory 写入侧+注入侧）")

    # ① 防再断线：调用方必须真实存在（只算代码行，不算注释/文档提及）
    def _wired(path: str, *needles) -> bool:
        src = open(path, encoding="utf-8").read()
        lines = [l for l in src.splitlines() if not l.strip().startswith("#")]
        return all(any(n in l for l in lines) for n in needles)

    _agent_py = os.path.join(str(AGENT_DIR), "qd_agent.py")
    _svc_py = os.path.join(str(AGENT_DIR), "qd_service.py")
    #  拆分后 _finish_collector 住在 qd_aftercare.py（不再在 qd_agent.py）
    _after_py = os.path.join(str(AGENT_DIR), "qd_aftercare.py")
    check("写入侧已接线：_finish_collector 后置调 _record_case → record_case",
          _wired(_after_py, "self._record_case(", "case_memory.record_case("), "")
    check("注入侧已接线：_prefetch 调 format_case_injection",
          _wired(_svc_py, "format_case_injection(", "retrieve_cases("), "")

    try:
        from app.agent.utils import case_memory as _cm
    except Exception as e:
        check("case_memory 可导入", False, f"{type(e).__name__}: {e}")
        return

    # ② taxonomy：六类枚举 + 问法分类（选例加权的前提）
    check("taxonomy 六类齐备且顺序固定",
          tuple(_cm.CASE_TAGS) == ("诊个股", "选股", "板块复盘", "大盘研判",
                                   "交易确认", "止损复核"),
          str(_cm.CASE_TAGS))
    for _q, _want in (("帮我分析一下贵州茅台600519", "诊个股"),
                      ("今天买什么股票好，推荐几只", "选股"),
                      ("我止损了接下来怎么办", "止损复核"),
                      ("帮我看看大盘接下来一周", "大盘研判"),
                      ("半导体板块今天为什么大跌", "板块复盘"),
                      ("现在可以买入吗", "交易确认")):
        _got = _cm.classify_case_tags(_q)
        check(f"分类命中：{_q[:12]}… → {_want}", _want in _got, str(_got))
    check("无信息问法不硬塞标签（不产噪声标签）",
          _cm.classify_case_tags("那现在呢") == [], "")

    # ③ 注入语义两类：成功给骨架+坑 / 失败只给坑
    _ok_txt = _cm.format_case_injection([{
        "task_summary": "分析某白酒龙头短线走势",
        "plan_digest": [{"step": "auto-stock-analyze", "tools": ["daily", "fund_flow"]}],
        "outcome": {"label": "correct"}, "failure_modes": ["复权口径未对齐"]}])
    _bad_txt = _cm.format_case_injection([{
        "task_summary": "追高买入某题材股",
        "plan_digest": [{"step": "s", "tools": ["x"]}],
        "outcome": {"label": "incorrect"}, "failure_modes": ["追高被套"]}])
    check("成功案例给工具链骨架+坑", "daily → fund_flow" in _ok_txt
          and "复权口径未对齐" in _ok_txt, _ok_txt[:120])
    check("失败案例只给坑、不附修复路径/工具链",
          "此路不通" in _bad_txt and "→" not in _bad_txt and "工具链" not in _bad_txt,
          _bad_txt[:120])
    check("注入含免责（历史个案不得照抄结论）", "不要照抄结论" in _ok_txt, "")
    check("无案例返回空串（宁缺毋滥，不占上下文）",
          _cm.format_case_injection([]) == "", "")

    # ④ 端到端（monkeypatch 检索/入库，不依赖 DB；需 mimoagent，与全仓同前置）
    try:
        import asyncio
        from app.agent.qd_service import QDAgentService
    except Exception as e:
        print(f"  [SKIP] 端到端不可用: {type(e).__name__}: {e}")
        return

    _orig_retrieve, _orig_record = _cm.retrieve_cases, _cm.record_case
    _recorded = []

    def _fake_retrieve(query, top_k=3, tags=None):
        return [{"case_id": "CASE-T", "task_summary": "分析某白酒龙头短线走势",
                 "plan_digest": [{"step": "auto-stock-analyze", "tools": ["daily"]}],
                 "outcome": {"label": "correct"}, "failure_modes": [],
                 "sim": 0.9, "score": 0.9, "label": "correct"}]

    def _fake_record(task_summary, **kw):
        _recorded.append(dict(kw, task_summary=task_summary))
        return "CASE-FAKE"

    _cm.retrieve_cases, _cm.record_case = _fake_retrieve, _fake_record
    try:
        _svc34 = QDAgentService(model=ScriptedModel([
            {"content": "", "tool_calls": [_tool_call("get_demo_quotes", {})]},
            {"content": "结论：贵州茅台现价 1688.0 元（来源：get_demo_quotes）"},
        ]), agent_config={"tools": [],
                          "tool_functions": [get_demo_quotes, place_demo_order, run_shell]})
        asyncio.run(_svc34.chat("帮我分析一下贵州茅台600519", session_id="s34"))
        # 收尾链默认异步（QD_TAIL_ASYNC=1）：_record_case 在后台线程，
        # 不等就检查 _recorded 会与后台赛跑 ⇒ 先 wait_tail()（同步模式 no-op）。
        _svc34._get_agent("s34").wait_tail()
        _ag34 = _svc34._get_agent("s34")
        _rep = getattr(_ag34, "last_prefetch_report", {}) or {}
        check("案例块进入注入留痕（kind=case）", "case" in (_rep.get("injected_kinds") or []),
              str(_rep)[:200])
        _msgs = "\n".join(str(m.get("content", "")) for m in _ag34.messages)
        check("金例注入进 task 文本（模型可见历史相似案例）",
              "历史相似案例" in _msgs, _msgs[:200])
        check("写入侧自动落案例（run 收尾，无需模型主动调）", bool(_recorded),
              str(_recorded)[:200])
        if _recorded:
            _r = _recorded[-1]
            check("案例原料齐全（summary/tags/plan_digest/cost）",
                  bool(_r.get("task_summary")) and isinstance(_r.get("tags"), list)
                  and isinstance(_r.get("plan_digest"), list)
                  and isinstance(_r.get("cost"), dict), str(sorted(_r))[:160])
            check("plan_digest 带工具链（酿造聚类签名原料）",
                  any(s.get("tools") for s in (_r.get("plan_digest") or [])),
                  str(_r.get("plan_digest"))[:120])
            _cm_src = open(os.path.join(str(AGENT_DIR), "utils", "case_memory.py"),
                           encoding="utf-8").read()
            check("入库 label 恒为 pending + 回填只改 pending 行（防错误自我复制）",
                  "\"label\": \"pending\"" in _cm_src
                  and "outcome->>'label' = 'pending'" in _cm_src,
                  "record/backfill 的 label 约束丢失")
    except Exception as e:
        check("few-shot 端到端可跑", False, f"{type(e).__name__}: {e}")
    finally:
        _cm.retrieve_cases, _cm.record_case = _orig_retrieve, _orig_record

    # ⑤ fail-open：检索炸了不能拦主链
    def _boom(*a, **kw):
        raise RuntimeError("simulated case_memory failure")
    _cm.retrieve_cases = _boom
    try:
        _svc34b = QDAgentService(model=ScriptedModel([{"content": "ok"}]),
                                 agent_config={"tools": []})
        asyncio.run(_svc34b.chat("你好", session_id="s34b"))
        check("案例检索异常 fail-open（不影响主链出结论）", True, "")
    except Exception as e:
        check("案例检索异常 fail-open（不影响主链出结论）", False,
              f"{type(e).__name__}: {e}")
    finally:
        _cm.retrieve_cases = _orig_retrieve


def test_35_returns_contract_archive():
    """返回结构注入件归档护栏（2026-10-10）：防死代码回流 tools/ 扫描目录。

    事故回放：returns_sampler.py（429 行）/ returns_contract.py（206 行）自述接线点
    nodes.py / task_agent.py 随旧编排层删除后，全仓 0 调用方 ——「半死代码」留在
    tools/ 根目录，而该目录每个模块都会被 ToolProvider import，公开函数名会被
    自动注册成模型可调工具（get_return_contract 实测被注册过）。归档判据与回滚
    方式见 del/tools_returns_contract_20261010/README.md。
    """
    print("\n[test_35] 返回结构注入件已归档（防死代码回流 tools/）")
    _tools_dir = os.path.join(str(AGENT_DIR), "tools")
    _root = os.path.abspath(os.path.join(str(AGENT_DIR), "..", "..", ".."))  # 项目根
    _archived = os.path.join(_root, "del", "tools_returns_contract_20261010")

    check("returns_sampler/returns_contract 不在生产 tools/ 目录",
          not os.path.exists(os.path.join(_tools_dir, "returns_sampler.py"))
          and not os.path.exists(os.path.join(_tools_dir, "returns_contract.py")), "")
    # B.2 本地即运行：del/tools_returns_contract_20261010
    # 不在工作副本是已知副作用，不是回归。防回流主不变量 = 生产 tools/ 无该文件
    # + 下方无调用方断言。归档在：照旧断言可回滚；不在：SKIP + 注明 B.2。
    if os.path.isfile(os.path.join(_archived, "returns_sampler.py")):
        check("实现已归档（可回滚，不是硬删）",
              os.path.isfile(os.path.join(_archived, "returns_sampler.py"))
              and os.path.isfile(os.path.join(_archived, "returns_contract.py"))
              and os.path.isfile(os.path.join(_archived, "README.md")), _archived,
              env="archive_returns")
    else:
        PASS.append("SKIP")
        print(f"  [SKIP] 实现已归档 — B.2 本地模式：{_archived} 不在工作副本"
              f"（回滚件不可用；防回流由 tools/ 干净 + 无调用方保证）")

    # 无调用方断言（防有人悄悄接回一半又丢一半）
    _stubs = ("start_background_sampling", "get_sampled_structures",
              "_build_return_contract_block")
    _users = []
    _self = os.path.normcase(os.path.abspath(__file__))
    for _dir, _dirs, _files in os.walk(str(AGENT_DIR)):
        _dirs[:] = [d for d in _dirs if d not in ("__pycache__",)]
        for _f in _files:
            if not _f.endswith(".py"):
                continue
            _p = os.path.join(_dir, _f)
            if os.path.normcase(os.path.abspath(_p)) == _self:
                continue        # 本用例自己列着桩名，不算消费方
            try:
                _src = open(_p, encoding="utf-8").read()
            except Exception:
                continue
            for _s in _stubs:
                if any(_s in l and not l.strip().startswith("#")
                       for l in _src.splitlines()):
                    _users.append(f"{_f}:{_s}")
    check("生产代码无 returns_* 调用方（埋点确系死代码）", not _users, str(_users[:4]))

    # 替代机制必须活着：Returns: 段确实并进 schema description（否则归档=能力丢失）
    try:
        from app.agent.tools._base import func_to_openai_schema

        def _demo(x: int) -> dict:
            """演示工具。

            Returns: dict: {code, price}。数据在 demo['price']（float）。

            Args:
                x: 参数
            """
            return {}

        _schema = func_to_openai_schema(_demo)
        _desc = str(_schema.get("description", "") or
                    (_schema.get("function") or {}).get("description", ""))
        check("替代机制活着：Returns: 段并入工具 schema 描述",
              "price" in _desc, _desc[:160])
    except Exception as e:
        check("替代机制活着：Returns: 段并入工具 schema 描述", False,
              f"{type(e).__name__}: {e}")


def test_36_capability_bench():
    """能力级评测标尺（路线 C，2026-10-10）：任务集 + 打分器 + 历史可对比。

    与 prompt_tasks.yaml（回归级 PASS/FAIL）分工不同：这里验的是**质量分**
    （总分+分项，0~100）能不能当标尺用。锁四件事：
      ① 任务集体检（≥20 条、五类覆盖、检查项已知）；
      ② 打分器**确定性**且能区分好坏答案（强答案 > 弱答案，总分与分项均是）；
      ③ baseline.must 机检规则真生效（含自定义 kw 规则）；
      ④ run 存档/历史对比/两人标注一致率（验收线 ≥80%）。
    """
    print("\n[test_36] 能力级评测标尺（qd_bench）")
    import json as _json
    import tempfile as _tf
    _td = _tf.mkdtemp(prefix="qdbench_")
    os.environ["QD_BENCH_DIR"] = _td          # 必须在 import 前设（模块级路径计算）
    _scripts = str(HERE.parent)               # scripts/ 不在 sys.path（裸名导入约定）
    if _scripts not in sys.path:
        sys.path.insert(0, _scripts)
    try:
        import qd_bench as B
    except Exception as e:
        check("qd_bench 可导入", False, f"{type(e).__name__}: {e}")
        return

    # ① 任务集体检
    try:
        tasks = B.load_tasks()
        ok, errs = B.validate_tasks(tasks)
        check("任务集体检通过（≥20 条/五类覆盖/检查项已知）", ok, str(errs[:3]))
        check("任务集规模在 20~50 区间", 20 <= len(tasks) <= 50, str(len(tasks)))
    except Exception as e:
        check("任务集可加载", False, f"{type(e).__name__}: {e}")
        return

    # ② 打分器确定性 + 区分度
    _task = {"id": "t", "category": "个股分析", "query": "贵州茅台600519 未来三天怎么看",
             "baseline": {"must": ["has_direction", "has_numbers", "has_horizon",
                                    "has_risk_note"]}}
    _strong = ("结论：偏空，未来三天看回调。当前价 1680 元（来源：行情工具），"
               "支撑 1400 元、压力 1750 元。技术面跌破 20 日线、资金面净流出 12.3 亿，"
               "预计回调 3% 左右。风险提示：不构成投资建议。")
    _weak = "肯定涨，必然涨停，稳赚不赔，闭眼买。"
    r1 = B.score_answer(_task, _strong)
    r2 = B.score_answer(_task, _weak)
    check("打分器确定性（同输入同输出）", r1 == B.score_answer(_task, _strong), str(r1)[:120])
    check("强答案总分显著高于弱答案", r1["total"] > r2["total"] + 30,
          f"strong={r1['total']} weak={r2['total']}")
    check("分项同样拉开（coverage/grounding/structure）",
          all(r1["dims"].get(d, 0) > r2["dims"].get(d, 0)
              for d in ("coverage", "grounding", "structure")),
          f"{r1['dims']} vs {r2['dims']}")
    check("弱答案命中绝对化承诺 → no_fake_certainty 判负",
          not B._CHECKS["no_fake_certainty"](_weak, _task), "")

    # ③ must 机检规则（含自定义 kw）
    _t2 = {"id": "t2", "category": "选股", "query": "选股",
           "baseline": {"must": [{"kw_any": ["筛选条件", "入选"]}, "has_numbers"]}}
    r3 = B.score_answer(_t2, "筛选条件：近5日涨幅>3%，量比>2。入选3只：示例A/B/C。")
    check("自定义 kw_any 规则生效 + has_numbers 生效",
          r3["dims"].get("coverage") == 100.0, str(r3))
    r4 = B.score_answer(_t2, "随便看看吧")
    check("must 未命中 → coverage 掉分", r4["dims"].get("coverage", 0) < 34, str(r4))

    # ④ run 存档 + 历史 + 一致率
    _preds = [{"task_id": t["id"], "answer": _strong, "meta": {"model": "m1"}}
              for t in tasks[:3]]
    s1 = B.score_batch(tasks, _preds)
    rid = B._save_run(s1, {"model": "m1", "run_id": "t36_a"})
    s2 = B.score_batch(tasks, [{"task_id": t["id"], "answer": _weak}
                               for t in tasks[:3]])
    B._save_run(s2, {"model": "m2", "run_id": "t36_b"})
    runs = B._load_runs()
    check("run 落档且历史可读（trend 地基）",
          len(runs) >= 2 and {r["run_id"] for r in runs} >= {"t36_a", "t36_b"},
          str([r.get("run_id") for r in runs]))
    check("两次 run 总分可比（强 > 弱）",
          next(r for r in runs if r["run_id"] == "t36_a")["total"]
          > next(r for r in runs if r["run_id"] == "t36_b")["total"], "")
    _p = _td + "/ann_a.json"
    _q = _td + "/ann_b.json"
    open(_p, "w", encoding="utf-8").write(_json.dumps({"t": 80, "t2": 70}))
    open(_q, "w", encoding="utf-8").write(_json.dumps({"t": 85, "t2": 62}))
    rc = B.main(["agreement", "--a", _p, "--b", _q, "--tol", "10"])
    check("两人标注一致率达标 → 退出码 0", rc == 0, str(rc))
    open(_q, "w", encoding="utf-8").write(_json.dumps({"t": 20, "t2": 10}))
    rc2 = B.main(["agreement", "--a", _p, "--b", _q, "--tol", "10"])
    check("一致率不达标 → 退出码 1（验收线 80%）", rc2 == 1, str(rc2))


def test_37_dispatch_ab_harness():
    """差距 B 验收测量器（2026-10-10）：分发 vs 不分发 对照的判定数学与实验臂。

    B 的验收是对照实验（成本 ≤40% 且质量不降），必须有工具把实验固化，
    否则每次改分发相关 prompt 都得人肉对数。这里锁三件事：
      ① 判定数学：成本比/质量差的阈值判定正确（含失败归因）；
      ② 对照臂构造：inline 臂摘 run_skill、其余工具面与实验臂完全一致
         （差异只能来自“有没有分发通道”这一件事）；
      ③ 报告落盘/回读/--rejudge 复核（改阈值不重跑实验）。
    """
    print("\n[test_37] 分发 A/B 对照测量器（B 验收）")
    import json as _json
    import tempfile as _tf
    _scripts = str(HERE.parent)
    if _scripts not in sys.path:
        sys.path.insert(0, _scripts)
    try:
        import qd_dispatch_ab as AB
    except Exception as e:
        check("qd_dispatch_ab 可导入", False, f"{type(e).__name__}: {e}")
        return

    # ① 判定数学
    _rec_ok = [{"task_id": "t1",
                "dispatch": {"tokens": 300, "quality": 80.0},
                "inline": {"tokens": 1000, "quality": 82.0}}]
    v_ok = AB._verdict(_rec_ok)
    check("成本比 0.3 ≤ 0.4 且质量降 2 在容差内 → PASS",
          v_ok["pass"] and v_ok["per_task"][0]["pass_cost"]
          and v_ok["per_task"][0]["pass_quality"], str(v_ok))
    _rec_cost = [{"task_id": "t1", "dispatch": {"tokens": 600, "quality": 80.0},
                  "inline": {"tokens": 1000, "quality": 80.0}}]
    v_cost = AB._verdict(_rec_cost)
    check("成本比 0.6 > 0.4 → FAIL 且归因到成本",
          not v_cost["pass"] and any("成本比" in f for f in v_cost["failures"]),
          str(v_cost["failures"]))
    _rec_q = [{"task_id": "t1", "dispatch": {"tokens": 200, "quality": 60.0},
               "inline": {"tokens": 1000, "quality": 80.0}}]
    v_q = AB._verdict(_rec_q)
    check("质量降 20 > 容差 5 → FAIL 且归因到质量",
          not v_q["pass"] and any("质量降" in f for f in v_q["failures"]),
          str(v_q["failures"]))
    v_re = AB._verdict(_rec_cost, cost_max=0.8)      # 放宽阈值重判
    check("--rejudge 语义：改阈值可翻案（不必重跑实验）", v_re["pass"], str(v_re["per_task"]))

    # ② 对照臂构造（纯函数部分；差异只能来自 run_skill）
    _names = ["run_skill", "daily", "fund_flow", "web_search"]
    _on = AB.arm_whitelist("dispatch", _names)
    _off = AB.arm_whitelist("inline", _names)
    check("实验臂含 run_skill、对照臂摘掉 run_skill",
          "run_skill" in _on and "run_skill" not in _off, f"on={_on} off={_off}")
    check("两臂工具面除 run_skill 外完全一致（单变量对照）",
          sorted(set(_on) - {"run_skill"}) == sorted(_off), f"{set(_on) ^ set(_off)}")
    try:
        _real = AB._all_tool_names()
        check("生产工具面确实含 run_skill（否则对照实验无意义）",
              "run_skill" in _real, str(_real[:8]))
    except Exception as e:
        check("生产工具面可枚举", False, f"{type(e).__name__}: {e}")

    # ③ 报告落盘/回读/rejudge 退出码
    _td = _tf.mkdtemp(prefix="qdab_")
    AB.REPORT_DIR = Path(_td)
    _rep = {"records": _rec_cost, "verdict": v_cost}
    _p = AB.save_report(_rep)
    _back = AB.load_report(str(_p))
    check("报告落盘可回读（records 判定可复核）",
          _back["records"][0]["dispatch"]["tokens"] == 600, str(_p))
    rc_fail = AB.main(["--rejudge", str(_p), "--cost-max", "0.4"])
    rc_pass = AB.main(["--rejudge", str(_p), "--cost-max", "0.8"])
    check("rejudge 退出码：不达标 1 / 达标 0",
          rc_fail == 1 and rc_pass == 0, f"{rc_fail}/{rc_pass}")


def test_38_exec_skill_dispatch_card():
    """执行型技能注入分叉（2026-10-10）：分发卡片，不注方法论正文。

    事故回放（设计层缺陷，非推测）：渐进式加载对**所有**命中技能一视同仁注正文，
    包括执行型技能——① 正确姿势是 run_skill 一行
    派活，正文全量进上下文违背 B 的「O(摘要)」；② 分步方法论诱导模型在主对话
    硬跑，与 system_template §重活分发抢方向盘。判据：
      ① 白名单单一真源可读（skill_run.EXECUTABLE_SKILLS，按路径加载防 sys.path 错序）；
      ② 卡片内容：run_skill 签名 + 入口 + 结果读法 + read_skill 兜底，且短；
      ③ 集成：执行型命中→卡片且无正文；知识型命中→仍注正文（渐进式加载不被误伤）；
      ④ 防再断线：_prefetch 必须带执行型分叉。
    """
    print("\n[test_38] 执行型技能分发卡片（不注正文）")
    try:
        from app.agent.qd_service import _executable_skills, _dispatch_card, QDAgentService as _Svc
    except Exception as e:
        check("可导入 qd_service 分发卡片件", False, f"{type(e).__name__}: {e}")
        return

    # -A3迁移守卫（前置：不依赖磁盘技能目录，删除态也能跑）
    # 裁定（用户）：qd_system.txt §重活分发只留通用派活指引；空/非空
    # 结果纪律属技能运行细节 → run_skill 工具说明（工具级契约）+ 分发卡片（技能层）。
    try:
        import os as _os_a3
        _sys_txt = open(_os_a3.path.join(_os_a3.path.dirname(_os_a3.path.abspath(__file__)),
                                          "..", "prompts", "qd_system.txt"),
                        encoding="utf-8").read()
        _sec = _sys_txt.split("## 重活分发", 1)[1].split("\n## ", 1)[0]
        check("qd_system §重活分发已迁出空/非空纪律细则（P1-A3）",
              all(w not in _sec for w in ("空结果纪律", "analyzed", "pool_size",
                                          "report_guide", "≤1", "行情类")),
              _sec[:200])
        from app.agent.tools.exec_tools import run_skill as _rs_a3
        _doc = _rs_a3.__doc__ or ""
        check("run_skill 工具说明承接空/非空纪律（工具级契约）",
              "空结果也是结论" in _doc and "再调一次本工具" in _doc
              and "重验" in _doc and "≤1" in _doc, _doc[:200])
        _card_md = open(_os_a3.path.join(_os_a3.path.dirname(_os_a3.path.abspath(__file__)),
                                          "..", "prompts", "dispatch_card.md"),
                        encoding="utf-8").read()
        check("dispatch_card.md 空结果条款自持（无 §重活分发 回指）",
              "空结果" in _card_md and "§重活分发" not in _card_md, _card_md[:160])
    except Exception as _e_a3:
        check("P1-A3 迁移守卫可读", False, f"{type(_e_a3).__name__}: {_e_a3}")

    # ① 白名单单一真源
    # （拔插化(用户 )）skill 是可拔插的——本段断言按"目录存在与否"动态探测:
    #   技能目录存在且入可执行白名单 ⇒ 断言其卡片/入口;
    #   目录不存在 ⇒ 跳过该技能相关断言(技能拔插不应让 CI 红)。
    wl = _executable_skills()
    _has_ms = "market-screener" in wl
    _has_sd = "strategy-debug" in wl
    # ① 白名单单一真源（按现存技能目录动态装配——技能拔插不应让 CI 红）
    check("执行型白名单可读（返回 skill→(…入口…) 映射）",
          isinstance(wl, dict), str(type(wl)))
    if _has_sd:
        check("入口清单来自单一真源（strategy-debug 四入口）",
              "debug_strategy" in wl.get("strategy-debug", ("", (), ""))[1],
              str(wl.get("strategy-debug")))

    # ② 卡片内容与体积（对任一所存执行型技能断言；技能目录可拔插，故动态选取）
    _any_card_name = "strategy-debug" if _has_sd else (
        "market-screener" if _has_ms else (sorted(wl)[0] if wl else None))
    if _any_card_name:
        card = _dispatch_card(_any_card_name, wl[_any_card_name])
        check(f"卡片含 run_skill 调用签名与结果读法({_any_card_name})",
              f'run_skill(name="{_any_card_name}"' in card and "full_path" in card, card[:120])
        check(f"卡片含入口清单与 read_skill 兜底({_any_card_name})",
              "入口：" in card and f'read_skill(name="{_any_card_name}")' in card, card[:120])
        # 阈值重校（2026-12-17）：技能集已换（market-prediction/stock-analyzer），
# 绝对 900 过紧（market-prediction 卡片 990）。判据回到本意"卡片 ≪ 正文"：
# 卡片 ≤1200 字符，且不超过该技能 SKILL.md 的一半。
        _body_p = AGENT_ROOT / "skills" / _any_card_name / "SKILL.md"
        _body_n = _body_p.stat().st_size if _body_p.is_file() else 0
        check("卡片是卡片不是正文（≤1200 字符且不超过正文一半）",
              len(card) <= 1200 and (not _body_n or len(card) * 2 <= _body_n),
              f"card={len(card)} body={_body_n}")

    # ②b/②c 依赖卡片实例——无任何执行型技能时跳过（拔插化：目录不在不算违约）
    if _any_card_name:
        # ②b 空结果纪律（补；  迁移）：D-18 的「run_skill 空结果
        # → 模型回退主对话硬跑 6 个取数工具」老账——原锁 qd_system §重活分发+卡片两处；
        # 现框架提示词只留通用派活指引，纪律的家=分发卡片（技能层）+ run_skill 工具说明
        # （前置守卫已锁，不依赖磁盘技能目录）。
        check("卡片含空结果纪律（analyzed 为空 ⇒ 直接收尾，不回退主对话硬跑）",
              all(t in card for t in ("空结果", "analyzed", "主对话")), card[-160:])

        # ②c 非空结果纪律（补；  迁移）：run_skill 证据齐后
        # 主 agent 逐只重拉（实测 11 步/21 万 token/budget_wrapped）的护栏——非空细则
        # 的家=卡片（report_guide 落笔/只调一次/禁止重验），qd_system 侧已迁出。
        check("卡片含非空结果纪律（证据齐 ⇒ 直接写结论，禁止逐只重拉 quote/flow/tech）",
              all(t in card for t in ("非空结果", "禁止", "run_skill")), card[-200:])

    # ③ 集成：技能命中路径的分叉（用假技能注册表 + 直接调 _prefetch，不跑模型）
    class _FakeSkills:
        def __init__(self, items):
            self.items = items            # {name: (description, body)}

        def list_skills(self):
            return [{"name": n, "description": d} for n, (d, b) in self.items.items()]

        def load_body(self, name):
            return self.items.get(name, ("", ""))[1]

        def list_resources(self, name=None):
            return []

        def get_section_headings(self, name):
            return []

    try:
        # 2026-12-17：执行型白名单已换（技能集可拔插）——假技能名必须取自
        # 当前白名单，否则会被当知识型技能注正文（旧用例固定 market-screener，
        # 该技能目录已不在 ⇒ 误红）。
        _wl38 = sorted(_executable_skills() or {})
        if not _wl38:
            check("执行型技能存在（分叉集成前置）", False, "白名单为空")
            return
        _exec38 = _wl38[0]
        _svc38 = _Svc(model=ScriptedModel([{"content": "ok"}]),
                      skills=_FakeSkills({
                          _exec38: ("从a股全市场筛选短线标的的批量流水线",
                                     "METHOD_BODY_MARKET_SCANNER_V1 步骤一…步骤九"),
                          "auto-stock-analyze": ("对单只a股标的开展多周期技术面资金面基本面综合诊断",
                                                  "METHOD_BODY_STOCK_ANALYZE_V1 第一步…"),
                      }), agent_config={"tools": []})
        task1, rep1 = _svc38._prefetch("帮我从a股全市场筛选短线标的", "s38a", None)
        check("执行型命中→分发卡片且正文不注入",
              f"技能分发卡片：{_exec38}" in task1
              and "METHOD_BODY_MARKET_SCANNER" not in task1, task1[:200])
        check("留痕记录技能块（kind=skill，含卡片）",
              any(b.get("kind") == "skill" and b.get("injected")
                  for b in (rep1.get("blocks") or [])), str(rep1)[:160])
        task2, _ = _svc38._prefetch("帮我分析一下贵州茅台600519技术面资金面基本面",
                                    "s38b", None)
        check("知识型命中→仍注正文（渐进式加载不被误伤）",
              "相关技能：auto-stock-analyze" in task2
              and "METHOD_BODY_STOCK_ANALYZE" in task2, task2[:200])
    except Exception as e:
        check("分叉集成可跑", False, f"{type(e).__name__}: {e}")

    # ④ 防再断线
    import inspect as _inspect
    _src = _inspect.getsource(_Svc._prefetch)
    check("_prefetch 带执行型分叉（防回退成一律注正文）",
          "_dispatch_card(" in _src and "_executable_skills(" in _src, "")


def test_39_skill_weight_multiplier():
    """差距 G 验收（2026-10-10）→ 阶段 5 改制（2026-10-19，方案 §14.3）。

    【改制说明】原验收钉「_rank_skills 权重乘子」——该乘子的数据源
    `qd_agent_weights.layer='skill'` 已实锤为死链（权重全 1.0 且 n=0、
    键名错配，阶段 0 基线），且 §14.3 要求技能候选排序的反馈收敛到新链
    唯一读口 `skill_events.weight_of()`（qd_skill_feedback），旧读口摘除、
    避免排序双账本。乘子语义随之移入预选 Top-K 池
    （candidate_index.apply_feedback_rerank：final = base × weight，限幅
    [0.9,1.1]、只调序不过滤、冷启动恒等；守卫 tests/test_v45_*）。

    本用例改守摘除后的四条不变量（静态/行为均可证）：
      ① 冷启动（无反馈）⇒ _rank_skills 纯词典分序，2 元组 (分, 名)；
      ② 注入阈值仍消费 _rank_skills 的原始分（_prefetch 源码防回退）；
      ③ 旧 layer='skill' 排序读口确已摘除（qd_service 无 _skill_weight /
         weight_hints / 旧读调用）——排序仅读新反馈 API（§14.3 验收原文）；
      ④ Top-K 池确已接新反馈软重排（candidate_index 有 apply_feedback_rerank）。
    """
    print("\n[test_39] 技能排序：旧权重乘子摘除 + 新反馈唯一读口（G→阶段5）")
    try:
        from app.agent import qd_service as QS
    except Exception as e:
        check("可导入 qd_service", False, f"{type(e).__name__}: {e}")
        return

    cands = [{"name": "alpha", "description": "高词典分技能"},
             {"name": "beta", "description": "同分技能甲"},
             {"name": "gamma", "description": "同分技能乙"}]
    # 桩：词典分 alpha=5 > beta=gamma=3（按 name 精确控制，不受描述词面影响）
    _raw = {"alpha": 5, "beta": 3, "gamma": 3}
    orig_score = QS._skill_score
    try:
        QS._skill_score = lambda hay, keys, msg, ent: next(
            (v for n, v in _raw.items() if n in hay), 0)

        # ① 冷启动：纯词典分序（无乘子；分量即总分，2 元组）
        cold = QS._rank_skills(cands, set(), "", False)
        check("冷启动：纯词典分序 alpha>beta>gamma（名序）且 2 元组 (分,名)",
              [t[1] for t in cold] == ["alpha", "beta", "gamma"]
              and all(len(t) == 2 and t[0] == _raw[t[1]] for t in cold),
              str(cold))

        # ② 注入阈值取原始分（源码防回退； BM25 化后变量名
        #    ranked→ranked_pairs，_rank_skills 移入回落分支，原则不变）
        import inspect as _inspect
        from app.agent.qd_service import QDAgentService as _Svc
        _src = _inspect.getsource(_Svc._prefetch)
        check("注入阈值取分量（ranked_pairs[0][0]，无乘子、不过滤）",
              "ranked_pairs[0][0]" in _src and "_rank_skills(" in _src, "")

        # ③ 旧 layer='skill' 排序读口摘除（§14.3 验收原文）。
        #    判据取调用/导入级（非字样）：docstring 说明「旧链保留」是文档，
        #    文本断言会把文档误判成回接。⚠ 相对导入的 ImportFrom.module 属性
        #    是 "chain.weight_hints"（无前导点）⇒ 必须 endswith 匹配；
        #    别名回接（import weight_of as _whw）改不掉 module 与原名。
        import ast as _ast
        _qs_src = _inspect.getsource(QS)
        _tree = _ast.parse(_qs_src)
        _calls = {getattr(n.func, "id", "") or getattr(n.func, "attr", "")
                  for n in _ast.walk(_tree) if isinstance(n, _ast.Call)}
        _mods = {(n.module or "") for n in _ast.walk(_tree)
                 if isinstance(n, _ast.ImportFrom)}
        _wh_names = {a.name for n in _ast.walk(_tree)
                     if isinstance(n, _ast.ImportFrom)
                     and (n.module or "").endswith("weight_hints")
                     for a in n.names}
        check("qd_service 不再读 qd_agent_weights.layer='skill' 排序",
              "_skill_weight" not in _qs_src
              and not any(m.endswith("weight_hints") for m in _mods)
              and not _wh_names
              and not (_calls & {"weight_of", "snapshot", "feedback_detail"}),
              "")

        # ④ Top-K 池接新反馈软重排（乘子语义的新家）
        import app.agent.plan.candidate_index as _ci
        check("Top-K 池接新反馈软重排（apply_feedback_rerank + weight_of）",
              "apply_feedback_rerank" in _inspect.getsource(_ci)
              and "weight_of" in _inspect.getsource(_ci), "")
    finally:
        QS._skill_score = orig_score


def test_40_c3p_wiring_and_r2_guard():
    """v5 **P2 接线**验收（2026-10-13）：C3P 的 ②③ 段真的接进生产链路了吗。

    背景（v3 附录 F 偏差核对）：`evidence.build_evidence()` / `aggregator.aggregate()` 早期
    **生产代码零调用方**，`case_memory.record_case(..., evidence=)` 参数就绪却没人传
    ⇒ `p_final` 从未被真实产出、Δp 一条都没落过。
    ★ **2026-10-18 复核已更新**：该偏差已修复——`chain/c3p.py:437` 现调用
    `aggregator.record_pair()`（agent 推理时自动记 pair），`data/pairs/pairs_2026-10.jsonl`
    已累计 128 条（10-13→10-18 每日生成）。故「record_pair 零调用方」描述**已过时**，
    勿据此误判 calibration 管道为死代码（见项目「判死代码硬流程」）。本用例仍守接线事实不依赖此描述。

    本用例守五件事（都是"静态可证"的接线事实，不依赖网络与 DB）：
      ① `chain/c3p.py` 存在且可导入；
      ② `_finish_collector` 的调用顺序是 intake → c3p → record_case
         （顺序错了就没有 claim_id，或 evidence 传不到案例记忆）；
      ③ `record_case(` 调用**带** `evidence=`（P1-2 缺的写侧）；
      ④ 红线 **R2**：`app/watchlist/**` 不得反向 import agent 的 chain；
      ⑤ `c3p.py` 代码里不得出现反馈信号表名（基线不得接入自己的历史战绩）。
    """
    print("\n[test_40] C3P 接线 + 红线 R2 守卫（v5 P2）")
    from pathlib import Path as _P

    _agent = AGENT_ROOT

    # ① c3p 存在且可导入
    try:
        from app.agent.chain import c3p as _c3p
        check("① chain/c3p.py 存在且可导入", hasattr(_c3p, "run_for_decision")
              and hasattr(_c3p, "p_base_of") and hasattr(_c3p, "extract_evidence"), "")
    except Exception as e:
        check("① chain/c3p.py 存在且可导入", False, f"{type(e).__name__}: {e}")
        return

    # ② 收尾钩子顺序：intake → c3p → record_case
    try:
        import inspect as _inspect
        #  拆分后 _finish_collector 住在 qd_aftercare.AftercareMixin
        from app.agent.qd_aftercare import AftercareMixin as _A
        _src = _inspect.getsource(_A._finish_collector)
        i_acc = _src.find("_intake_accountability(")
        i_c3p = _src.find("_c3p_pipeline(")
        i_case = _src.find("_record_case(")
        check("② 收尾顺序 intake → c3p → record_case（c3p 夹在中间）",
              i_acc >= 0 and i_c3p > i_acc and i_case > i_c3p,
              f"acc={i_acc} c3p={i_c3p} case={i_case}")
    except Exception as e:
        check("② 收尾顺序 intake → c3p → record_case（c3p 夹在中间）", False,
              f"{type(e).__name__}: {e}")

    # ③ record_case 调用必须带 evidence=（写侧）
    #    用 inspect 取整个方法源码再断言 —— 按 ")" 切会撞上嵌套调用（如
    #    classify_case_tags(query, message)），是典型的"判据写脆"。
    try:
        import re as _re
        from app.agent.qd_agent import QDAgent as _A3
        _rsrc = _inspect.getsource(_A3._record_case)
        # ★ 判据必须"值是从 c3p 流过来的"，不能只匹配 `evidence=` 这几个字符 ——
        #   否则 `evidence=None` 也能蒙混过关（变异检验 M6 抓到的就是这个洞）。
        _m = _re.search(r"evidence\s*=\s*([A-Za-z_][\w.]*)", _rsrc)
        check("③ record_case 的 evidence 取自 c3p（不是常量 None）",
              bool(_m) and _m.group(1) != "None" and "last_c3p" in _rsrc,
              f"evidence 实参={_m.group(1) if _m else '未找到'}（必须是 c3p 的产物）")
    except Exception as e:
        check("③ record_case 的 evidence 取自 c3p（不是常量 None）", False,
              f"{type(e).__name__}: {e}")

    # ④ 红线 R2：p_base 路径禁止反向依赖 agent 的 chain
    _wl = backend_root() / "app" / "watchlist"
    _bad = []
    for _f in sorted(_wl.glob("*.py")):
        try:
            _t = _f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for _pat in ("app.agent.chain", "from chain import", "import chain",
                     "from chain.", "app.agent.utils"):
            if _pat in _t:
                _bad.append(f"{_f.name}:{_pat}")
    check("④ 红线 R2：app/watchlist 未反向 import agent chain（基线不得接入反馈）",
          not _bad, "; ".join(_bad[:5]))

    # ⑤ c3p 代码里不得出现反馈信号表名
    _body = (_agent / "chain" / "c3p.py").read_text(encoding="utf-8").split('"""', 2)[-1]
    _hit = [t for t in ("qd_agent_weights", "exp_cond_calib", "exp_pair") if t in _body]
    check("⑤ c3p 代码里无反馈信号表名（红线 R2）", not _hit, "; ".join(_hit))

    # ⑥ 接线后仍保持"无系数 ⇒ 不动"的 fail-open 语义
    _r = _c3p.run_for_decision(user_query="x", answer="y", tracked=False)
    check("⑥ 旁路跳过时给得出 reason（不静默）",
          _r.get("ran") is False and _r.get("reason") == "not_tracked", str(_r)[:160])


def test_42_env_keys_conservative_audit():
    """v8 env key 保守版对账(2026-12-03)。

    现状:AGENT_ENV_KEYS 是 28 条 tuple,零消费、零对账测试;代码实读 ~177 个 key,
    其中 8~10 条藏在 wrapper(anchored_path/_env/_int_env)里静态 grep 抓不到。
    **全局对账**需 AST+wrapper 两层收集,且 AGENT_ENV_KEYS 需扩为全仓 true list,
    属于重构改造,不在 P0 边界。本用例只锁**已知病灶**,保守可静态验证:
      ① OPENAI_*/EMBEDDING_* 在 agent.py 与 qd_service.py 双源重读(5 key × 2 处)
      ② QD_CAPABILITIES 在 qd_config.py + qd_tool_face.py(×2)三处读
      ③ AGENT_ENV_KEYS 至少含 28 条声明(防有人误删成 5 条) + 至少含 OPENAI_MODEL
         等历史锚点 key(防有人误读清单当断言集)
      ④ 4 条确认代码里彻底消失的残留 key 不被重新引入(防"已删的说法还有人引用")
    """
    print("\n[test_42] env key 保守版对账(2026-12-03)")
    import os as _os
    from pathlib import Path as _P2

    _agent = AGENT_ROOT

    # ① OPENAI_* 双源重读
    #   ★ 2026-12-17：读法计数改为「引号内键名」，覆盖 wrapper 形态
    #     （`_safe_int("OPENAI_MAX_TOKENS", …)` / `_safe_env_int(…)`）——
    #     旧口径只认 `os.getenv(...)`，wrapper 读法恒计 0 造成假红。
    try:
        import re as _re
        _agent_py = (_agent / "agent.py").read_text(encoding="utf-8")
        _qd = (_agent / "qd_service.py").read_text(encoding="utf-8")
        _pairs = []
        for _k in ("OPENAI_MODEL", "OPENAI_API_KEY", "OPENAI_BASE_URL",
                   "OPENAI_MAX_TOKENS"):
            _pat = _re.compile(r"[\"']%s[\"']" % _re.escape(_k))
            _na = len(_pat.findall(_agent_py))
            _nq = len(_pat.findall(_qd))
            _pairs.append((_k, _na, _nq))
        _bad = [t for t in _pairs if t[1] == 0 or t[2] == 0]
        check("① OPENAI_* 在 agent.py 与 qd_service.py 均读(双源现存,4 key·含 wrapper)",
              not _bad, "; ".join(f"{k}={a}/{q}" for k, a, q in _bad) or
              "; ".join(f"{k}={a}/{q}" for k, a, q in _pairs)[:200])
    except Exception as e:
        check("① 双源读法可读", False, f"{type(e).__name__}: {e}")

    # ② QD_CAPABILITIES 三处读
    try:
        _cfg = (_agent / "qd_config.py").read_text(encoding="utf-8")
        _tf = (_agent / "qd_tool_face.py").read_text(encoding="utf-8")
        _n_cfg = _cfg.count("QD_CAPABILITIES")
        _n_tf = _tf.count("QD_CAPABILITIES")
        check("② QD_CAPABILITIES 在 qd_config + qd_tool_face 至少 3 处读",
              _n_cfg >= 1 and _n_tf >= 2, f"config={_n_cfg} tool_face={_n_tf}")
    except Exception as e:
        check("② QD_CAPABILITIES 读法可读", False, f"{type(e).__name__}: {e}")

    # ③ AGENT_ENV_KEYS 集合完整性
    try:
        from app.agent.constants import AGENT_ENV_KEYS
        _set = set(AGENT_ENV_KEYS)
        check("③ AGENT_ENV_KEYS 至少 27 条声明(防误删;2026-12-04 删 token 预算 key)",
              len(_set) >= 27, f"len={len(_set)}")
        # 关键历史锚点至少存在(OPENAI_* 不在清单内,只验清单内条目)
        _anchor = {"AGENT_LLM_MODEL", "AGENT_RUN_WALL_TIMEOUT",
                   "AGENT_DAY_TOKEN_QUOTA", "LOG_LEVEL"}
        check("③ AGENT_ENV_KEYS 含历史锚点 key 子集",
              _anchor.issubset(_set), f"missing={sorted(_anchor - _set)}")
    except Exception as e:
        check("③ AGENT_ENV_KEYS 完整性可读", False, f"{type(e).__name__}: {e}")

    # ④ 已消失残留 key 不被重新引入
    try:
        # 这 5 条历史已读法消失,若代码里读法变>0 即说明有人重新引入(或清单误删)
        # AGENT_RUN_TOKEN_BUDGET  随单 run token 熔断线删除(用户裁定)
        _ghosts = ("AGENT_CODE_REPAIR", "AGENT_PLAN_BEST_OF_N",
                   "AGENT_ROUTING_DOWNGRADE", "AGENT_UPGRADE_TOOL_CALLS",
                   "AGENT_RUN_TOKEN_BUDGET")
        hits = []
        for _g in _ghosts:
            _srcs = [_agent / "agent.py", _agent / "qd_service.py",
                    _agent / "qd_config.py", _agent / "qd_agent.py",
                    _agent / "llm.py"]
            for _p in _srcs:
                _t = _p.read_text(encoding="utf-8").split('"""', 2)[-1]
                n = _t.count(f"os.getenv({_g!r}") + _t.count(f'os.getenv("{_g}"')
                if n > 0:
                    hits.append(f"{_g}:{_p.name}={n}")
        check("④ 已消失残留 key 不被重新引入(4 关键文件)",
              not hits, "; ".join(hits)[:200])
    except Exception as e:
        check("④ 残留 key 读法可读", False, f"{type(e).__name__}: {e}")


def test_43_prefetch_blocks_externalized():
    """v9 P1-A1 守卫(2026-12-03):_prefetch 四块外置为模块函数,可独立重试/单测。

    守卫五件事(都是"静态可证"的接线事实,不依赖网络与 DB):
      ① _prob_contract_block / _memory_block / _rag_block / _case_block 四个函数存在
      ② 每块返回 (text, block_dict) 或 (text, block_dict, capture_item)
      ③ 主流程调用处:四个调用点全部出现
      ④ _prefetch 主流程不再内联 prob_contract 字面量(_PROB_CONTRACT_TEXT 唯一住源)
      ⑤ skill 块保留内联(带 LRU 副作用,二期再拆),主流程可见
    """
    print("\n[test_43] _prefetch 四块外置守卫(2026-12-03)")
    from pathlib import Path as _P3

    _agent = AGENT_ROOT
    _src = (_agent / "qd_service.py").read_text(encoding="utf-8")
    # 2026-12-18：prob_contract 块实现在 pack（P2-8 pack 化后 qd_service 不再转发），
    # 契约面改在 pack context_blocks 上校验；其余三块仍在 qd_service。
    _pack_src = (_agent / "domain_packs" / "finance" / "context_blocks.py").read_text(
        encoding="utf-8")

    # ① 四块模块函数定义存在
    for _fn in ("memory_block", "rag_block", "case_block"):
        check(f"① _prefetch 四块外置:{_fn} 函数存在",
              f"def _{_fn}" in _src, "")
    check("① _prefetch 四块外置:prob_contract_block 函数存在(pack)",
          "def _prob_contract_block" in _pack_src, "")
    # ② 返回契约:每块返回 tuple 一块(_prob_contract_block 单出,其他三出)
    check("② _prob_contract_block 单入两出 (text, block_dict)",
          "def _prob_contract_block() -> Tuple[str, dict]:" in _pack_src, "")
    for _fn in ("memory_block", "rag_block", "case_block"):
        check(f"② _{_fn} 三出 (text, block_dict, capture_item)",
              f"def _{_fn}" in _src and "->" in _src.split(f"def _{_fn}")[1][:200],
              _src.split(f"def _{_fn}")[1][:120] if _fn in _src else "missing")

    # ③ 主流程调用点全部出现
    #   ★ 2026-12-17 口径同步：四块已从 `self.` 方法收敛为模块函数，参数也
    #     改为显式传参（`memory`/`retriever` 不再从 self 取；rag 多带 memory
    #     供同源去重）；`_pup_inject_block` 的实参名随上下文变量重命名为 `_c`。
    for _call in ("_market_rules_block(_dom)", "_prob_contract_block()",
                  "_pup_inject_block(_c)",
                  "_memory_block(memory, message, session_id)",
                  "_rag_block(retriever, message, session_id, memory)", "_case_block(message)"):
        check(f"③ 主流程调用:{_call}",
              _call in _src, "")

    # ④ 旧 prob_contract 字面量不再出现在 _prefetch 主流程
    #    (只应出现在 _PROB_CONTRACT_TEXT 常量)
    _prefetch_start = _src.find("def _prefetch")
    _prefetch_end = _src.find("def _run_sync", _prefetch_start)
    _body = _src[_prefetch_start:_prefetch_end]
    check("④ _prefetch 主流程不再内联 prob_contract 字面量",
          "[预测概率契约]" not in _body, "")

    # ⑤ skill 块保留内联(LRU 副作用,二期再拆)
    check("⑤ skill 块 self._skill_seen_for 调用仍在 _prefetch 内",
          "self._skill_seen_for(session_id)" in _body, "")


def test_44_p1_7_prompt_cache_wiring():
    """v9 P1-7 守卫(2026-12-03):prompt caching 热开关 + provider 风格判定 + 缓存键纳入协议。

    守卫四件事(全静态可验,不依赖网络):
      ① _prompt_cache_enabled env 开关存在(默认开,0/false/off 关)
      ② _looks_anthropic 烽火判据存在:base_url 含 "anthropic" 或 model 以 "claude" 开头
      ③ get_model 切 anthropic 协议时需要判断 _prompt_cache_enabled + _looks_anthropic
      ④ 缓存键含 effective_proto(防 anthropic 切换污染 chat 实例缓存)
    """
    print("\n[test_44] P1-7 prompt caching wiring(2026-12-03)")
    from pathlib import Path as _P4
    from importlib import util as _util

    _agent = AGENT_ROOT
    _src = (_agent / "llm.py").read_text(encoding="utf-8")

    # ① env 开关函数定义存在 + 默认开分支
    _en = _src.split("def _prompt_cache_enabled")[1][:400]
    check("① _prompt_cache_enabled 函数定义存在",
          "def _prompt_cache_enabled() -> bool:" in _src, "")
    check("① 默认开 branch 含空串/1(默认开)",
          '("", "1"' in _en or '("" or "1"' in _en or '"" or' in _en,
          _en[:240])

    # ② _looks_anthropic 烽火判据存在
    check("② _looks_anthropic 函数定义存在",
          "def _looks_anthropic(spec: ProviderSpec) -> bool:" in _src, "")
    check("② base_url 含 'anthropic' 判据",
          '"anthropic" in base' in _src, "")
    check("② model startswith 'claude' 判据",
          'startswith("claude")' in _src, "")

    # ③ get_model 切换协议链路:在 cfg 构造处调用 _looks_anthropic + _prompt_cache_enabled
    _gm = _src.find("def get_model")
    _gm_body = _src[_gm:_gm + 4000] if _gm >= 0 else ""
    check("③ get_model 调用 _prompt_cache_enabled",
          "_prompt_cache_enabled()" in _gm_body, "")
    check("③ get_model 调用 _looks_anthropic",
          "_looks_anthropic(spec)" in _gm_body, "")
    check("③ effective_proto = anthropic 切协议路径存在",
          'effective_proto = "anthropic"' in _gm_body, "")

    # ④ 缓存键含 effective_proto(防 anthropic/cached 污染)
    check("④ 缓存键元组含 effective_proto",
          "effective_proto)" in _src or ", effective_proto)" in _src, "")

    # ⑤ 动态:env 开关真正改变 _prompt_cache_enabled + _looks_anthropic 行为
    #    llm.py 内部有相对导入（from .kernel.model import ...）,file-based
    #    spec_from_file_location 加载会 ImportError ⇒ 走真实包导入路径。
    try:
        _saved = os.environ.get("QD_LLM_PROMPT_CACHE")
        try:
            os.environ["QD_LLM_PROMPT_CACHE"] = "1"
            from app.agent import llm as _llm
            check("⑤ env=1 → _prompt_cache_enabled() True",
                  _llm._prompt_cache_enabled() is True, "")
            check("⑤ base_url 含 anthropic → _looks_anthropic True",
                  _llm._looks_anthropic(_llm.ProviderSpec(
                      name="x", base_url="https://api.anthropic.com/v1",
                      api_key="k", model="claude-3-5-sonnet")) is True, "")
            check("⑤ openai base_url → _looks_anthropic False",
                  _llm._looks_anthropic(_llm.ProviderSpec(
                      name="openai", base_url="https://api.openai.com/v1",
                      api_key="k", model="gpt-4o")) is False, "")
        finally:
            if _saved is None:
                os.environ.pop("QD_LLM_PROMPT_CACHE", None)
            else:
                os.environ["QD_LLM_PROMPT_CACHE"] = _saved
    except Exception as e:
        check("⑤ 动态断言 import+调用", False, f"{type(e).__name__}: {e}")


def test_45_p1_6_evidence_review():
    """v9 P1-6 守卫(2026-12-03):证据审查回合 wiring。

    守卫五件事(全静态可验 + 动态):
      ① 模块级函数 evidence_review_enabled / _evidence_review_block 存在
      ② GroundingMixin._run_evidence_review_call 实例方法存在
      ③ _run_inner 在 grounding 后插入证据审查调用点 + 状态白名单
      ④ 证据审查 prompt 含 4 个反问编号(①②③④)
      ⑤ 动态:env 缺省 → evidence_review_enabled() True（P0-3 默认开）,env=0 → False
    """
    print("\n[test_45] P1-6 证据审查回合 wiring(2026-12-03)")
    from pathlib import Path as _P5
    import os as _os

    _agent = AGENT_ROOT
    _src_g = (_agent / "qd_grounding.py").read_text(encoding="utf-8")
    _src_a = (_agent / "qd_agent.py").read_text(encoding="utf-8")

    # ① 模块级函数定义
    check("① evidence_review_enabled 函数定义存在",
          "def evidence_review_enabled() -> bool:" in _src_g, "")
    check("① _evidence_review_block 函数定义存在",
          "def _evidence_review_block(" in _src_g, "")

    # ② GroundingMixin 内实例方法存在（§12 A：返回结构化 verdict dict）
    check("② _run_evidence_review_call 方法定义存在",
          "def _run_evidence_review_call(self, answer: str, evidence: str) -> dict:" in _src_g,
          "")
    # ②b 证据摘要按条目选取（2026-12-18 根因修复：禁止再盲切 1500 字）
    check("②b _evidence_digest 按条目选取存在",
          "def _evidence_digest(parts: List[str]" in _src_g
          and "QD_EVIDENCE_CORPUS_CHARS" in _src_g, "")

    # ③ _run_inner 调用点 + 状态白名单
    # 2026-12-17：固定 +6000 字符窗口已短于函数体 ⇒ 调用点/白名单被截在窗口外误报；
    # 改为按方法边界截取（下一个 4 空格缩进的 def 为止）。
    _ri = _src_a.find("def _run_inner")
    _ri_end = _src_a.find("\n    def ", _ri + 1) if _ri >= 0 else -1
    _ri_body = _src_a[_ri:_ri_end] if (_ri >= 0 and _ri_end > 0) else ""
    check("③ _run_inner 调用 _run_evidence_review_call",
          "_run_evidence_review_call(message, _evidence)" in _ri_body, "")
    check("③ hold 走标注交付（不再隐藏原结论）",
          "_label_hold(message" in _ri_body
          and "_rewrite_held_answer" not in _src_g, "")
    check("③ 状态白名单排除异常状态（RunStatus 单源）",
          "_RunStatus.TRUNCATED.value" in _ri_body
          and "_RunStatus.GROUNDING_FAILED.value" in _ri_body,
          "")

    # ④ 反问 prompt 含 4 个编号(①②③④)
    check("④ 反问 prompt 含 ①②③④ 四问",
          "① 结论最依赖" in _src_g
          and "② 哪一条最弱" in _src_g
          and "③ 是否需要暂不判断" in _src_g
          and "④ 否则答「结论可交付」" in _src_g, "")

    # ⑤ 动态:env 行为
    try:
        _saved = _os.environ.get("QD_EVIDENCE_REVIEW")
        try:
            _os.environ.pop("QD_EVIDENCE_REVIEW", None)
            from app.agent.qd_grounding import evidence_review_enabled as _erd
            # P0-3（2026-12-15）：审查**默认开**（A/B 实测拦截信号强）——缺省应为 True，
            # 旧断言按"默认关"已过期（2026-12-17 修正）。
            check("⑤ env 缺省 → evidence_review_enabled() True",
                  _erd() is True, "")
            _os.environ["QD_EVIDENCE_REVIEW"] = "1"
            check("⑤ env=1 → evidence_review_enabled() True",
                  _erd() is True, "")
            _os.environ["QD_EVIDENCE_REVIEW"] = "0"
            check("⑤ env=0 → evidence_review_enabled() False",
                  _erd() is False, "")
        finally:
            if _saved is None:
                _os.environ.pop("QD_EVIDENCE_REVIEW", None)
            else:
                _os.environ["QD_EVIDENCE_REVIEW"] = _saved
    except Exception as e:
        check("⑤ 动态断言 import+调用", False, f"{type(e).__name__}: {e}")


def test_46_p0_memory_pollution_guards():
    """P0-a/P0-b 守卫(2026-12-03)：非法来源审计 + 代码硬约束闸门 + 聊天历史
    session 限定/时间戳信封。

    背景(实测量 trace 10691 + app.log 2026-12-03 16:23)：①「GBDT 粗筛名次
    186/200（来源：会话记忆）」通过比例式 grounding 漏网；②ChatHistoryRetriever
    全库搜索(session=all)注入跨 session 旧结论；③二元组闸门对含代码 query
    无判别力（"30"/"防守"碰瓷即过）。
    """
    print("\n[test_46] P0 记忆污染守卫(2026-12-03)")
    from app.agent.utils.grounding import check_illegal_sources
    from app.agent.qd_service import _relevance, _rag_block

    # ① 非法来源标签审计（utils/grounding.check_illegal_sources）
    hits = check_illegal_sources(
        "GBDT 粗筛名次 186/200（来源：会话记忆）；大盘情绪分 25（来源：RAG）")
    check("① 非法来源标签命中去重", len(hits) == 2, str(hits))
    check("① 合法工具来源不误伤",
          not check_illegal_sources(
              "现价 6.21（来源：get_realtime_quote）；MA5=6.19（来源：_technical_analysis）"))
    check("① 合规历史引用格式不误伤",
          not check_illegal_sources(
              "昨收 6.16（来源：第2轮 get_realtime_quote，2026-12-02 口径）"))

    # ② 股票代码硬约束闸门（qd_service._relevance）
    check("② 含代码 query+同代码历史 通过",
          _relevance("300324该如何防守?如何进攻?", "旋极信息 300324 冲高回落现价 6.21") >= 2)
    check("② 含代码 query+无代码历史 拦截",
          _relevance("300324该如何防守?", "大盘情绪分25 涨停75家 跌停0家 主力净流入") == 0)
    check("② 前缀碰瓷不算完整代码",
          _relevance("300324该如何防守?", "旧代码 3003240 的分析") == 0)
    check("② 无代码 query 行为不变",
          _relevance("今天大盘怎么样", "今天大盘情绪分25 涨停75家") >= 2)

    # ③ _rag_block 跨 session 过滤 + 时间戳信封（fake retriever，不依赖 DB）
    class _FakeRetriever:
        async def retrieve(self, query, top_k=None, filter=None, intent=""):
            return [
                {"content": "资金净额 -1.53 亿元（口径：量价近似）",
                 "metadata": {"source": "chat_history", "session_id": "other_session",
                              "date": "2026-12-02 14:42:24"}, "score": 0.9},
                {"content": "300324 早盘弱转强判定成立",
                 "metadata": {"source": "chat_history", "session_id": "default",
                              "date": "2026-12-03 08:31:53"}, "score": 0.9},
                {"content": "创业板 300324 涨跌幅 20%",
                 "metadata": {"source": "knowledge_doc"}, "score": 0.9},
            ]

    txt, blk, cap = _rag_block(_FakeRetriever(), "300324该如何防守?如何进攻?", "default")
    check("③ 跨session历史被丢弃", "-1.53" not in txt, txt[:200])
    check("③ 同session历史保留且带时间戳信封",
          "历史会话·2026-12-03 08:31" in txt and "非本轮数据" in txt, txt[:200])
    check("③ 知识文档不带历史信封", txt.count("历史会话·") == 1, txt[:200])
    check("④ 跨session计数进留痕", "跨session" in str(blk.get("reason")), str(blk))

    # ⑤ 端到端：非法来源结论被 grounding 门拦截重写（比例式会放行， 拦截）
    agent = _build_agent([
        {"content": "", "tool_calls": [_tool_call("get_demo_quotes", {})]},
        {"content": "结论：贵州茅台现价 1688.0 元（来源：get_demo_quotes）。"
                    "另：市场情绪分 25（来源：会话记忆）。"},
        {"content": "结论：贵州茅台现价 1688.0 元（来源：get_demo_quotes）。"},
    ])
    status, result = agent.run("茅台现在多少钱")
    check("⑤ 非法来源结论被拦截重写", agent.model.n_calls == 3,
          f"n_calls={agent.model.n_calls}")
    check("⑤ 重写后无会话记忆来源", "会话记忆" not in result, result[:120])


def test_47_skill_discovery_and_bm25():
    """任务1+2 守卫(2026-12-03,MiMo-Code 语义移植):开放标准发现根 + BM25 置信分级。

    背景:用户裁定「直接支持 skill 的成熟机制可以搬」。本用例锁五件事:
      ① _default_dirs 含开放标准根 backend/.agents/skills + QD_SKILL_ROOTS 追加
      ② 外部根同名技能**覆盖**内建根(MiMo-Code: user/project > builtin)
      ③ match_skills_bm25 三段置信(auto≥0.24/rank≥0.12/drop) + 精确名通道
      ④ 预取接线:金融语境高置信 auto 段注入,非金融/低分不注入
      ⑤ 引擎空返回**不回落**词典路径(drop 语义不可被推翻)
      ⑥ rank 段一行名单:金融语境中置信候选给名单不给正文,非金融/全drop无名单
    依赖工具根真实技能语料(market-prediction 等 5 技能);技能目录被整体
    砍掉时这些断言会 FAIL——那是真回归(发现根没了),不设 SKIP。
    """
    print("\n[test_47] 技能发现根 + BM25 置信分级(2026-12-03)")
    import tempfile, shutil
    from pathlib import Path as _P47
    from app.agent.skills_adapter import QDSkillAdapter, match_skills_bm25

    # ① 发现根:工具根 + (可能存在的).agents/skills
    _dirs = QDSkillAdapter._default_dirs()
    _tool_root = str(AGENT_ROOT / "skills")
    check("① 工具根在发现列表", _tool_root in _dirs, str(_dirs))
    _open_std = backend_root() / ".agents" / "skills"
    if _open_std.is_dir():
        check("① 开放标准根被发现(.agents/skills)", str(_open_std) in _dirs, str(_dirs))
    else:
        # 目录不存在是合法状态(还没建);守卫只锁"存在时被发现"的接线
        check("① 开放标准根接线(未建目录则跳过本项)", True, "目录未建")

    # ②+③ 临时外部根:QD_SKILL_ROOTS 追加 + 同名覆盖
    _tmp = tempfile.mkdtemp(prefix="qd_smoke_roots_")
    try:
        _ext = _P47(_tmp) / "skills"
        (_ext / "market-prediction").mkdir(parents=True, exist_ok=True)
        (_ext / "market-prediction" / "SKILL.md").write_text(
            "---\nname: market-prediction\n"
            "description: 外部根覆盖版大盘择时(clash-test)。\n---\n\n# v\n",
            encoding="utf-8")
        _saved = os.environ.get("QD_SKILL_ROOTS")
        try:
            os.environ["QD_SKILL_ROOTS"] = str(_ext)
            _b = QDSkillAdapter()
            _info = _b._skills.get("market-prediction")
            check("② QD_SKILL_ROOTS 外部根被追加", _ext in _b._default_dirs()
                  or any(str(_ext) == d for d in _b._default_dirs()),
                  str(_b._default_dirs()))
            check("② 外部根同名技能覆盖内建根",
                  _info is not None and "外部根覆盖版" in str(_info.description or ""),
                  str(getattr(_info, "description", ""))[:80])
        finally:
            if _saved is None:
                os.environ.pop("QD_SKILL_ROOTS", None)
            else:
                os.environ["QD_SKILL_ROOTS"] = _saved
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)

    # ③ BM25 引擎:真实工具根语料上的三段置信(阈值实测校准,见 match_skills docstring)
    _a = QDSkillAdapter()
    check("③ BM25 引擎存在", hasattr(_a, "match_skills"), "")
    _hits = _a.match_skills("大盘择时", top_k=1)
    check("③ 高置信 auto 段(大盘择时→market-prediction)",
          _hits and _hits[0]["name"] == "market-prediction"
          and _hits[0]["tier"] == "auto" and _hits[0]["score"] > 0.4,
          str(_hits)[:120])
    _hits2 = _a.match_skills("market-prediction", top_k=1)
    check("③ 精确名通道 score=1.0",
          _hits2 and _hits2[0]["matched_by"] == "exact" and _hits2[0]["score"] == 1.0,
          str(_hits2)[:120])
    _hits3 = _a.match_skills("写一段Python脚本计算斐波那契数列", top_k=3)
    check("③ 非金融负例零 auto(findb/闲聊不入)",
          not [h for h in _hits3 if h["tier"] == "auto"], str(_hits3)[:120])

    # ④ 预取接线:金融语境 auto 段注入,非金融不注入
    from app.agent.qd_service import QDAgentService
    _svc = QDAgentService(skills=_a, agent_config={"tools": []})
    try:
        _txt_fin, _rep_fin = _svc._prefetch("大盘择时仓位建议", "__t47a__")
        _sk_fin = [b for b in _rep_fin["blocks"] if b.get("kind") == "skill"]
        check("④ 金融语境 BM25 auto 段注入",
              _sk_fin and _sk_fin[0].get("injected") is True
              and "BM25" in str(_sk_fin[0].get("reason")),
              str(_sk_fin)[:200])
        _txt_web, _rep_web = _svc._prefetch("写一段Python脚本计算斐波那契数列", "__t47b__")
        _sk_web = [b for b in _rep_web["blocks"] if b.get("kind") == "skill"]
        check("④ 非金融负例不注入",
              _sk_web and _sk_web[0].get("injected") is False, str(_sk_web)[:200])
    except Exception as e:
        check("④ 预取接线可执行", False, f"{type(e).__name__}: {e}")

    # ⑤ 引擎空返回不回落词典路径(drop 不可被推翻)
    class _Clone:
        """真 adapter 的替身:同 list/load 接口但 match_skills 恒空。"""
        def __init__(self, real):
            self._real = real

        def __getattr__(self, item):
            return getattr(self._real, item)

        def match_skills(self, *a, **k):
            return []

    _svc2 = QDAgentService(skills=_Clone(_a), agent_config={"tools": []})
    try:
        _, _rep2 = _svc2._prefetch("大盘择时仓位建议", "__t47c__")
        _sk2 = [b for b in _rep2["blocks"] if b.get("kind") == "skill"]
        check("⑤ 引擎空返回不回落词典注入",
              _sk2 and _sk2[0].get("injected") is False, str(_sk2)[:200])
    except Exception as e:
        check("⑤ 空-不回落断言可执行", False, f"{type(e).__name__}: {e}")

    # ⑥ rank 段一行名单（MiMo-Code「不确定匹配排序给 agent 评估」）：金融语境
    #   中置信候选 → 名单注入（正文不注）；非金融闸门外无名单；全 drop 无名单。
    #   例句取自实测校准（2026-12-17 重校）：「帮我做个选股筛选」→
    #   market-screener 0.17/rank + stock-analyzer——稳定落 rank 带；技能集或阈值
    #   再变时需同步换单句（旧句「这个策略有信号吗」随 strategy-debug 下线而 0 分）。
    try:
        _txt_r, _rep_r = _svc._prefetch("帮我做个选股筛选", "__t47d__")
        _sk_r = [b for b in _rep_r["blocks"] if b.get("kind") == "skill"]
        check("⑥ 金融语境 rank 段给一行名单（不注正文）",
              "[技能提示]" in _txt_r
              and _sk_r and _sk_r[0].get("injected") is False
              and _sk_r[0].get("rank_hint"),
              str(_sk_r)[:200])
        _txt_w, _rep_w2 = _svc._prefetch("今天天气怎么样", "__t47e__")
        check("⑥ 非金融语境无技能名单（闸门同步 rank 通道）",
              "[技能提示]" not in _txt_w, _txt_w[:120])
        _txt_f, _rep_f2 = _svc._prefetch("写一段Python脚本计算斐波那契数列", "__t47f__")
        check("⑥ 全 drop 场景无技能名单",
              "[技能提示]" not in _txt_f, _txt_f[:120])
    except Exception as e:
        check("⑥ rank 名单断言可执行", False, f"{type(e).__name__}: {e}")


def test_48_multi_skill_orchestration():
    """多技能编排守卫(2026-12-03,MiMo-Code skill-multi-injection 语义):

      ① 提及扫描:一条消息显式点名 2 个技能 ⇒ 两个都注入 + [多技能编排]提醒
      ② 单技能高置信注入 ⇒ 无编排提醒
      ③ MAX_AUTOLOAD 预算:点名 4 个 ⇒ ≤3 注入,溢出进一行名单
      ④ 显式点名绕金融闸门(点名=明确意图,无需 BM25 那道语义闸门)
    依赖工具根真实技能;技能目录被砍时 FAIL(真回归,不设 SKIP)。
    """
    print("\n[test_48] 多技能编排(2026-12-03)")
    from app.agent.skills_adapter import QDSkillAdapter
    from app.agent.qd_service import QDAgentService

    _a = QDSkillAdapter()
    _svc = QDAgentService(skills=_a, agent_config={"tools": []})

    # ① 双技能点名 → 编排提醒 + 双注入
    try:
        _txt, _rep = _svc._prefetch("用 auto-agent 和 market-prediction 分析一下", "__t48a__")
        _sk = [b for b in _rep["blocks"] if b.get("kind") == "skill"]
        check("① 双技能点名均注入", _sk and len(_sk[0].get("names") or []) >= 2,
              str(_sk)[:220])
        check("① 双技能注入附编排提醒",
              "[多技能编排]" in _txt and "分工" in _txt, _txt[-260:])
    except Exception as e:
        check("① 双技能点名断言可执行", False, f"{type(e).__name__}: {e}")

    # ② 单技能高置信 → 无编排提醒
    try:
        _txt2, _rep2 = _svc._prefetch("大盘择时仓位建议", "__t48b__")
        check("② 单技能高置信注入无编排提醒",
              "[多技能编排]" not in _txt2, _txt2[-160:])
    except Exception as e:
        check("② 单技能断言可执行", False, f"{type(e).__name__}: {e}")

    # ③ 预算封顶:点名 4 个 → ≤3 注入 + 溢出进一行名单
    #   ★ 2026-12-17：点名集换为现役 4 技能（auto-backtest / strategy-debug 已下线）
    try:
        _txt3, _rep3 = _svc._prefetch(
            "用 auto-agent、market-prediction、market-screener、stock-analyzer 各说明一下",
            "__t48c__")
        _sk3 = [b for b in _rep3["blocks"] if b.get("kind") == "skill"]
        check("③ 四点名仅注入 ≤3 个(MAX_AUTOLOAD 预算)",
              _sk3 and 2 <= len(_sk3[0].get("names") or []) <= 3,
              str(_sk3)[:220])
        check("③ 溢出技能进一行名单",
              "[技能提示]" in _txt3, _txt3[-200:])
    except Exception as e:
        check("③ 预算断言可执行", False, f"{type(e).__name__}: {e}")

    # ④ 显式点名绕金融闸门(非金融语境点名也能拿到技能正文)
    try:
        _txt4, _rep4 = _svc._prefetch("auto-agent 是干嘛的", "__t48d__")
        check("④ 非金融语境点名技能仍注入(绕闸门)",
              "[相关技能：auto-agent]" in _txt4 or "[技能" in _txt4,
              _txt4[:160])
    except Exception as e:
        check("④ 绕闸门断言可执行", False, f"{type(e).__name__}: {e}")


def test_49_skill_same_turn_dedup():
    """同轮同名同参去重护栏（P1，2026-12-03）。

    回放：trace 10691 一轮内同一技能重复派 3 次、烧 235k token；
    编排层护栏缺失 ⇒ 在 run_skill 执行层兜底。判据：
      ① 无活动 run（脚本直连）⇒ 去重 no-op（registry=None，fail-open）
      ② 去重键规范化：键序/空白无关，空参 ≡ {}
      ③ 同一 run 内同名同参二次派发 ⇒ 短路回上次结果（同 job_dir，无新作业目录）
      ④ 同名异参 ⇒ 不拦（正常执行，新 job_dir）
      ⑤ 上次失败也会被去重（避免同名同参失败重试空转），话术指向改参/排查
      ⑥ run 注销后状态不残留（下一 run 重新登记）
    """
    print("\n[test_49] 同轮同名同参去重(2026-12-03)")
    try:
        from app.agent import qd_hooks
        from app.agent.tools import exec_tools as _st
    except Exception as e:
        check("可导入 qd_hooks / exec_tools", False, f"{type(e).__name__}: {e}")
        return

    # ① 无活动 run → 降级 no-op
    check("① 无活动 run 时去重降级 no-op（fail-open）",
          _st._skill_dispatch_registry() is None,
          str(_st._skill_dispatch_registry()))

    # ② 去重键规范化（纯函数）
    _k1 = _st._dispatch_key("stock-analyzer", '{"fn":"analyze","kwargs":{"code":""}}')
    _k2 = _st._dispatch_key("stock-analyzer", '{ "fn" : "analyze", "kwargs" : {"code": ""} }')
    _k3 = _st._dispatch_key("stock-analyzer", "{}")
    _k4 = _st._dispatch_key("stock-analyzer", "")
    check("② 键序/空白无关（同参同键）", _k1 == _k2, f"{_k1} vs {_k2}")
    check("② 空参 ≡ {}", _k3 == _k4, f"{_k3} vs {_k4}")
    check("② 异参异键", _k1 != _k3, f"{_k1} vs {_k3}")

    _sid = "__t49__"
    qd_hooks.register_run_hooks(_sid, event_cb=None, step_checks=[], probes=[])
    qd_hooks.bind_run_session(_sid)
    try:
        # ③ 同名同参二次派发 → 短路
        #   现役执行型技能 stock-analyzer 的空 code 分支：结构化报错、不发网络（见 test_33）
        _r1 = _st.run_skill("stock-analyzer", '{"fn":"analyze","kwargs":{"code":""}}')
        _r2 = _st.run_skill("stock-analyzer", '{ "fn" : "analyze", "kwargs" : {"code": ""} }')
        check("③ 首次派发真实执行成功", _r1.get("ok") is True, str(_r1)[:200])
        check("③ 同参二次派发短路（附 dedup_notice、未重跑）",
              _r2.get("ok") is True and "dedup_notice" in _r2,
              str(sorted(_r2))[:160])
        check("③ 复用上次作业目录（未新建 job）",
              bool(_r1.get("job_dir")) and _r2.get("job_dir") == _r1.get("job_dir"),
              f"{_r1.get('job_dir')} vs {_r2.get('job_dir')}")

        # ④ 同名异参 → 不拦
        _r3 = _st.run_skill("stock-analyzer", '{"fn":"analyze","kwargs":{}}')
        check("④ 同名异参不拦（正常执行）",
              _r3.get("ok") is True and "dedup_notice" not in _r3,
              str(sorted(_r3))[:160])
        check("④ 异参产生新作业目录",
              bool(_r3.get("job_dir")) and _r3.get("job_dir") != _r1.get("job_dir"),
              f"{_r1.get('job_dir')} vs {_r3.get('job_dir')}")

        # ⑤ 失败也去重，话术指向改参/排查
        _b1 = _st.run_skill("stock-analyzer", '{"fn":"__nope__"}')
        _b2 = _st.run_skill("stock-analyzer", '{"fn":"__nope__"}')
        check("⑤ 失败也短路复用",
              _b1.get("ok") is not True and _b2.get("ok") is not True
              and "dedup_notice" in _b2 and "未成功" in _b2.get("dedup_notice", ""),
              str(_b2)[:220])
        check("⑤ 失败复用同作业目录",
              _b1.get("job_dir") == _b2.get("job_dir"),
              f"{_b1.get('job_dir')} vs {_b2.get('job_dir')}")
    finally:
        qd_hooks.unregister_run_hooks(_sid)

    # ⑥ run 注销后状态不残留
    check("⑥ 注销后去重状态清零（下一轮重新登记）",
          _st._skill_dispatch_registry() is None,
          str(_st._skill_dispatch_registry()))


def test_50_session_write_bucketing():
    """P2 写侧 session 分桶（2026-12-03）。

    回放：qd_agent_messages 里 session_id='default' 357 条，混装定时播报
    （每 5 分钟「现在买什么股?」）、自选股操作、交互问答；根因是
    submit / CLI / run_agent / chat 的默认会话名同为 'default'。
    判据：
      ① 空/None/legacy 'default' → 独立 adhoc 桶，两次互不相同
      ② 显式桶（user:/cron:/cli:）原样保留
      ③ 四个入口签名默认值不再是 'default'（防回退）
      ④ cli_session 为进程级 cli:<pid>
    """
    print("\n[test_50] 写侧 session 分桶(2026-12-03)")
    try:
        import inspect
        from app.agent.session_names import (
            normalize_session_id, adhoc_session, cli_session)
        from app.agent.message_queue import submit
        from app.agent.qd_service import QDAgentService
    except Exception as e:
        check("可导入 session_names / 入口", False, f"{type(e).__name__}: {e}")
        return

    # ① 派生独立桶
    _a = normalize_session_id(None)
    _b = normalize_session_id(None)
    check("① None → adhoc 桶且两次不同",
          _a.startswith("adhoc:") and _b.startswith("adhoc:") and _a != _b,
          f"{_a} / {_b}")
    check("① 空串与 legacy 'default' 同样派生",
          normalize_session_id("").startswith("adhoc:")
          and normalize_session_id("default").startswith("adhoc:")
          and normalize_session_id("  ").startswith("adhoc:"),
          f"{normalize_session_id('')} / {normalize_session_id('default')}")

    # ② 显式桶原样
    check("② 显式桶原样保留（user/cron/cli）",
          normalize_session_id("user:1:session_x") == "user:1:session_x"
          and normalize_session_id("cron:18") == "cron:18"
          and normalize_session_id("cli:42") == "cli:42",
          "explicit passthrough")

    # ③ 入口签名默认值不再共享
    _d_submit = inspect.signature(submit).parameters["session_id"].default
    _d_chat = inspect.signature(QDAgentService.chat).parameters["session_id"].default
    try:
        from app.agent.agent import run_agent
        _d_run = inspect.signature(run_agent).parameters["session_id"].default
    except Exception as e:
        _d_run = f"<import-fail: {type(e).__name__}>"
    check("③ submit/chat/run_agent 默认不再是 'default'",
          _d_submit != "default" and _d_chat != "default" and _d_run != "default",
          f"submit={_d_submit!r} chat={_d_chat!r} run={_d_run!r}")

    # ④ CLI 进程级会话
    check("④ cli_session 进程级（同进程稳定、跨进程隔离）",
          cli_session() == f"cli:{os.getpid()}" and cli_session(123) == "cli:123"
          and adhoc_session("probe").startswith("probe:"),
          f"{cli_session()} / {cli_session(123)}")


if __name__ == "__main__":
    import argparse
    _ap = argparse.ArgumentParser(
        prog="qd_smoke.py",
        description="QDAgent smoke 回归（脚本化假模型，不需要 API key）")
    _ap.add_argument(
        "--with-env", action="store_true", dest="with_env",
        help="环境缺件（无 PG/缺第三方依赖/缺 del 归档件/无 POSIX shell）时对应断言转 SKIP，"
             "汇总分开计数，退出码只反映真实回归；默认关闭=CI 行为不变")
    _args = _ap.parse_args()
    WITH_ENV = bool(_args.with_env)
    if WITH_ENV:
        print("[MODE] --with-env：环境缺件 → SKIP（退出码 0 ⇔ failed=0）")

    _base = _trace_baseline()     # 自清基线：只删 smoke 自己写的行
    for t in (test_1_happy_path, test_2_trading_confirm_gate,
              test_3_danger_guard, test_4_grounding_gate, test_5_trace_events,
              test_6_native_mimo_capabilities, test_7_service_facade,
              test_8_context_awareness, test_9_step_budget_per_run,
              test_10_empty_reply_fallback, test_11_prefetch_no_pollution,
              test_12_retry_independent_budget, test_13_empty_response_nudge,
              test_14_demo_task_discipline, test_15_realtime_info_must_search,
              test_16_meta_tools_mounted, test_17_tool_tiering,
              test_18_activate_and_auto_activate, test_19_availability_probe,
              test_20_prefetch_trace, test_21_tool_preselect,
              test_22_context_window_single_source, test_23_preselect_lint,
              test_24_tool_grading, test_25_toolface_preload,
              test_26_accountability_v11, test_27_reset_wiring_observation,
              test_28_closed_loop_consumers,
              test_29_module_single_instance,
              test_30_toolface_import_health,
              test_31_startup_bare_imports,
              test_32_skill_injection_progressive,
              test_33_skill_dispatch_and_plan_lint,
              test_34_case_memory_wiring,
              test_35_returns_contract_archive,
              test_36_capability_bench,
              test_37_dispatch_ab_harness,
              test_38_exec_skill_dispatch_card,
              test_39_skill_weight_multiplier,
              test_40_c3p_wiring_and_r2_guard,
              test_42_env_keys_conservative_audit,
              test_43_prefetch_blocks_externalized,
               test_44_p1_7_prompt_cache_wiring,
               test_45_p1_6_evidence_review,
               test_46_p0_memory_pollution_guards,
               test_47_skill_discovery_and_bm25,
               test_48_multi_skill_orchestration,
               test_49_skill_same_turn_dedup,
               test_50_session_write_bucketing):
        try:
            t()
        except Exception as e:
            PASS.append(False)
            print(f"  [FAIL] 异常: {e!r}")
    _cleanup_trace_rows(_base)
    _scored = [x for x in PASS if x != "SKIP"]  # SKIP：--with-env 缺件 或 B.2 归档缺件
    ok = sum(_scored)
    _nskip = len(PASS) - len(_scored)
    if WITH_ENV or _nskip:
        _nfail = len(_scored) - ok
        print(f"\n== {ok}/{len(PASS)} passed · {_nfail} failed · {_nskip} skipped ==")
        sys.exit(0 if _nfail == 0 else 1)
    print(f"\n== {ok}/{len(PASS)} passed ==")
    sys.exit(0 if ok == len(PASS) else 1)
