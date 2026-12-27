# -*- coding: utf-8 -*-
"""观测层通用表兜底（2026-12-27）：dict→list[dict] / top-level list[dict] 行集合。"""
from app.agent.tools import _observe as OBS


def test_generic_rows_falls_back_to_nested_list_of_dicts():
    payload = {
        "date": "2026-12-25",
        "zt": {"count": 2, "stocks": [
            {"code": "000001", "name": "A", "price": 1.0},
            {"code": "000002", "name": "B", "price": 2.0},
        ]},
        "meta": {"note": "x"},
    }
    rows, label = OBS._generic_rows(payload)
    assert label == "zt.stocks"
    assert len(rows) == 2 and rows[0][1]["code"] == "000001"
    table = OBS._generic_table(payload)
    assert "[table] 2 rows (zt.stocks)" in table
    assert "000001" in table


def test_generic_rows_falls_back_to_top_level_list_of_dicts():
    payload = {
        "count": 3,
        "periods": [
            {"name": "银行", "net_3d_yi": 1.5, "dir": "inflow"},
            {"name": "汽车", "net_3d_yi": 2.5, "dir": "outflow"},
            {"name": "软件", "net_3d_yi": 3.5, "dir": "inflow"},
        ],
        "days": 5,
    }
    rows, label = OBS._generic_rows(payload)
    assert label == "periods" and len(rows) == 3
    assert "[table] 3 rows (periods)" in OBS._generic_table(payload)


def test_generic_rows_old_rule_wins_when_more_rows():
    payload = {
        "a": {"x": 1, "y": 2}, "b": {"x": 3, "y": 4}, "c": {"x": 5, "y": 6},
        "rows": [{"x": 0, "y": 0}],
    }
    rows, label = OBS._generic_rows(payload)
    assert label == "" and len(rows) == 3
    assert "[table] 3 rows\n" in OBS._generic_table(payload)