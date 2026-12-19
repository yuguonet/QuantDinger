# -*- coding: utf-8 -*-
"""
D-2（升级版）：任务模块的**依赖方向 + 对外能力出口契约**守卫（2026-11-28 修订）。

【背景】执行机已从 `app/agent/cron/` 摘出到 **`app/tasks/`**（多形态任务调度 P0，
见设计方案 §3.1）。契约随之升级：

  · 允许方向（外部 → app.tasks）：app/__init__.py（启动 worker + 注入组件）、
    app/routes/cron.py（CRUD/手工执行）、app/routes/health.py（健康检查/订阅）、
    app/agent/tools/schedule/（Agent NL 工具）都 import app.tasks.* —— app.tasks
    是底座层，agent 只是一个客户端。
  · **铁律**：`app.tasks` 永不 import `app.agent` / `app.services` / `app.routes`
    —— agent/交易能力全部走 components.py 启动期注入（泛化 set_alert_notifier
    模式）。这正是 D-2 时代"cron 不得反向依赖 Web/服务层"的升级形态。
  · 兼容面：存量 function_path 字符串（`cron.cron_tools.xxx`）已由
    `modpath.resolve` / `components.resolve_module_path` 直接归一化到 `app.tasks.*`，
    `app/agent/cron/` 薄壳已删除。

【为什么用 AST 而不是 `in src`】注释/docstring 里必然出现 "app.agent" 字样
（本文件就写了一大段），全文匹配会恒红。故一律解析 Import/ImportFrom 节点，
且相对 import 按文件所在包解析成绝对模块名。

【TDD 说明】①②③是迁移后重新成立的不变量（迁移检查单：迁移当天由红转绿）；
⑤契约 docstring 与 ④薄壳兼容面是防退化钉板。
"""
from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parent.parent
_APP_DIR = _BACKEND / "app"
_TASKS_DIR = _APP_DIR / "tasks"

# ① 对外契约：**外部消费方 → app.tasks** 的导出名（改任一个名字 = 打破 routes/启动器）
_EXPORTS = (
    ("app.tasks.worker", "start_cron_worker"),      # app/__init__.py 启动器
    ("app.tasks.worker", "schedule_job_from_db"),   # registry 创建/更新后武装
    ("app.tasks.worker", "unschedule_job"),         # registry 删除/禁用后撤武装
    ("app.tasks.worker", "get_scheduled_jobs"),     # app/routes/health.py
    ("app.tasks.worker", "subscribe"),              # app/routes/cron.py SSE
    ("app.tasks.worker", "unsubscribe"),            # app/routes/cron.py SSE
    ("app.tasks.worker", "set_alert_notifier"),     # 兼容旧名（委托 components）
    ("app.tasks.worker", "execute_manual_job"),     # routes 手动触发（★ M5）
    ("app.tasks.registry", "create_job"),
    ("app.tasks.registry", "list_jobs"),
    ("app.tasks.registry", "update_job"),
    ("app.tasks.registry", "remove_job"),
    ("app.tasks.registry", "toggle_job"),
    ("app.tasks.registry", "list_runs"),
    ("app.tasks.registry", "dry_run"),
)

# ③ 契约注释里必须列全的**消费方**（搬家/删壳时这里先红 ⇒ 强制同步契约）
_CONSUMER_FILES = (
    _BACKEND / "app" / "__init__.py",
    _BACKEND / "app" / "routes" / "cron.py",
    _BACKEND / "app" / "routes" / "health.py",
    _BACKEND / "app" / "agent" / "tools" / "sysctl" / "schedule_tools.py",
)

# 扫描时排除的目录：tmp/ 一次性探针、del/ 已删文件不构成生产依赖
_SKIP_DIRS = {"tmp", "__pycache__", "del", "migrations"}


def _iter_py(root: Path):
    for p in root.rglob("*.py"):
        if any(part in _SKIP_DIRS for part in p.relative_to(root).parts[:-1]):
            continue
        yield p


def _imported_abs_modules(py_file: Path, pkg_root: Path, base_pkg: str) -> set:
    """解析一个文件 import 到的**绝对模块名**（三形式：绝对 / from-import / 相对）。"""
    tree = ast.parse(py_file.read_text(encoding="utf-8").lstrip("﻿"))
    rel_parts = list(py_file.relative_to(pkg_root).parts[:-1])
    pkg_parts = base_pkg.split(".") + rel_parts
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out.add(a.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                base = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                out.add(".".join(base + ([node.module] if node.module else [])))
            elif node.module:
                out.add(node.module)
    return {m for m in out if m}


def _violations(root: Path, base_pkg: str, banned: tuple) -> list:
    bad = []
    for p in _iter_py(root):
        for mod in _imported_abs_modules(p, _APP_DIR, base_pkg):
            for b in banned:
                if mod == b or mod.startswith(b + "."):
                    bad.append((str(p.relative_to(_BACKEND)), mod))
    return bad


# ── ① 对外导出契约：消费方用到的名字一个都不能少 ────────────────
@pytest.mark.parametrize("mod,name", _EXPORTS)
def test_tasks_export_contract_still_importable(mod, name):
    obj = getattr(importlib.import_module(mod), name, None)
    assert callable(obj), f"`{mod}.{name}` 不可用 —— 消费方（routes/启动器/registry）会 ImportError"


def test_tasks_export_contract_list_is_not_stale():
    """契约表本身要有货（防止有人为了让测试变绿把表清空）。"""
    assert len(_EXPORTS) >= 12, "导出契约被删减了 —— 这正是 D-2「契约未记录」要防的事"


# ── ② 方向红线：app.tasks 不得反向依赖 agent/服务/Web 层（依赖铁律）──
def test_tasks_does_not_import_agent_service_or_web_layer():
    bad = _violations(_TASKS_DIR, "app",
                      ("app.agent", "app.services", "app.routes"))
    assert not bad, (
        "app.tasks 违反依赖铁律（不得 import app.agent/app.services/app.routes，"
        "能力必须走 components 启动期注入）："f" {bad}")


def test_agent_does_not_import_web_layer():
    """全 agent 包不得 import `app.routes`（Web 路由层）。

    ⚠ 只禁 routes、**不禁 services**：finance 工具层复用 `app.services.*`
    是既定策略（筹码唯一内核在服务层），见 D-2 原文。
    """
    bad = _violations(_BACKEND / "app" / "agent", "app", ("app.routes",))
    assert not bad, f"agent 反向依赖 Web 层 ⇒ 成环风险：{bad}"


# ── ③ 契约登记的消费方仍然成立 ─────────────────────────────────
def test_registered_consumers_still_import_tasks():
    """消费方若不再依赖 app.tasks（或新增了消费方），契约注释必须同步 —— 先红。"""
    for f in _CONSUMER_FILES:
        mods = _imported_abs_modules(f, _APP_DIR, "app")
        assert any(m.startswith("app.tasks") for m in mods), (
            f"{f.relative_to(_BACKEND)} 不再 import app.tasks —— "
            "app/tasks/__init__.py 的对外契约（消费方清单）需要同步更新")


# ── ⑤ 契约必须写在代码里（D-2 的根因：以前没记录）────────────────
def test_tasks_package_docstring_records_the_contract():
    init = _TASKS_DIR / "__init__.py"
    doc = ast.get_docstring(ast.parse(init.read_text(encoding="utf-8").lstrip("\\ufeff"))) or ""   # K1：self_check/__init__.py 带 BOM，ast.parse 前剥
    for marker in ("依赖方向", "app/__init__.py", "app/routes/cron.py",
                   "app/routes/health.py", "components"):
        assert marker in doc, (
            f"app/tasks 包 docstring 缺契约要素 {marker!r} —— "
            "D-2 的根因就是『依赖没被记录』，删了这段等于把 D-2 改回未做")


def test_cron_shell_dir_gone():
    """拆壳后 app/agent/cron/ 目录不应再存在。"""
    assert not _APP_DIR.joinpath("agent", "cron").exists(), \
        "app/agent/cron/ 薄壳目录应已删除（cron 已并入 app.tasks.*）"
