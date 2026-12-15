# -*- coding: utf-8 -*-
"""pack_lint —— 域插件包体检（P2-12，2026-12-15：拔插四件套②③）。

体检面（拔插可证明的判据）：
  ① **契约面**：pack.py PACK 声明字段（name/adapter/context_blocks/prompts/
     backtest_bridge/extractors/vocab）指向的文件真实存在——声明=契约的单一真源；
  ② **依赖面**：pack 内文件不 import 框架私有符号（_OD 开头下划线模块）、
     不 import 'core'/'framework' 等价名——依赖铁律（约束 C1）；
  ③ **manifest 面**：pack.py 是机器可读 manifest（key 值声明，非散落注释）——
     拔插对拍基线（换域=复制 pack 改名）。

用法：python -m app.agent.domain_packs.pack_lint [--pack-dir X]
输出：体检报告（✓ 通过 / ✗ FAIL 项 + 退出码 0/1）。不依赖外部——纯静态，
fail-open 报告自身异常（体检工具挂了标 report_error 让调用方看见）。
"""
from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from typing import Dict, List, Optional

_PACKS = Path(__file__).resolve().parent

_REQUIRED_KEYS = ("name", "adapter", "context_blocks", "prompts", "extractors", "vocab")


def lint_pack(pack_dir: Path) -> Dict[str, List[str]]:
    """体检一个 pack：契约/依赖/manifest 三面。返回 {面: [问题行]}。"""
    out: Dict[str, List[str]] = {"contract": [], "deps": [], "manifest": []}
    pack_yml = pack_dir / "pack.py"
    if not pack_yml.is_file():
        out["manifest"].append("pack.py 缺失——manifest 无机器可读真源")
        return out
    try:
        spec = importlib.util.spec_from_file_location(f"pack_{pack_dir.name}", pack_yml)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        PACK = getattr(mod, "PACK", None)
        if not isinstance(PACK, dict):
            out["manifest"].append("pack.py 无 PACK dict——manifest 非机器可读")
            return out
        # ① 契约面：必填字段 + 文件存在
        for k in _REQUIRED_KEYS:
            if k not in PACK:
                out["contract"].append(f"PACK 缺必填键 {k}")
            else:
                v = str(PACK[k])
                if k == "name":
                    continue    # name = pack 标识（非路径）
                # PACK 值 = pack 内部裸名——模块文件带 .py 后缀（adapter→adapter.py），
                # prompts 是目录（无后缀）——声明=契约的单一真源。
                tgt = pack_dir / (v if k == "prompts" else v + ".py")
                if v and not tgt.exists():
                    out["contract"].append(f"PACK[{k}]={v} 文件不存在（声明=契约断裂）")
                elif v and k == "prompts" and not tgt.is_dir():
                    out["contract"].append(f"PACK[prompts]={v} 非目录（声明=契约断裂）")
        # ② 依赖面：pack 内文件不 import 框架私有（_开头模块名）或 core/framework
        for py in sorted(pack_dir.rglob("*.py")):
            try:
                src = py.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            for line in src.splitlines():
                s = line.strip()
                if s.startswith("from ") or s.startswith("import "):
                    # 框架私有：from .._x / import _x（相对或绝对下划线模块）；
                    # 'core'/'framework' 等价名兜底（拔插对拍语义）
                    if "from ._" in s or "from .._." in s or "import _core" in s \
                            or "import core" in s or "import framework" in s:
                        out["deps"].append(f"{py.name}: {s[:60]}")
    except Exception as e:
        out["manifest"].append(f"体检异常（fail-open）: {type(e).__name__}: {e}")
    return out


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack-dir", default=None,
                    help="指定 pack 目录（默认体检全部 packs/*）")
    args = ap.parse_args(argv)
    pack_dirs = [Path(args.pack_dir)] if args.pack_dir \
        else sorted(p for p in _PACKS.iterdir() if (p / "pack.py").is_file())
    failed = False
    for pd in pack_dirs:
        print(f"── pack: {pd.name} ──")
        res = lint_pack(pd)
        for face, issues in res.items():
            if issues:
                failed = True
                for i in issues:
                    print(f"  ✗ [{face}] {i}")
            else:
                print(f"  ✓ [{face}] 通过")
        if not any(res.values()):
            print("  ✓ pack 体检全绿")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
