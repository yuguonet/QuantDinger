# -*- coding: utf-8 -*-
"""同 artifact 重复读取护栏回归（2026-12-29「代码即结果」配套）。

钉住：同一 artifact 在窗口内读满上限前放行、读满后短路（`<type>reread_blocked</type>`）；
失败读取不计数；不同 artifact 互不影响；`QD_ARTIFACT_REREAD_MAX` 可覆盖。
判据仅按 artifact 路径计数，领域无关、确定性。
"""
from __future__ import annotations

import pytest

from app.agent.runtime import artifact_view as AV
from app.agent.tools import artifact_tools as AT


@pytest.fixture(autouse=True)
def _clear_state(tmp_path, monkeypatch):
    # artifact 根落在 tmp_path，测试文件写在根内（resolve_artifact 拒绝逃逸）
    monkeypatch.setenv("QD_OBS_DIR", str(tmp_path))
    AV._RECENT_READS.clear()
    AV._RECENT_PATH_READS.clear()
    yield
    AV._RECENT_READS.clear()
    AV._RECENT_PATH_READS.clear()


def _mk(tmp_path, name="data.txt", text="hello world\n"):
    f = tmp_path / name
    f.write_text(text, encoding="utf-8")
    return str(f)


def test_reread_allows_first_n_then_blocks(tmp_path):
    p = _mk(tmp_path)
    # 默认上限 4：前 4 次不同 offset 的合法续读放行
    for i in range(1, 5):
        r = AT.read_artifact(p, offset=i)
        assert not isinstance(r, AT.ToolResult), f"第 {i} 次应放行"
        assert "content" in r
    # 第 5 次：同 artifact 读满上限 → 短路
    r5 = AT.read_artifact(p, offset=5)
    assert "<type>reread_blocked</type>" in r5


def test_reread_counts_only_success(tmp_path):
    missing = str(tmp_path / "missing.txt")
    # 失败读取不计数：反复失败不触发上限
    for _ in range(10):
        r = AT.read_artifact(missing)
        assert isinstance(r, AT.ToolResult) and not r.success
    p = _mk(tmp_path)
    for i in range(1, 5):
        assert "content" in AT.read_artifact(p, offset=i)
    assert "<type>reread_blocked</type>" in AT.read_artifact(p, offset=5)


def test_reread_different_paths_not_blocked(tmp_path):
    a = _mk(tmp_path, "a.txt")
    b = _mk(tmp_path, "b.txt")
    # 各读满 4 次，互不影响
    for i in range(1, 5):
        assert "content" in AT.read_artifact(a, offset=i)
        assert "content" in AT.read_artifact(b, offset=i)
    # 两者各自第 5 次都被拦，但互不牵连
    assert "<type>reread_blocked</type>" in AT.read_artifact(a, offset=5)
    assert "<type>reread_blocked</type>" in AT.read_artifact(b, offset=5)


def test_reread_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("QD_ARTIFACT_REREAD_MAX", "2")
    p = _mk(tmp_path)
    assert "content" in AT.read_artifact(p, offset=1)
    assert "content" in AT.read_artifact(p, offset=2)
    assert "<type>reread_blocked</type>" in AT.read_artifact(p, offset=3)


def test_reread_exact_repeat_takes_precedence(tmp_path):
    p = _mk(tmp_path)
    r1 = AT.read_artifact(p, offset=1)
    assert "content" in r1
    r2 = AT.read_artifact(p, offset=1)  # 同参 → 同参熔断优先
    assert "<type>repeat</type>" in r2
