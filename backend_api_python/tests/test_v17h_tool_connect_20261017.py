# -*- coding: utf-8 -*-
"""T7 接线守卫：tool_connect 状态机 + 分层派生 + 快照验收字段（2026-10-17）。

背景：`tmp/t7_improvement_gaps_20261017.md` G1–G7。T7 方案（§8.3/§8.6）要求
tool_connect 三态开关是**被消费的**配置底座；改造前它是零调用方的裸读口，
改 `QD_TOOL_CONNECT` 对工具面零效果。本文件锁四件事：

  ① 非法 state 值必须 fail-loud（ERROR + 登记），不得静默兜底成 resident；
  ② 三分组（core/on_demand/disabled）由 tool_connect 派生，disabled 工具
     从面/目录消失但**仍在注册表**（execute_action 回退可救，§8.3）；
  ③ 默认 env 下派生结果与改造前逐位一致（回归铁律）；
  ④ `tool_face_snapshot` 带 §8.6 验收字段（connect_state_counts/disabled_count/
     deferred_count/connect_invalid），口径可对账。

测试范式沿用 已归档的 qd_agent_split 测试的 `_tier_self`（写法保留作历史参考）（ToolFaceService
stand + 假注册表），不建真 agent（免模型/网络冷启动）。
"""
from __future__ import annotations

import ast
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parents[1]
QD_CONFIG = BACKEND / "app" / "agent" / "qd_config.py"
QD_TOOL_FACE = BACKEND / "app" / "agent" / "qd_tool_face.py"
TRACE_COLLECTOR = BACKEND / "app" / "agent" / "qd_sdk" / "tracing.py"


# ── stand 范式（与 v6 分层测试同款）────────────────────────────────────

def _def(name: str) -> dict:
    return {"function": {"name": name, "description": f"[test] {name}",
                         "parameters": {"properties": {}, "type": "object"}}}


class _Reg:
    """假注册表：list_tools/get/get_function_definitions 三件。"""

    def __init__(self, tools: dict):
        self._t = tools

    def list_tools(self):
        return list(self._t)

    def get(self, n):
        return self._t[n]

    def get_function_definitions(self):
        return [_def(n) for n in self._t]


def _face_stand(tools: dict, *, on_demand=(), extra_core=()) -> object:
    """ToolFaceService stand：config 用 SimpleNamespace（显式口径，不读 env 默认）。"""
    from app.agent.qd_tool_face import ToolFaceService

    class _S:
        pass

    s = _S()
    s.tool_registry = _Reg(tools)
    s.config = SimpleNamespace(
        on_demand_tools=list(on_demand), extra_core_tools=list(extra_core),
        tool_tier_mode="tiered", max_active_domain_tools=12)
    s._activated = []          # 真实 agent 在 __init__ 初始化（activate/FIFO 读它）
    s._tool_face = ToolFaceService(s)
    return s


def _fn_tools(*specs):
    """specs: (name, domain)；mimo 原生用 object()（非 FnToolAdapter）。"""
    from app.agent.tools._fn_adapter import FnToolAdapter

    def _f() -> str:
        """[test] 占位。"""
        return ""

    out = {}
    for name, dom in specs:
        out[name] = object() if dom is None else FnToolAdapter(_f, domain=dom)
    return out


@pytest.fixture(autouse=True)
def _clean_connect_env(monkeypatch):
    """每个用例从"无 T7 env"的干净态开始；invalid 登记表逐例重置（进程级 set）。"""
    for var in ("QD_TOOL_CONNECT", "QD_ON_DEMAND_TOOLS"):
        monkeypatch.delenv(var, raising=False)
    from app.agent import qd_config
    # raising=False：属性尚未实现时让红落在**断言**上（功能缺失的红），
    # 而不是 fixture setup 报错（那是测试写坏的红，两者要分开看）。
    monkeypatch.setattr(qd_config, "_TOOL_CONNECT_INVALID", set(), raising=False)
    yield


# ── ① fail-loud（G4）──────────────────────────────────────────────────

def test_invalid_state_is_loud_not_silent(caplog):
    """非法 state 必须留痕：ERROR 日志 + invalid 登记；行为保持 resident 但不静默。"""
    from app.agent import qd_config

    monkeypatch_env = {"QD_TOOL_CONNECT": "x=defered"}
    import os
    old = os.environ.get("QD_TOOL_CONNECT")
    os.environ.update(monkeypatch_env)
    try:
        with caplog.at_level(logging.ERROR, logger="app.agent.qd_config"):
            assert qd_config.tool_connect("x") == "resident", "非法条被忽略后回落派生"
        assert any("defered" in r.message or "x=defered" in r.message
                   for r in caplog.records), "非法 state 必须打 ERROR 日志"
        assert "x=defered" in qd_config.tool_connect_invalid(), \
            "非法条必须登记进 tool_connect_invalid() 供快照/审计"
    finally:
        if old is None:
            os.environ.pop("QD_TOOL_CONNECT", None)
        else:
            os.environ["QD_TOOL_CONNECT"] = old


def test_valid_states_roundtrip(monkeypatch):
    """三态（+大小写/空格容差）正常往返。"""
    from app.agent import qd_config

    monkeypatch.setenv("QD_TOOL_CONNECT", "a=disabled; b = DEFERRED ;c=resident")
    assert qd_config.tool_connect("a") == "disabled"
    assert qd_config.tool_connect("b") == "deferred"
    assert qd_config.tool_connect("c") == "resident"


def test_default_derivation_unchanged(monkeypatch):
    """无 env 时的派生口径：on_demand 默认名单 ⇒ deferred；其余 resident。

    ★ `QD_ON_DEMAND_TOOLS=""` 必须与 `QDAgentConfig.default_factory` 同口径
    （空串 ⇒ 代码默认 8 个，不是空集）——旧读口 None-vs-"" 双语义是 G1 的病根。
    """
    from app.agent import qd_config

    assert qd_config.tool_connect("run_skill") == "deferred"
    assert qd_config.tool_connect("edit") == "deferred"
    assert qd_config.tool_connect("get_realtime_quote") == "resident"
    monkeypatch.setenv("QD_ON_DEMAND_TOOLS", "")
    assert qd_config.tool_connect("edit") == "deferred", \
        "空串 env 必须回落到代码默认名单（与 config.default_factory 一致）"
    monkeypatch.setenv("QD_ON_DEMAND_TOOLS", "get_realtime_quote")
    assert qd_config.tool_connect("get_realtime_quote") == "deferred"
    assert qd_config.tool_connect("edit") == "resident"


# ── ② 三分组派生（G1）─────────────────────────────────────────────────

def test_disabled_excluded_but_registered(monkeypatch):
    """disabled：面/目录消失，但注册表与 defs 仍在（回退可救）。"""
    s = _face_stand(_fn_tools(("fin_tool", "finance"), ("meta_tool", "common")))
    monkeypatch.setenv("QD_TOOL_CONNECT", "fin_tool=disabled")
    s._tool_face._sync_tool_tiers()
    assert "fin_tool" not in s._core_names and "fin_tool" not in s._on_demand_names
    assert "fin_tool" in s._disabled_names, s._disabled_names
    assert "fin_tool" in s._defs_by_name, "defs 快照必须保留（execute_action 回退放行）"
    assert "fin_tool" not in s._tool_face._active_tool_definitions()
    assert "fin_tool" not in s._tool_face._deferred_names(), "目录（延迟层名单）不得出现 disabled"
    # meta 不受影响
    assert "meta_tool" in s._core_names


def test_ast_partition_consumes_tool_connect():
    """AST 不变量：_partition_tools 必须消费 tool_connect_overrides。

    防"好心改回去"——退回裸读 config.on_demand_tools 就是 G1 哑炮重现
    （改 QD_TOOL_CONNECT 零效果）。
    """
    src = QD_TOOL_FACE.read_text(encoding="utf-8")
    tree = ast.parse(src)
    nodes = list(tree.body)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            nodes.extend(node.body)
    fn = next((n for n in nodes
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name == "_partition_tools"), None)
    assert fn is not None, "qd_tool_face.py 找不到 _partition_tools（T7 接线方法）"
    body = ast.unparse(fn)
    assert "tool_connect_overrides" in body, (
        "_partition_tools 必须经 tool_connect_overrides 派生——"
        "禁止退回裸读 config.on_demand_tools（G1 零消费方事故）")


# ── ④ 快照验收字段（G5）───────────────────────────────────────────────


def test_snapshot_invalid_surfaced(monkeypatch):
    """非法 state 必须透出到快照（审计可见），不是只藏在日志里。"""
    from app.agent.qd_sdk.tracing import tool_face_snapshot

    s = _face_stand(_fn_tools(("fin_tool", "finance")))
    monkeypatch.setenv("QD_TOOL_CONNECT", "fin_tool=disable")
    s._tool_face._sync_tool_tiers()
    snap = tool_face_snapshot(s)
    assert "fin_tool=disable" in snap["connect_invalid"], snap


# ── ⑤ 四旋钮对账（F17 / A5 / G5）───────────────────────────────────────


def test_no_meta_domain_in_tiering():
    """F17 反转（2026-12-22 去元工具表）：不许再有 meta 域这个分层档位。

    原断言守「`_MUST_HAVE` 元工具不进注册表、不参与分层」（两张表分离）。
    机制删除后反向钉住：
      · 真实 provider 里 web_search 必须是普通注册表工具、domain=common；
      · 任何工具都不许再标 domain="meta"（否则说明第二通道回潮）；
      · 分层口径仍是「无域/common ⇒ 必注入，业务域 ⇒ 按需」。
    """
    from app.agent.tools._base import ToolProvider
    p = ToolProvider.get_or_build()
    assert p.get_domain("web_search") == "common"
    metas = sorted(n for n in p.get_functions() if p.get_domain(n) == "meta")
    assert metas == [], f"meta 域已删除，不得回潮: {metas}"

    s = _face_stand(_fn_tools(("fin_a", "finance"), ("common_tool", "common")))
    s._tool_face._sync_tool_tiers()
    assert "common_tool" in s._core_names and "fin_a" not in s._core_names
