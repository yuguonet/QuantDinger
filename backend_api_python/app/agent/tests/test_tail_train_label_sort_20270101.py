# -*- coding: utf-8 -*-
"""工作流2·p0a_gbdt 重写守卫：tail_label_binary 排序根因修复（2027-01-01）。

原 p0a_gbdt/common.py::tail_label_binary 未先排序就 groupby.shift(-1)，panel 行序乱时
标签错位（live 模型在错标签上训练，FATAL）。重写版本强制先排序再 shift，结果 reindex 回
原 df 索引。本测试断言：乱序输入产出的标签 == 正确的次日收益标签。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from app.agent.domain_packs.finance.tail_train import tail_label_binary


def _make_panel():
    """A: 10→11(+10%,正)→11.5(段末) ; B: 20→20.5(+2.5%,负)→25(段末)。
    标签定义：当日 close vs 次日 close。"""
    return pd.DataFrame([
        {"instrument": "A", "datetime": pd.Timestamp("2024-01-01"), "close": 10.0},
        {"instrument": "A", "datetime": pd.Timestamp("2024-01-02"), "close": 11.0},
        {"instrument": "A", "datetime": pd.Timestamp("2024-01-03"), "close": 11.5},
        {"instrument": "B", "datetime": pd.Timestamp("2024-01-01"), "close": 20.0},
        {"instrument": "B", "datetime": pd.Timestamp("2024-01-02"), "close": 20.5},
        {"instrument": "B", "datetime": pd.Timestamp("2024-01-03"), "close": 25.0},
    ])


def test_sorted_input_correct_labels():
    base = _make_panel()
    # A 01-01→next 11 (+10% 正); A 01-02→next 11.5 (+4.5% 负); A 01-03 段末 NaN
    # B 01-01→next 20.5 (+2.5% 负); B 01-02→next 25 (+21.9% 正); B 01-03 段末 NaN
    expected = [1.0, 0.0, np.nan, 0.0, 1.0, np.nan]
    y = tail_label_binary(base)
    assert np.allclose(y.to_numpy(), expected, equal_nan=True)


def test_unsorted_input_matches_sorted():
    """乱序 df 的标签（按 instrument+datetime 对齐后）必须与有序版本一致。"""
    base = _make_panel()
    shuffled = base.sample(frac=1.0, random_state=42).reset_index(drop=True)
    y_shuf = tail_label_binary(shuffled)
    y_base = tail_label_binary(base)
    # 两边都按 (instrument, datetime) 对齐比较
    s = shuffled.assign(y=y_shuf).set_index(["instrument", "datetime"]).sort_index()
    b = base.assign(y=y_base).set_index(["instrument", "datetime"]).sort_index()
    assert np.allclose(s["y"].to_numpy(), b["y"].to_numpy(), equal_nan=True)


def test_unsorted_does_not_cross_instrument():
    """乱序不得把 A 的次日当成 B 的次日（原 bug 的核心错位模式）。"""
    base = _make_panel()
    shuffled = base.sample(frac=1.0, random_state=7).reset_index(drop=True)
    y = tail_label_binary(shuffled)
    merged = shuffled.assign(y=y).set_index(["instrument", "datetime"]).sort_index()
    # A 01-01 必须是正（+10%），B 01-01 必须是负（+2.5%）——若跨 instrument 会错
    assert merged.loc[("A", pd.Timestamp("2024-01-01")), "y"] == 1.0
    assert merged.loc[("B", pd.Timestamp("2024-01-01")), "y"] == 0.0


def test_segment_last_row_is_nan():
    """每只票段末行标签为 NaN（无次日），不得当 0 伪负样本。"""
    base = _make_panel()
    y = tail_label_binary(base)
    base = base.reset_index(drop=True)
    last_a = base.index[(base["instrument"] == "A") &
                        (base["datetime"] == pd.Timestamp("2024-01-03"))][0]
    last_b = base.index[(base["instrument"] == "B") &
                        (base["datetime"] == pd.Timestamp("2024-01-03"))][0]
    assert np.isnan(y.iloc[last_a])
    assert np.isnan(y.iloc[last_b])


def test_st_threshold_4p8():
    """传 st_codes 时，ST 票涨停阈值用 4.8%（+4.9% 即正），非 ST 仍用 9.8%。"""
    df = pd.DataFrame([
        {"instrument": "000001", "datetime": pd.Timestamp("2024-01-01"), "close": 10.0},
        {"instrument": "000001", "datetime": pd.Timestamp("2024-01-02"), "close": 10.49},  # +4.9%
        {"instrument": "600000", "datetime": pd.Timestamp("2024-01-01"), "close": 10.0},
        {"instrument": "600000", "datetime": pd.Timestamp("2024-01-02"), "close": 10.49},  # +4.9%
    ])
    y_st = tail_label_binary(df, st_codes=["000001"])
    # 按 (instrument, datetime) 对齐取首日标签
    s = df.assign(y=y_st).set_index(["instrument", "datetime"]).sort_index()
    assert s.loc[("000001", pd.Timestamp("2024-01-01")), "y"] == 1.0   # ST: 4.9% ≥ 4.8%
    assert s.loc[("600000", pd.Timestamp("2024-01-01")), "y"] == 0.0   # 非ST: 4.9% < 9.8% 且 < 7%


def test_no_st_codes_default_9p8():
    """不传 st_codes ⇒ 所有票用板块阈值（主板 9.8%），4.9% 不算涨停也不到 7% ⇒ 负。"""
    df = pd.DataFrame([
        {"instrument": "000001", "datetime": pd.Timestamp("2024-01-01"), "close": 10.0},
        {"instrument": "000001", "datetime": pd.Timestamp("2024-01-02"), "close": 10.49},
    ])
    y = tail_label_binary(df)
    assert y.iloc[0] == 0.0
