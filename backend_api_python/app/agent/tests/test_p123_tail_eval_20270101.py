# -*- coding: utf-8 -*-
"""五项修复守卫（2027-01-01）：P2-3 并行 / P1-1 会话落盘 / 效率两项 / qd_tool_face 去服务化 / tail 评估回路。

1. 工具注册表进程级复用（build_tool_registry 同对象）+ 动态上下文描述段缓存；
2. P2-3：只读工具并行集合与 env 开关（写类工具刻意不在集合内）；
3. P1-1：会话库默认落盘（非 :memory:）、env 可覆盖 / 可显式退回内存、session_id 稳定键；
4. qd_tool_face 模块函数（sync_tool_tiers 仍产出 _core_names/_on_demand_names/_code_only_names）；
5. tail_eval：evaluate 事件判定 + Brier + 幂等 + summarize + post_market_jobs 已注册。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest


# ── 效率两项 ──────────────────────────────────────────────────────────────

def test_build_tool_registry_is_process_cached():
    from app.agent.qd_sdk.tool_bridge import build_tool_registry
    a = build_tool_registry()
    b = build_tool_registry()
    assert a is b
    assert len(a.list_tools()) > 0


def test_dynamic_context_cache_hit(monkeypatch):
    from app.agent.qd_sdk import agent as _agent_mod
    from app.agent.qd_sdk.agent import SDKBridgeAgent

    class _Reg:
        def list_tools(self):
            return ["read", "bash"]

    stub = SimpleNamespace(tool_registry=_Reg(), is_tool_enabled=lambda n: True,
                           _code_only_names=[], _defs_by_name={}, _actor_tools={})
    _agent_mod._DYN_CTX_CACHE.clear()
    out1 = SDKBridgeAgent._dynamic_context_text(stub, "hello")
    assert "read" in out1 and "bash" in out1
    assert len(_agent_mod._DYN_CTX_CACHE) == 1
    out2 = SDKBridgeAgent._dynamic_context_text(stub, "hello")
    assert len(_agent_mod._DYN_CTX_CACHE) == 1     # 同指纹命中缓存，不新增条目
    assert "[本轮工具面·可直接调用]" in out1 and "[本轮工具面·可直接调用]" in out2


# ── P2-3 并行 ─────────────────────────────────────────────────────────────

def test_parallel_safe_set_and_env_gate(monkeypatch):
    from app.agent.qd_sdk import tool_bridge
    assert "read" in tool_bridge._PARALLEL_SAFE_TOOLS
    assert "bash" not in tool_bridge._PARALLEL_SAFE_TOOLS      # 写类保持串行
    assert "code_call" not in tool_bridge._PARALLEL_SAFE_TOOLS
    monkeypatch.delenv("QD_SDK_TOOL_PARALLEL", raising=False)
    assert tool_bridge._parallel_enabled() is True
    monkeypatch.setenv("QD_SDK_TOOL_PARALLEL", "0")
    assert tool_bridge._parallel_enabled() is False


# ── P1-1 会话持久化 ───────────────────────────────────────────────────────

def test_session_db_path_default_and_overrides(monkeypatch, tmp_path):
    from app.agent.qd_sdk.agent import SDKBridgeAgent
    monkeypatch.delenv("QD_SDK_SESSION_DB", raising=False)
    p = SDKBridgeAgent._session_db_path(object())
    assert p != ":memory:" and p.replace("\\", "/").endswith("tmp/sessions.db")

    monkeypatch.setenv("QD_SDK_SESSION_DB", str(tmp_path / "s.db"))
    assert SDKBridgeAgent._session_db_path(object()) == str(tmp_path / "s.db")

    monkeypatch.setenv("QD_SDK_SESSION_DB", ":memory:")
    assert SDKBridgeAgent._session_db_path(object()) == ":memory:"


def test_get_session_uses_stable_session_id_and_file_db(monkeypatch, tmp_path):
    from app.agent.qd_hooks import bind_run_session
    from app.agent.qd_sdk.agent import SDKBridgeAgent

    db = tmp_path / "sessions.db"
    monkeypatch.setenv("QD_SDK_SESSION_DB", str(db))
    bind_run_session("sess-guard-1")

    class _Stub:
        _sdk_session = None

        def _session_db_path(self):
            return str(db)

    s = SDKBridgeAgent._get_session(_Stub())
    assert s is not None
    assert s.session_id == "qd_sdk_sess-guard-1"
    assert str(s.db_path) == str(db)
    bind_run_session("")


# ── qd_tool_face 去服务化 ─────────────────────────────────────────────────

def test_tool_face_module_functions(monkeypatch):
    from app.agent.qd_tool_face import (code_only_directory_summary, reset_run_activation,
                                        sync_tool_tiers, tool_availability_text)
    from app.agent.tools.read import ReadTool

    class _Reg:
        def list_tools(self):
            return ["read"]

        def get(self, name):
            return ReadTool({})

        def get_function_definitions(self):
            return [ReadTool({}).get_function_definition()]

    host = SimpleNamespace(
        tool_registry=_Reg(),
        config=SimpleNamespace(on_demand_tools=[], extra_core_tools=[],
                               service_availability={}))
    sync_tool_tiers(host)
    assert "read" in host._core_names
    assert isinstance(host._code_only_names, list)
    reset_run_activation(host)
    assert "read" in host._core_names
    assert isinstance(code_only_directory_summary(host), str)
    assert isinstance(tool_availability_text(host), str)


# ── tail 评估回路 ─────────────────────────────────────────────────────────

def _seed_preds(monkeypatch, tmp_path, rows):
    from app.agent.domain_packs.finance import tail_eval
    pred = tmp_path / "tail_eval_pred.jsonl"
    out = tmp_path / "tail_eval_outcome.jsonl"
    monkeypatch.setattr(tail_eval, "_pred_path", lambda: pred)
    monkeypatch.setattr(tail_eval, "_outcome_path", lambda: out)
    import json
    pred.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return tail_eval, pred, out


def test_tail_eval_evaluate_brier_and_idempotent(monkeypatch, tmp_path):
    te, pred, out = _seed_preds(monkeypatch, tmp_path, [
        {"as_of": "2026-12-30", "code": "600519", "prob": 0.6, "close": 100.0, "rank": 1},
        {"as_of": "2026-12-30", "code": "000001", "prob": 0.2, "close": 10.0, "rank": 2},
    ])

    def fake_fetch(codes, since):
        return {"600519": [("2026-12-31", 108.0)],           # +8% ⇒ realized=1
                "000001": [("2026-12-31", 10.1)]}             # +1% ⇒ realized=0

    r1 = te.evaluate(fetch=fake_fetch)
    assert r1["evaluated"] == 2
    r2 = te.evaluate(fetch=fake_fetch)
    assert r2["evaluated"] == 0                              # 幂等：已评不重评

    rows = [__import__("json").loads(l) for l in out.read_text(encoding="utf-8").splitlines() if l.strip()]
    by_code = {r["code"]: r for r in rows}
    assert by_code["600519"]["realized"] == 1.0
    assert abs(by_code["600519"]["brier"] - (0.6 - 1.0) ** 2) < 1e-6
    assert by_code["000001"]["realized"] == 0.0
    assert abs(by_code["000001"]["brier"] - 0.04) < 1e-6

    s = te.summarize()
    assert s["n"] == 2
    assert s["high_bucket"]["n"] == 1 and s["high_bucket"]["hit_rate"] == 1.0


def test_tail_eval_skips_when_next_bar_missing(monkeypatch, tmp_path):
    te, pred, out = _seed_preds(monkeypatch, tmp_path, [
        {"as_of": "2026-12-30", "code": "600519", "prob": 0.6, "close": 100.0, "rank": 1},
    ])
    r = te.evaluate(fetch=lambda codes, since: {})
    assert r["evaluated"] == 0
    assert not out.exists()


def test_tail_eval_job_registered():
    from app.agent.domain_packs import wiring
    jobs = wiring.post_market_jobs()
    assert "tail_eval" in jobs and callable(jobs["tail_eval"])
    assert "tail_retrain" in jobs
