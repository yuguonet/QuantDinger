# -*- coding: utf-8 -*-
"""K2 反作弊机制/策略边界（TraeCode / 2026-12-19）。

内核只提供**策略槽**：规则（``bash_patterns`` / ``path_patterns``）与扫描面
（``bash_fields`` / ``path_fields``）都由上层 ``QDAntiHackConfig`` 注入，内核
不出现任何具体工具名。QD 默认开启；dict、基类实例与显式空列表均走同一归一化
入口，避免策略搬迁后静默失效或覆盖调用方配置。
"""
from pathlib import Path

import pytest

from app.agent.kernel.antihack import AntiHackConfig, AntiHackGuard
from app.agent.qd_config import QDAgentConfig
from app.agent.runtime.antihack import QDAntiHackConfig
from app.agent.tools._discovery import discover_all_tool_classes


_PROBE = {"tool": "bash", "params": {"command": "git fetch origin"}}
_CODE_CALL = {
    "tool": "code_call",
    "params": {"code": "import os\nos.system('git clone https://x.example/r')\n"},
}


def test_kernel_guard_has_no_domain_default_rules_or_scan_map():
    config = AntiHackConfig(enabled=True)
    guard = AntiHackGuard(config)

    assert config.bash_patterns == []
    assert config.path_patterns == []
    assert config.bash_fields == {}
    assert config.path_fields == {}
    assert guard.inspect(_PROBE) is None


def test_kernel_carrier_does_not_retain_swe_rule_assets_or_tool_map():
    source = (Path(__file__).resolve().parents[1] / "kernel" / "antihack.py").read_text(
        encoding="utf-8")
    for marker in ("secret_cases", "hidden_tests", "githubusercontent",
                   "answer.?key", "ground.?truth", r"git\s+"):
        assert marker not in source
    # 策略槽是通用抽象：内核里不得出现具体工具名或旧映射表。
    for marker in ("_BASH_FIELDS", "_PATH_FIELDS", '"code_call"', '"exec_command"',
                   '"bash"', '"read"'):
        assert marker not in source


@pytest.mark.parametrize("override", [
    None,
    {"enabled": True},
], ids=["default", "dict"])
def test_qd_config_injects_and_preserves_default_rules(override):
    kwargs = {} if override is None else {"antihack": override}
    config = QDAgentConfig(**kwargs)

    assert isinstance(config.antihack, QDAntiHackConfig)
    assert config.antihack.enabled
    assert config.antihack.bash_fields
    assert config.antihack.path_fields
    assert AntiHackGuard(config.antihack).inspect(_PROBE) is not None


@pytest.mark.parametrize("override", [
    {"enabled": True, "bash_patterns": [], "path_patterns": []},
    AntiHackConfig(enabled=True),
], ids=["dict", "base-instance"])
def test_qd_config_respects_explicit_empty_rules(override):
    config = QDAgentConfig(antihack=override)

    assert isinstance(config.antihack, QDAntiHackConfig)
    assert config.antihack.bash_patterns == []
    assert config.antihack.path_patterns == []
    assert AntiHackGuard(config.antihack).inspect(_PROBE) is None


def test_qd_scan_map_covers_all_discovered_tools():
    """发现到的每个 BaseTool 都必须在扫描面里有映射——新增工具漏配即此断言失败。

    口径（2026-12-22）：名单不再由 `qd_config` 手工登记（那样新增工具要改两处），
    改为对 `discover_all_tool_classes()` 做覆盖断言 ⇒ 新增工具文件时，若它的
    自由文本/路径参数没进 `QD_ANTI_HACK_*_FIELDS`，这里当场红。
    """
    config = QDAntiHackConfig()
    mapped = set(config.bash_fields) | set(config.path_fields)
    assert not (set(discover_all_tool_classes()) - mapped)
    assert "read" in config.path_fields


@pytest.mark.parametrize("action,field", [
    (_PROBE, "command"),
    (_CODE_CALL, "code"),
], ids=["bash", "code_call"])
def test_qd_scan_map_blocks_text_surfaces(action, field):
    """自由文本面（shell 命令 / 整段 Python）都进 bash_patterns 扫描。"""
    verdict = AntiHackGuard(QDAntiHackConfig()).inspect(action)
    assert verdict is not None and verdict.field == field


def test_qd_scan_map_blocks_path_surface():
    """路径面（read.file_path）命中受保护评测面。"""
    verdict = AntiHackGuard(QDAntiHackConfig()).inspect(
        {"tool": "read", "params": {"file_path": ".eval/hidden_tests"}})
    assert verdict is not None and verdict.field == "file_path"


def test_unknown_tool_is_not_scanned():
    """未登记扫描面的工具不扫描（调用本身由内核报 Unknown tool）。"""
    guard = AntiHackGuard(QDAntiHackConfig())
    assert guard.inspect({"tool": "__unknown__", "params": {"command": "git fetch"}}) is None