# -*- coding: utf-8 -*-
"""pack_lint —— 域插件包体检（P2-12，2026-12-15：拔插四件套②③）。

体检面（拔插可证明的判据）：
  ① **契约面**：pack.py PACK 声明字段（name/adapter/context_blocks/prompts/
     backtest_bridge/extractors/vocab）指向的文件真实存在——声明=契约的单一真源；
  ② **依赖面**：pack 内文件不 import 框架私有符号（_OD 开头下划线模块）、
     不 import 'core'/'framework' 等价名——依赖铁律（约束 C1）；
  ③ **manifest 面**：pack.py 是机器可读 manifest（key 值声明，非散落注释）——
     拔插对拍基线（换域=复制 pack 改名）；
  ④ **组合根面**（2026-12-19 批次4）：`wiring.PACK_BINDINGS` 声明的每个绑定都能
     解析到 pack 内真实文件（模块可见、属性存在、scan_targets 文件在）——
     绑定表是唯一允许写域名的位置，必须与 pack 实体对得上。

用法：python -m app.agent.domain_packs.pack_lint [--pack-dir X]
输出：体检报告（[OK] 通过 / [FAIL] FAIL 项 + 退出码 0/1）。不依赖外部——纯静态，
fail-open 报告自身异常（体检工具挂了标 report_error 让调用方看见）。
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import sys
from pathlib import Path
from typing import Dict, List, Optional

_PACKS = Path(__file__).resolve().parent
_AGENT_ROOT = _PACKS.parent       # app/agent —— 相对导入还原的基准

_REQUIRED_KEYS = ("name", "adapter", "context_blocks", "prompts",
                  "backtest_bridge", "extractors")

# M8（2026-12-26）：组合根绑定键必须在此登记（= 有框架消费方）——未登记的新键
# 即"死绑定"（旧物资 vocab/core_order/dim_tools/scan_targets/single_target 已清理）。
# 新增绑定时同步在此登记消费方；删消费方必须同批删绑定点。
_LIVE_BINDING_KEYS = {
    "context_blocks": "wiring.blocks ← qd_service",
    "adapter": "chain/adapter.domain_adapter ← evaluator/kline_feed/universe_stats",
    "extractors": "trace_collector",
    "summary_projectors": "tools/_observe",
    "tool_hints": "qd_agent._notify_tool_called",
    "deliverables": "qd_agent.step",
    # 2026-12-28（P0-3）：软提醒（只提醒不拦）——消费方是任务拼装处
    "soft_notes": "wiring.soft_notes ← qd_service._prefetch",
    "outcome_extra_keys": "chain/evaluation_store",
    # 2027-01-01：域 claim 判定实现（原 chain/resolver._RESOLVERS 字面量迁出）
    "resolver": "chain/resolver.resolve_claim ← 域分派（wiring.resolve(dom,'resolver')）",
    # 2027-01-01：域盘后维护 job（自动重训闭环）——消费方 chain/maintenance
    "post_market_jobs": "wiring.post_market_jobs ← chain/maintenance.run_post_market_maintenance",
}

# 依赖面判据（约束 C1 / 拔插化，2026-12-19 P1-7）：
#   · pack 是 PLUGIN——不许 import 任何 `_` 私有模块（框架私有实现）；
#   · 不许 core/framework 等价名；
#   · 不许反向 import 消费层（chain/plan/capabilities/qd_*）——那是装配 pack 的框架侧；
#   · 相对导入不得越出 agent 目录。
# 判据按 **AST 解析后的模块前缀** 做：字符串包含法识别不了 `from ...log` /
# `from app...` 这类本仓真实形态（删/改目标后 lint 全绿 = 硬规则没有守卫）。
_CONSUMER_LAYERS = ("chain", "plan", "capabilities")
_CONSUMER_PREFIXES = ("qd_",)
_FORBIDDEN_TOPS = ("core", "framework")


def _package_parts(py: Path) -> List[str]:
    """文件所在包相对 app/agent 的段（domain_packs/finance/x.py -> [domain_packs, finance]）。"""
    try:
        rel = py.resolve().relative_to(_AGENT_ROOT)
    except Exception:
        return []
    return list(rel.with_suffix("").parts[:-1])


def _strip_host_prefix(segs: List[str]) -> List[str]:
    """绝对导入剥掉宿主前缀（app.agent./backend_api_python.app.agent.），只留 agent 内段。"""
    if "agent" in segs:
        return segs[segs.index("agent") + 1:]
    return segs


def _import_targets(py: Path, tree: ast.AST):
    """产出 (模块段列表 | None, 原文标签)；None = 相对导入越出 agent 目录。"""
    pkg = _package_parts(py)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append((_strip_host_prefix(alias.name.split(".")), alias.name))
        elif isinstance(node, ast.ImportFrom):
            mod = [s for s in (node.module or "").split(".") if s]
            label = "." * node.level + (node.module or "")
            if not node.level:
                out.append((_strip_host_prefix(mod), label))
                continue
            up = node.level - 1
            if up > len(pkg):
                out.append((None, label))
                continue
            base = pkg[:len(pkg) - up] if up else list(pkg)
            out.append((base + mod, label))
    return out


def _deps_issues(py: Path) -> List[str]:
    """单个 pack 文件的依赖面问题（AST 模块前缀判定）。"""
    try:
        src = py.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return [f"{py.name}: import 面无法解析（{type(e).__name__}: {e}）"]
    issues: List[str] = []
    for segs, label in _import_targets(py, tree):
        if segs is None:
            issues.append(f"{py.name}: {label} 越出 agent 目录")
            continue
        if not segs:
            continue
        if any(s.startswith("_") and not s.startswith("__") for s in segs):
            issues.append(f"{py.name}: {label} 引入 `_` 私有模块")
            continue
        if segs[0] in _FORBIDDEN_TOPS:
            issues.append(f"{py.name}: {label} 依赖 core/framework 等价名")
            continue
        if segs[0] in _CONSUMER_LAYERS or str(segs[0]).startswith(_CONSUMER_PREFIXES):
            issues.append(f"{py.name}: {label} 反向 import 消费层 {segs[0]}")
    return issues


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
        # ② 依赖面：pack 是 PLUGIN——import 目标按 AST 解析后的模块前缀判定
        #    （字符串包含法识别不了 `from ...log` / `from app...` 等真实形态）。
        for py in sorted(pack_dir.rglob("*.py")):
            out["deps"].extend(_deps_issues(py))
    except Exception as e:
        out["manifest"].append(f"体检异常（fail-open）: {type(e).__name__}: {e}")
    return out


def lint_bindings() -> Dict[str, List[str]]:
    """组合根体检：`PACK_BINDINGS` 每个绑定都能解析到 pack 内真实文件。

    判据（比"文件存在"更严）：模块可见 + 属性存在（`wiring.require`）、
    context_blocks 每个块名可装载、scan_targets 的 json 在盘上。
    返回 {"bindings": [问题行]}；空 = 全绿。
    """
    out: Dict[str, List[str]] = {"bindings": []}
    try:
        from . import wiring
    except Exception as e:      # noqa: BLE001 —— 体检自身异常要让调用方看见
        out["bindings"].append(f"wiring 不可导入: {type(e).__name__}: {e}")
        return out
    for domain, spec in sorted(wiring.PACK_BINDINGS.items()):
        spec = spec if isinstance(spec, dict) else {}
        pd = _PACKS / domain
        if not pd.is_dir():
            out["bindings"].append(f"{domain}: pack 目录不存在 {pd}")
            continue
        # ① context_blocks：声明名 vs 实际可装载名
        declared = spec.get("context_blocks") or {}
        loaded = wiring.blocks(domain)
        missing = [n for n in declared if n not in loaded]
        for name in missing:
            out["bindings"].append(f"{domain}.context_blocks[{name}] 装载失败")
        # ② 其余绑定点：先查是否登记了消费方（死绑定直接报错），再 require + 文件落位
        for key in spec:
            if key == "context_blocks":
                continue
            if key not in _LIVE_BINDING_KEYS:
                out["bindings"].append(
                    f"{domain}.{key} 无消费者登记（死绑定；登记表见 _LIVE_BINDING_KEYS）")
                continue
            if isinstance(spec[key], dict):
                # dict-of-refs（如 post_market_jobs: {job名: 引用}）：逐个内部 ref 解析校验
                for sub_name, sub_ref in (spec[key] or {}).items():
                    if not isinstance(sub_ref, str) or not sub_ref:
                        out["bindings"].append(
                            f"{domain}.{key}[{sub_name}] 非字符串引用")
                        continue
                    try:
                        wiring._load_ref(sub_ref)
                    except Exception as e:  # noqa: BLE001
                        out["bindings"].append(
                            f"{domain}.{key}[{sub_name}]={sub_ref} 解析失败: "
                            f"{type(e).__name__}: {e}")
                continue
            if key == "scan_targets":
                p = _PACKS / str(spec[key])
                if not p.is_file():
                    out["bindings"].append(f"{domain}.scan_targets={spec[key]} 文件不存在")
                continue
            ref = spec[key]
            if isinstance(ref, str):
                # 2026-12-29：`^` 前缀 = 本包之外的兄弟包（与 wiring._load_ref 同一
                # 契约；投影器迁到 tools/finance/projections.py 后需要）。文件落位
                # 按 agent 根解析，其余引用仍要求在本 pack 目录内。
                sibling = ref.startswith("^")
                raw_ref = ref[1:] if sibling else ref
                mod_path = raw_ref.partition(":")[0].split(".")
                if sibling:
                    f = _AGENT_ROOT / ("/".join(mod_path) + ".py")
                    if not f.is_file():
                        out["bindings"].append(
                            f"{domain}.{key}={ref} 目标文件不存在 {f}")
                        continue
                elif len(mod_path) < 2 or mod_path[0] != domain:
                    out["bindings"].append(
                        f"{domain}.{key}={ref} 引用不在本 pack 内（组合根只绑本域）")
                    continue
                else:
                    f = pd / ("/".join(mod_path[1:]) + ".py")
                    if not f.is_file():
                        out["bindings"].append(f"{domain}.{key}={ref} 目标文件不存在 {f}")
                        continue
            try:
                wiring.require(domain, key)
            except Exception as e:  # noqa: BLE001 —— 收集全部问题，不首错即停
                out["bindings"].append(f"{domain}.{key} 解析失败: {type(e).__name__}: {e}")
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
                    print(f"  [FAIL] [{face}] {i}")
            else:
                print(f"  [OK] [{face}] 通过")
        if not any(res.values()):
            print("  [OK] pack 体检全绿")
    print("── 组合根 PACK_BINDINGS ──")
    bind_res = lint_bindings()
    issues = bind_res.get("bindings") or []
    if issues:
        failed = True
        for i in issues:
            print(f"  [FAIL] [bindings] {i}")
    else:
        print("  [OK] [bindings] 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
