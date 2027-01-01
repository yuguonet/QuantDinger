# -*- coding: utf-8 -*-
"""tail_retrain_job 单元测试（2027-01-01）。

只测纯逻辑：门控 / 去重 / 卡死恢复 / 对拍判定。mock 掉 spawn、DB、日期，
绝不真重训、不起子进程、不碰生产状态文件（状态路径指向 tmp）。
"""
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.agent.domain_packs.finance import tail_retrain_job as tr


@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    """把状态文件锚定到 tmp，隔离生产状态。"""
    p = tmp_path / "state.json"
    monkeypatch.setattr(tr, "_state_path", lambda: p)
    return p


def _write_state(p: Path, **kw):
    p.write_text(json.dumps(kw), encoding="utf-8")


def _read_state(p: Path):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


FRI = date(2027, 1, 1)   # 周五（weekday=4）；测试里 mock calendar 为交易日


def _today(d):
    """patch tr.date 为返回固定 today 的假类（Python 3.12 date 不可直接 patch 属性）。"""
    class _D:
        @staticmethod
        def today():
            return d
    return patch.object(tr, "date", _D)


# ------------------------------------------------------------------ 门控
def test_disabled_skips(tmp_state, monkeypatch):
    monkeypatch.setenv("QD_TAIL_RETRAIN_AUTO", "0")
    r = tr.trigger_if_due()
    assert r.get("skipped") and "AUTO" in r["skipped"]


def test_non_weekday_skips(tmp_state, monkeypatch):
    monkeypatch.setenv("QD_TAIL_RETRAIN_AUTO", "1")
    with _today(date(2027, 1, 2)):  # 周六
        r = tr.trigger_if_due()
    assert "weekday" in (r.get("skipped") or "")


def test_holiday_skips(tmp_state, monkeypatch):
    monkeypatch.setenv("QD_TAIL_RETRAIN_AUTO", "1")
    with _today(FRI), \
         patch("app.utils.trading_calendar.is_trading_day_today", return_value=False):
        r = tr.trigger_if_due()
    assert "trading day" in (r.get("skipped") or "")


def test_dedup_same_day(tmp_state, monkeypatch):
    monkeypatch.setenv("QD_TAIL_RETRAIN_AUTO", "1")
    _write_state(tmp_state, status="failed", last_trigger_date=FRI.isoformat())
    with _today(FRI), \
         patch("app.utils.trading_calendar.is_trading_day_today", return_value=True), \
         patch.object(tr, "_spawn_subprocess") as sp:
        r = tr.trigger_if_due()
    assert "already triggered" in (r.get("skipped") or "")
    sp.assert_not_called()


def test_running_not_stuck_skips(tmp_state, monkeypatch):
    monkeypatch.setenv("QD_TAIL_RETRAIN_AUTO", "1")
    recent = (datetime.now() - timedelta(minutes=5)).isoformat(timespec="seconds")
    _write_state(tmp_state, status="running", last_trigger_ts=recent,
                 last_trigger_date="2027-01-08")
    with _today(FRI), \
         patch("app.utils.trading_calendar.is_trading_day_today", return_value=True), \
         patch.object(tr, "_spawn_subprocess") as sp:
        r = tr.trigger_if_due()
    assert "in progress" in (r.get("skipped") or "")
    sp.assert_not_called()


def test_running_stuck_resets_and_triggers(tmp_state, monkeypatch):
    """卡死（running 超 2h）应重置为 failed 并允许本次触发。"""
    monkeypatch.setenv("QD_TAIL_RETRAIN_AUTO", "1")
    old = (datetime.now() - timedelta(hours=3)).isoformat(timespec="seconds")
    _write_state(tmp_state, status="running", last_trigger_ts=old,
                 last_trigger_date="2026-12-25")
    fake = MagicMock(); fake.pid = 4242
    with _today(FRI), \
         patch("app.utils.trading_calendar.is_trading_day_today", return_value=True), \
         patch.object(tr, "_spawn_subprocess", return_value=fake) as sp:
        r = tr.trigger_if_due()
    assert r.get("triggered") is True
    sp.assert_called_once()
    st = _read_state(tmp_state)
    assert st["status"] == "running"
    assert st["last_trigger_date"] == FRI.isoformat()


def test_trigger_writes_running_before_spawn(tmp_state, monkeypatch):
    """先写 status=running 再 spawn（防竞态重复触发）。"""
    monkeypatch.setenv("QD_TAIL_RETRAIN_AUTO", "1")
    call_order = []
    fake = MagicMock(); fake.pid = 7
    def fake_save(state):
        call_order.append(("save", state.get("status")))
        # 真实写文件
        tmp_state.write_text(json.dumps(state), encoding="utf-8")
    def fake_spawn(as_of):
        call_order.append(("spawn", None))
        return fake
    with _today(FRI), \
         patch("app.utils.trading_calendar.is_trading_day_today", return_value=True), \
         patch.object(tr, "_save_state", side_effect=fake_save), \
         patch.object(tr, "_spawn_subprocess", side_effect=fake_spawn):
        r = tr.trigger_if_due()
    assert r.get("triggered")
    assert call_order[0] == ("save", "running")
    assert call_order[-1][0] == "spawn"


# ------------------------------------------------------------------ 对拍判定
def _cmp(live_r, live_l, cand_r, cand_l, n_days=20):
    return {"n_days": n_days,
            "live": {"recall@200": live_r, "top_decile_lift": live_l},
            "candidate": {"recall@200": cand_r, "top_decile_lift": cand_l}}


def test_should_switch_pass_within_tolerance():
    ok, reason = tr._should_switch(_cmp(0.20, 3.7, 0.205, 3.75), 0.97)
    assert ok is True


def test_should_switch_reject_recall_drop():
    ok, reason = tr._should_switch(_cmp(0.20, 3.7, 0.18, 3.75), 0.97)
    assert ok is False and "recall" in reason


def test_should_switch_reject_lift_drop():
    ok, reason = tr._should_switch(_cmp(0.20, 3.7, 0.205, 3.4), 0.97)
    assert ok is False and "lift" in reason


def test_should_switch_reject_few_days():
    ok, reason = tr._should_switch(_cmp(0.20, 3.7, 0.21, 3.8, n_days=3), 0.97)
    assert ok is False and "days" in reason


def test_should_switch_reject_nan():
    ok, reason = tr._should_switch(_cmp(0.20, 3.7, float("nan"), 3.75), 0.97)
    assert ok is False and "finite" in reason


def test_should_switch_reject_empty_window():
    cmp = {**_cmp(0.20, 3.7, 0.21, 3.8, n_days=0), "as_of": "2026-12-31"}
    cmp["live"]["data_last"] = "2026-12-31"
    ok, reason = tr._should_switch(cmp, 0.97)
    assert ok is False and "empty" in reason and "as_of=2026-12-31" in reason


def test_should_switch_empty_window_priority_over_nan():
    # 窗口为 0 时，即便指标是 nan 也应报 empty，不误报"指标坏了"
    cmp = {**_cmp(0.20, 3.7, float("nan"), float("nan"), n_days=0),
           "as_of": "2026-12-31"}
    ok, reason = tr._should_switch(cmp, 0.97)
    assert ok is False and "empty" in reason and "finite" not in reason
