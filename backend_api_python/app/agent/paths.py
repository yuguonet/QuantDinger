# -*- coding: utf-8 -*-
"""agent 子项目路径锚点（单一来源）—— 支撑 agent 目录可迁移。

【原则】`app/agent` 是 QuantDinger 的可迁移子项目：把 `agent/` 目录挪到
`backend_api_python` 下任意位置（仍作 `app.*` 子包），内部路径仍成立、代码近零改动。

  · `AGENT_ROOT`   —— agent 子项目根（= 本文件所在的 `app/agent` 目录）。
    **agent 自己的运行产物（data / tmp / traces 等）一律以它为根**，随 agent
    一起搬迁；默认在 agent 下，可用 env 覆盖到别处。
  · `backend_root()` —— 跨子项目所需的 backend 根（`app` 包所在目录）。用**向上
    搜索 marker**（`app/__init__.py`）定位，**不依赖固定深度**，agent 搬深搬浅都能
    找到；仅供 sys.path / backtest 子进程 cwd / `.env` / `.git` 等"跨到 backend"用。
    `QD_BACKEND_ROOT` env 可显式指定。

`tools/`、`skills/` 是插件根，按名扫描（可各自独立迁移），不在本约束内。

为什么新增它：此前各模块用 `Path(__file__).resolve().parents[3]`（= backend）当根，
一旦把 agent 目录搬深/搬浅就整体错位（多根脏目录的根因）。收敛到本模块后，
"根"只有两处定义、且都与 agent 的嵌套深度解耦。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

# agent 子项目根：本文件位于 app/agent/paths.py ⇒ parent 即 app/agent
AGENT_ROOT: Path = Path(__file__).resolve().parent

# 跨子项目 backend 根缓存（向上搜索一次即可）
_BACKEND_ROOT_CACHE: "Optional[Path]" = None


def backend_root() -> Path:
    """返回 backend 根（`app` 包所在目录）。**与 agent 的嵌套深度无关**。

    解析优先级：env `QD_BACKEND_ROOT`（存在即用） > 从 AGENT_ROOT 向上搜索第一个
    含 `app/__init__.py` 的目录 > 兜底 `AGENT_ROOT.parents[1]`（旧 `parents[3]` 的近似）。
    结果缓存（进程内一次）。
    """
    global _BACKEND_ROOT_CACHE
    if _BACKEND_ROOT_CACHE is not None:
        return _BACKEND_ROOT_CACHE

    env = (os.getenv("QD_BACKEND_ROOT") or "").strip()
    if env and Path(env).is_dir():
        _BACKEND_ROOT_CACHE = Path(env).resolve()
        return _BACKEND_ROOT_CACHE

    p: Path = AGENT_ROOT
    for _ in range(16):  # 足够覆盖任意合理嵌套
        if (p / "app" / "__init__.py").is_file():
            _BACKEND_ROOT_CACHE = p
            return p
        if p.parent == p:
            break
        p = p.parent

    # marker 未找到（非常规布局）：退回旧语义近似（app/agent → app → backend）
    _BACKEND_ROOT_CACHE = AGENT_ROOT.parents[1] if len(AGENT_ROOT.parents) > 1 else AGENT_ROOT
    return _BACKEND_ROOT_CACHE


def agent_path(*parts: str) -> Path:
    """agent 内运行产物路径：`agent_path("data", "pairs")` → `AGENT_ROOT/data/pairs`。"""
    return AGENT_ROOT.joinpath(*parts)


def anchored_path(env_name: str, default_rel: str) -> Path:
    """`AGENT_*_FILE` 类路径解析：绝对路径原样用，相对路径锚定 `AGENT_ROOT`。

    【为什么必须锚定】同一份配置在不同 CWD 下会落到两个文件：
      CLI（cwd=backend_api_python/）→ backend_api_python/traces/…
      Flask（cwd=app/agent）→ app/agent/traces/…
    实测踩坑：E2E 新 run 写在一处，核对脚本却读到另一处 6 小时前的旧 run。

    2026-12-19 从 `utils/tracing.py` 迁入：legacy 追踪链（AgentTraceRecorder）退役，
    但 evaluator 的健康探针落盘仍需要这个锚定口径，所以 helper 留在层中性的 paths。
    """
    raw = (os.getenv(env_name) or "").strip() or default_rel
    p = Path(raw).expanduser()
    return p if p.is_absolute() else AGENT_ROOT / p


def metrics_dir() -> Path:
    """agent 度量产物目录（单一事实源）：`data/metrics/`——持久化运行产物目录。

    【为什么收敛到这】daily_metrics / accuracy_baseline / claim_extract_divergence
    等度量 JSONL 此前在 metrics.py / accuracy_baseline.py / intake.py 三处各自
    硬编码 `AGENT_ROOT / "data" / "metrics"`——再迁一次目录要改三处、易漏。
    收敛后改这里一处即全链路跟随（2027-01-01 从 tmp/metrics 迁入 data/metrics 时收敛）。

    可用 env `QD_METRICS_DIR` 覆盖（绝对路径原样用，相对路径锚定 `AGENT_ROOT`），
    口径与 `anchored_path` 一致。默认 `data/metrics`（持久化目录，非 tmp 临时区）。
    """
    return anchored_path("QD_METRICS_DIR", "data/metrics")
