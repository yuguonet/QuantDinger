# -*- coding: utf-8 -*-
"""P0-2 守卫（2026-12-28）：技能权重链的**信号端**。

守两件事（都是"反馈信号被污染"的根因，不是外观问题）：
  1. T+N 回评只认记录方显式声明的 `factors.expect`；缺省不再按 action 方向兜底
     判对错（旧行为把无声明样本计入胜率 ⇒ 权重/胜率/酿造三处消费方跟着偏）。
  2. skill 子节点 `correct` **继承根节点判定**（同一笔 T+N 交易）。旧实现按 skill
     节点自身 direction 重算，执行型技能节点多为空/neutral ⇒ 全写 NULL ⇒
     `qd_agent_weights(layer='skill')` 样本恒 0、`maybe_revise` 无输入。
"""
from __future__ import annotations

from app.agent.chain import store as S
from app.agent.chain.evaluator import _judge_correct


# ── 1. 回评口径 ─────────────────────────────────────────────────────────────

def test_expect_up_down_judged_by_pnl():
    assert _judge_correct({"expect": "up"}, {"pnl_pct": 2.0}) is True
    assert _judge_correct({"expect": "up"}, {"pnl_pct": -1.0}) is False
    assert _judge_correct({"expect": "down"}, {"pnl_pct": -3.0}) is True
    assert _judge_correct({"expect": "down"}, {"pnl_pct": 0.5}) is False


def test_missing_expect_is_not_judged():
    """无显式方向声明 ⇒ 不判定（P0-2：不再按 action 方向兜底污染胜率）。"""
    assert _judge_correct({}, {"pnl_pct": 5.0, "direction": "bullish"}) is None
    assert _judge_correct({"expect": "either"}, {"pnl_pct": -5.0}) is None
    assert _judge_correct({"expect": "UP "}, {"pnl_pct": None}) is None   # 无 pnl 不判定


# ── 2. skill 行继承根判定 ───────────────────────────────────────────────────

class _Cur:
    def __init__(self, rows):
        self._rows = rows
        self.updates = []

    def execute(self, sql, params=None):
        if sql.strip().upper().startswith("UPDATE"):
            self.updates.append((sql, params))

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _Conn:
    def __init__(self, cur):
        self._cur = cur
        self.committed = False

    def cursor(self):
        return self._cur

    def commit(self):
        self.committed = True


class _Ctx:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self._conn

    def __exit__(self, *a):
        return False


def _run_verify(monkeypatch, root_correct, rows):
    cur = _Cur(rows)
    conn = _Conn(cur)
    import app.utils.db as dbmod
    monkeypatch.setattr(dbmod, "get_db_connection", lambda: _Ctx(conn))
    S.update_skill_verify(101, root_correct)
    return cur, conn


def test_skill_rows_inherit_root_correct(monkeypatch):
    """根判定 True/False ⇒ 每个 skill 行都写同一个值（不再看节点 direction）。"""
    rows = [{"id": 11, "score": 80}, {"id": 12, "score": None}]
    cur, conn = _run_verify(monkeypatch, True, rows)
    assert conn.committed
    assert [u[1][0] for u in cur.updates] == [True, True]
    assert cur.updates[0][1][2] == 11 and cur.updates[1][1][2] == 12


def test_skill_rows_null_when_root_not_judged(monkeypatch):
    """根判定 None（未声明方向）⇒ skill 行保持 NULL（三值语义不变）。"""
    cur, conn = _run_verify(monkeypatch, None, [{"id": 11, "score": 80}])
    assert conn.committed
    assert len(cur.updates) == 1
    assert cur.updates[0][1][0] == 11
    assert "correct = NULL" in cur.updates[0][0]


# ── 3. 闭环连通性：标签 → 权重 → 修订判据 ────────────────────────────────────

def _trades(n, correct, pnl, hold=3):
    return [{"correct": correct, "pnl_pct": pnl, "hold_days": hold} for _ in range(n)]


def test_weights_move_once_labels_exist():
    """样本足够时权重会真的移动（证明信号端修复后闭环不再恒 1.0）。"""
    from app.agent.chain.evaluator import _calc_skill_weight_from_trades
    bad = _calc_skill_weight_from_trades(_trades(30, False, -4.0))
    good = _calc_skill_weight_from_trades(_trades(30, True, 3.0))
    assert bad["sample_count"] == 30 and good["sample_count"] == 30
    assert bad["weight"] < 1.0 < good["weight"], (bad, good)


def test_low_weight_reaches_revision_threshold():
    """全错样本 ⇒ 权重低于 LOW_WEIGHT_THRESHOLD 且样本过门槛（maybe_revise 会接手）。"""
    from app.agent.chain.evaluator import _calc_skill_weight_from_trades
    from app.agent.chain.skill_brewer import (LOW_WEIGHT_THRESHOLD,
                                              REVISE_JUDGE_MIN_SAMPLES)
    r = _calc_skill_weight_from_trades(_trades(30, False, -4.0))
    assert r["weight"] < LOW_WEIGHT_THRESHOLD
    assert r["sample_count"] >= REVISE_JUDGE_MIN_SAMPLES


def test_small_sample_stays_neutral():
    """低于 15 样本 ⇒ 权重拉回中性 1.0（小样本不触发修订）。"""
    from app.agent.chain.evaluator import _calc_skill_weight_from_trades
    r = _calc_skill_weight_from_trades(_trades(10, False, -4.0))
    assert r["weight"] == 1.0 and r["sample_count"] == 10