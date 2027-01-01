# -*- coding: utf-8 -*-
"""P2 审计修复回归（2026-12-26）：M1/M6/M7/M8/M9/M10/M11/M12/M13/M14/M15/B4/M19。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest


AGENT = Path(__file__).resolve().parents[1]


# ── M6 / M9 ───────────────────────────────────────────────────────────────────

def test_m6_m9_dead_code_removed_and_docs_corrected():
    from app.agent.chain import domain_adapter as DA
    from app.agent.chain import judgment as J
    from app.agent.chain import resolver as R

    assert "生产调用方" in (DA.__doc__ or "")
    assert not hasattr(DA, "retrieval_policy")
    assert not hasattr(R, "register_resolver")
    assert not hasattr(J, "extract_from_answer")

    from app.agent.plan.catalog import _SKILL_CATALOG_HEAD
    assert "模式 S" not in _SKILL_CATALOG_HEAD
    assert "规划元信息" not in _SKILL_CATALOG_HEAD

    if (AGENT / "qd_agent.py").is_file():   # 2026-12-31：legacy qd_agent 已归档
        src = (AGENT / "qd_agent.py").read_text(encoding="utf-8")
        assert "_qd_plan_body_paths" not in src


# ── M7 / M19 ──────────────────────────────────────────────────────────────────

def test_m7_m19_docs_drift_fixed():
    agents = (AGENT / "AGENTS.md").read_text(encoding="utf-8")
    # 2026-12-28：finance 观察投影现为 6 条（移除 screen_candidates 后；与
    # observe_projection.PROJECTORS 一致）。
    assert "仍保留 6 条" in agents
    assert "17 条" not in agents
    # 2026-12-29：三份约束文档收口为 app/agent/约束.md 唯一来源；
    # 原 docs/约束.md 与 agent约束规范.md 已移入 del/ 归档。
    assert (AGENT / "约束.md").is_file()
    assert not (AGENT / "agent约束规范.md").exists()
    spec = (AGENT / "约束.md").read_text(encoding="utf-8")
    assert "只增不改" in spec
    assert "CONSTRAINT-EXCEPTION" in (AGENT / "routing.py").read_text(encoding="utf-8")


# ── M8 ────────────────────────────────────────────────────────────────────────

def test_m8_live_bindings_and_pack_lint(monkeypatch):
    from app.agent.domain_packs import pack_lint, wiring
    keys = set(wiring.PACK_BINDINGS["finance"])
    assert keys == {"context_blocks", "extractors", "adapter",
                    "summary_projectors", "tool_hints", "deliverables",
                    "soft_notes", "outcome_extra_keys", "resolver",
                    "post_market_jobs"}
    assert pack_lint.lint_bindings()["bindings"] == []
    for dead in ("core_order.py", "vocab.py", "capability_scan.json"):
        assert not (AGENT / "domain_packs" / "finance" / dead).exists()

    # 死绑定登记闸门：未登记消费方的绑定键必须报错
    monkeypatch.setitem(wiring.PACK_BINDINGS, "finance",
                        {**wiring.PACK_BINDINGS["finance"], "bogus_key": True})
    issues = pack_lint.lint_bindings()["bindings"]
    assert any("死绑定" in x for x in issues), issues


# ── M10 ───────────────────────────────────────────────────────────────────────

def test_m10_fit_score_map_reads_real_dict_rows(monkeypatch):
    from app.agent.utils import calibration as C

    class _Cur:
        def __init__(self, rows):
            self._rows = rows
            self.sql = []

        def execute(self, sql, params=None):
            self.sql.append(sql)

        def fetchall(self):
            return list(self._rows)

        def close(self):
            pass

    class _Conn:
        def __init__(self, rows):
            self._rows = rows

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def cursor(self):
            return _Cur(self._rows)

        def commit(self):
            pass

    rows = [{"score": float(10 + i), "correct": True} for i in range(12)]
    monkeypatch.setattr(C, "_get_db", lambda: (lambda: _Conn(rows)))
    out = C.fit_score_map("probe-skill")
    assert out["status"] == "ok" and out["buckets"] > 0, out


# ── M11 ───────────────────────────────────────────────────────────────────────

def test_m11_retriever_intent_sets():
    from app.agent.rag.retriever import MultiRouteRetriever, Retriever

    assert Retriever(None, non_finance_intents=frozenset()).NON_FINANCE_INTENTS == frozenset()
    assert (Retriever(None).NON_FINANCE_INTENTS
            == frozenset(Retriever.DEFAULT_NON_FINANCE_INTENTS))

    a = Retriever(None, non_finance_intents=frozenset({"code"}))
    b = Retriever(None, non_finance_intents=frozenset({"code", "general"}))
    m = MultiRouteRetriever([SimpleNamespace(retriever=a), SimpleNamespace(retriever=b)])
    assert m.NON_FINANCE_INTENTS == frozenset({"code"}), "多路线应取交集"
    m2 = MultiRouteRetriever([SimpleNamespace(retriever=a)],
                             non_finance_intents=frozenset({"x"}))
    assert m2.NON_FINANCE_INTENTS == frozenset({"x"}), "显式入参应优先"


# ── M12 ───────────────────────────────────────────────────────────────────────

def test_m12_ledger_append_goes_through_locked_jsonl(monkeypatch, tmp_path):
    import app.agent.tools._observe as OBS
    import app.agent.utils.jsonl_io as JIO

    calls = []
    orig = JIO.append_jsonl

    def spy(path, recs):
        calls.append((str(path), list(recs)))
        return orig(path, recs)

    monkeypatch.setattr(JIO, "append_jsonl", spy)
    led = tmp_path / "ledger"
    OBS._ledger_append(led, "run1", {"a": 1})
    OBS._ledger_append(led, "run1", {"a": 2})
    assert calls, "_ledger_append 应走 utils.jsonl_io.append_jsonl（锁契约）"
    rows = [json.loads(x) for x in
            (led / "run1.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows == [{"a": 1}, {"a": 2}]


# ── M13 ───────────────────────────────────────────────────────────────────────

def test_m13_artifact_repeat_only_records_success(monkeypatch, tmp_path):
    import app.agent.tools._observe as OBS
    import app.agent.tools.artifact_tools as AT
    import app.agent.runtime.artifact_view as AV

    root = tmp_path / "tool_output"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("QD_OBS_DIR", str(root))
    monkeypatch.setattr(OBS, "OBS_DIR", str(root))
    monkeypatch.setattr(OBS, "LEDGER_DIR", str(tmp_path / "tool_io"))
    AV._RECENT_READS.clear()

    missing = str(root / "missing.json")
    r1 = AT.read_artifact(missing)
    r2 = AT.read_artifact(missing)
    assert isinstance(r1, AT.ToolResult) and not r1.success
    assert isinstance(r2, AT.ToolResult) and not r2.success, "失败重试不应被报成 repeat"

    f = root / "data.json"
    f.write_text('{"a": 1}', encoding="utf-8")
    ok1 = AT.read_artifact(str(f))
    assert not isinstance(ok1, AT.ToolResult) and "content" in ok1
    ok2 = AT.read_artifact(str(f))
    assert "<type>repeat</type>" in ok2
    AV._RECENT_READS.clear()


# ── M14 ───────────────────────────────────────────────────────────────────────

def test_m14_span_segment_uses_segment_pct_scale():
    from app.agent.utils.grounding import verify_spans
    # 全局语料含 %（L2a 放行 3.2↔320 的 /100 变体），但 tool 段本身无 % ⇒ L2b
    # 不应再用 allow_pct_scale 借 320 "溯源" 3.2。
    corpus = "== tool=t1 ==\nfoo=1%\n== tool=tool ==\nx=320\n"
    ok, _ = verify_spans("价格 [tool#1]3.2", corpus)
    assert not ok, "分段分支应按该段是否含 % 决定 allow_pct_scale"


# ── M15 ───────────────────────────────────────────────────────────────────────

def test_m15_complete_direct_thinking_and_no_4xx_retry(monkeypatch):
    from app.agent import llm as L
    import requests

    spec = SimpleNamespace(base_url="http://offline.invalid", model="m", api_key="k")
    monkeypatch.setattr(L, "resolve_provider", lambda **_kw: spec)
    monkeypatch.setattr(L, "_log_direct_call", lambda *a, **k: None)
    monkeypatch.setenv("QD_LLM_THINKING", "off")
    seen = {}
    calls = {"n": 0}

    class _Resp:
        status_code = 400
        text = "bad request"

        def json(self):
            return {}

    def fake_post(url, json=None, headers=None, timeout=None):
        calls["n"] += 1
        seen["body"] = json
        return _Resp()

    monkeypatch.setattr(requests, "post", fake_post)
    with pytest.raises(RuntimeError):
        L.complete_direct([{"role": "user", "content": "hi"}], attempts=3, gap_s=0)
    assert calls["n"] == 1, "4xx（非 408/429）不应重试"
    assert seen["body"].get("thinking") == {"type": "disabled"}


def test_m15_skills_adapter_docstrings_and_dynamic_package():
    from app.agent.skills_adapter import QDSkillAdapter
    assert QDSkillAdapter.get_catalog_text.__doc__
    assert QDSkillAdapter.list_skills.__doc__
    src = (AGENT / "skills_adapter.py").read_text(encoding="utf-8")
    assert "mod_pkg.removeprefix(PKG" in src
    assert "app.agent.skills." not in src, "模块包名应经 modpath.PKG 推导"


# ── B4 ────────────────────────────────────────────────────────────────────────

def test_b4_outcome_keys_migrated_to_pack():
    from app.agent.chain import evaluation_store as ES
    from app.agent.domain_packs import wiring

    keys = wiring.outcome_extra_keys()
    assert "entry_fill" in keys and "max_drawdown" in keys
    assert ES._outcome_extra_keys() == keys
    src = Path(ES.__file__).read_text(encoding="utf-8")
    assert "k in _FINANCE_ONLY_KEYS" not in src
    assert "for k in _FINANCE_ONLY_KEYS" not in src