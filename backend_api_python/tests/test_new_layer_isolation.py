# -*- coding: utf-8 -*-
"""新层隔离约束（用户裁定 2026-10-26）。

允许依赖：
  · `app.utils.*`        —— 基础接口（日历、日志…），明确允许；
  · `app.data_sources.dispatch` / `provider_pool.*` —— 新层自身；
  · `app.data_sources.normalizer` / `rate_limiter` / `em_http`
    —— 纯转换、全局限速、东财 HTTP 层（**均非上游取数接口**）。

禁止依赖：
  · `app.market_cn.*`            —— 生产业务模块，替换期要删的就是它；
  · `app.services.*` / `app.data_providers.*` / `app.agent.*` —— 其它上游/上层；
  · `app.data_sources.coordinator` / `provider`(legacy) / `cn_stock` / `base` —— 旧数据源层。
    （`provider_pool` 前缀与 legacy `provider` 不同，比较时按“模块段”匹配，不会误伤。）

另锁一条（2026-10-27 起改为接入点白名单）：生产模块可 import 新层，但仅限
test_new_layer_wiring_allowlist 登记的入口文件 —— 原「只实现、不接入」已随
Phase C（index.py 改走 coord_index）退役。
"""

from __future__ import annotations

import ast
import pathlib

import pytest

APP = pathlib.Path(__file__).resolve().parents[1] / "app"
# 2026-10-28：原为手写文件清单，新增 provider 文件不会被自动覆盖（本批次 8 个
# 新 provider 就漏检了）。改为按目录展开 —— 新层边界是「结构」而非「文件名」。
NEW_FILES = sorted(
    list((APP / "data_sources").glob("coord_*.py"))
    + [APP / "data_sources" / "dispatch.py"]
    + [p for d in sorted((APP / "data_sources").glob("provider_*")) if d.is_dir()
       for p in sorted(d.glob("*.py"))]
)

ALLOWED = (
    "app.utils",
    "app.data_sources.dispatch",
    "app.data_sources.coord_pool",
    "app.data_sources.coord_tape",
    "app.data_sources.provider_pool",
    "app.data_sources.provider_tape",
    "app.data_sources.provider_basic",
    "app.data_sources.provider_index",
    "app.data_sources.normalizer",
    "app.data_sources.rate_limiter",
    "app.data_sources.em_http",
)
FORBIDDEN = (
    "app.market_cn",
    "app.services",
    "app.data_providers",
    "app.data_sources.coordinator",
    "app.data_sources.provider",     # legacy 扁平 provider（注意：不是 provider_pool）
    "app.data_sources.cn_stock",
    "app.data_sources.base",
    "app.agent",
)


def _imports(path: pathlib.Path):
    tree = ast.parse(path.read_text("utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            yield node.module, node.lineno
        elif isinstance(node, ast.Import):
            for a in node.names:
                yield a.name, node.lineno


def _hits(mod: str, prefix: str) -> bool:
    return mod == prefix or mod.startswith(prefix + ".")


@pytest.mark.parametrize("path", NEW_FILES, ids=lambda p: p.name)
def test_no_forbidden_imports(path):
    bad = []
    for mod, lineno in _imports(path):
        if not mod.startswith("app."):
            continue
        if any(_hits(mod, f) for f in FORBIDDEN):
            bad.append("%s:%d -> %s" % (path.name, lineno, mod))
        elif not any(_hits(mod, a) for a in ALLOWED):
            bad.append("%s:%d -> %s（不在允许清单，需先评估）" % (path.name, lineno, mod))
    assert not bad, "新层出现越界依赖：\n" + "\n".join(bad)


def test_market_cn_is_read_only_source_of_copy():
    """复制是**生成期**行为：新层运行期不得 import market_cn（本用例即证明）。"""
    for path in NEW_FILES:
        mods = [m for m, _ in _imports(path)]
        assert not any(m.startswith("app.market_cn") for m in mods), path.name
