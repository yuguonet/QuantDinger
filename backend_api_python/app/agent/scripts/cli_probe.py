# -*- coding: utf-8 -*-
"""cli 探针 + Agent 组件/数据链路体检（2026-12-26 新增，按验收需求）。

目标（对应用户验收需求）：
  1. 运行 cli.py（--info / --list-tools / --list-skills），验证结果通道干净、
     组件可正常装载（stdout 不得混入 mimoagent 就绪日志）；
  2. 测试各种组件：域卡片（domain_profiles）、卡片注册表（cards registry）、
     chain 评估组件（schema / judgment / evaluator / card_judge / kline_feed / store）、
     data 数据链路（data/ 缓存文件 + chain 数据侧）、工具面（ToolProvider）；
  3. 检查数据链路是否缺陷：模块导入、数据文件存在且可解析、DB 可达、关键符号存在；
  4. 静态分析冗余调用：同文件重复定义函数、同文件重复 import 同一模块、
     跨文件重复顶层定义（候选重复造轮子）；
  5. 分析输出结果的深度：SkillReport / 卡片裁判 / 域卡片 / 评估树 的字段是否只有浅结论。

运行（.venv 已装全部依赖；需从 backend_api_python 下执行，让 `import app.*` 可用）：
  python app/agent/scripts/cli_probe.py            # 全量：组件断言 + 静态分析 + 输出深度
  python app/agent/scripts/cli_probe.py --no-cli   # 跳过 CLI 子进程，仅组件/静态/深度

退出码：全部 check 通过=0；存在 check FAIL=1；冗余调用/输出深度为「观察项」，
不判失败（它们是分析结论，不是回归断言）。

前置环境（缺则相应断言按失败记录）：
  - .venv Python 3.12（含 mimoagent / psycopg2 / dotenv 等）
  - backend_api_python/.env 已配置 DATABASE_URL（探针会加载 .env）
  - PostgreSQL 可达（card_judge.judge / PG 前置断言依赖）
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve()
AGENT_DIR = HERE.parent.parent            # app/agent
BACKEND_ROOT = AGENT_DIR.parent.parent    # backend_api_python
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# 探针自身用绝对导入（遵循 qd_smoke 口径：不把包目录塞 sys.path，避免模块双份/状态互不可见）。
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BACKEND_ROOT, ".env"), override=False)
except ImportError:
    pass

PASS: list = []          # True=PASS / False=FAIL
FINDINGS: list = []      # 观察项（冗余调用 / 输出深度），不判 FAIL
_LAST_CARD_JUDGE: dict = None


def check(name: str, cond: bool, detail: str = "") -> bool:
    """记录一项断言。返回 True=PASS / False=FAIL。"""
    if cond:
        PASS.append(True)
        print(f"  [PASS] {name}" + (f" — {detail}" if detail else ""))
        return True
    PASS.append(False)
    print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))
    return False


# ════════════════════════════════════════════════════════════════
# 1. cli.py 运行（结果通道）
# ════════════════════════════════════════════════════════════════

def _venv_python() -> str:
    """取 .venv 内 python（未找到则回退当前解释器）。"""
    repo = BACKEND_ROOT.parent
    p = repo / ".venv" / "Scripts" / "python.exe"
    if p.exists():
        return str(p)
    print("[probe] 未找到 .venv/Scripts/python.exe，回退当前解释器")
    return sys.executable


def _run_cli(args: list, timeout: int = 180):
    """运行 cli.py 子命令，返回 (rc, stdout, stderr)。"""
    py = _venv_python()
    cmd = [py, "-m", "app.agent.cli", *args]
    env = os.environ.copy()
    env.setdefault("LOG_LEVEL", "INFO")
    proc = subprocess.run(
        cmd, cwd=str(BACKEND_ROOT), env=env,
        capture_output=True, text=True, errors="replace", timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def section_cli() -> None:
    print("\n== 1. cli.py 运行（结果通道） ==")
    py = _venv_python()
    rc, out, err = _run_cli(["--info"])
    check("cli --info 退出码 0", rc == 0, f"rc={rc}")
    check("cli --info stdout 含标题与配置",
          "QuantDinger Agent — CLI" in out and "版本:" in out and "技能:" in out,
          out.strip().splitlines()[:4])
    check("cli --info stdout 干净（无 mimoagent 就绪日志）",
          "ripgrep" not in out and "mimoagent-qd" not in out,
          "stdout 未混入 mimoagent 日志")
    check("cli --info stderr 含收口日志（日志已钉 stderr）",
          "mimoagent-qd" in err, "stderr 存在 mimoagent-qd 就绪日志")

    rc, out, err = _run_cli(["--list-tools"])
    check("cli --list-tools 退出码 0", rc == 0, f"rc={rc}")
    check("cli --list-tools stdout 含工具面清单",
          "[wrench] 工具面" in out and "finance" in out and "common" in out
          and "web_search" in out, out.strip().splitlines()[:2])

    rc, out, err = _run_cli(["--list-skills"])
    check("cli --list-skills 退出码 0", rc == 0, f"rc={rc}")
    check("cli --list-skills stdout 含技能清单（非空）",
          "[skills] 可用技能" in out and len(out.strip().splitlines()) > 3,
          out.strip().splitlines()[:5])


# ════════════════════════════════════════════════════════════════
# 2. 域卡片（domain_profiles）
# ════════════════════════════════════════════════════════════════

def section_domain_profiles() -> None:
    print("\n== 2. 域卡片（domain_profiles） ==")
    from app.agent import domain_profiles as dp

    domains = list(dp.registered_domains())
    check("registered_domains 含 finance 与 code",
          "finance" in domains and "code" in domains, str(domains))
    fp = dp.load_profile("finance")
    check("load_profile(finance) 返回非空", fp is not None)
    check("finance 卡片带 subject（标的类）", fp is not None and fp.subject is not None)
    has_domain_tools = fp is not None and bool(fp.domain_tools)
    check("finance 卡片含领域内容段（prompts/policy 非空）",
          fp is not None and bool(fp.prompts) and bool(fp.policy),
          (f"prompts={len(fp.prompts) if fp and fp.prompts else 0} "
           f"policy={len(fp.policy) if fp and fp.policy else 0}") if fp else "")
    if fp is not None and not has_domain_tools:
        FINDINGS.append(
            "输出深度观察: finance 卡片 domain_tools 留空（域拔插化实施记录已标注的已知偏差）")
    check("kind 派生一致：kind_to_domain(subject.kind)==finance",
          fp is not None and dp.kind_to_domain(fp.subject.kind) == "finance",
          fp.subject.kind if fp else "")
    cp = dp.load_profile("code")
    check("code 卡片 subject 为 None（纯工具域，符合设计）",
          cp is not None and cp.subject is None)


# ════════════════════════════════════════════════════════════════
# 3. 卡片注册表（cards registry）
# ════════════════════════════════════════════════════════════════

def section_cards_registry() -> None:
    print("\n== 3. 卡片注册表（cards registry） ==")
    from app.agent.cards import registry
    from app.agent.cards.runtime import CardRuntime

    rt = CardRuntime()
    specs = registry.load_registry(rt)
    check("卡片注册表非空", len(specs) > 0, f"{len(specs)} 张卡")
    required = ("id", "name", "kind", "status", "impl", "hooks", "metrics",
                "switch_env", "switch_default")
    bad = [s.id for s in specs if not all(hasattr(s, k) for k in required)]
    check("每张卡必填字段齐全", not bad, str(bad[:5]))
    bad_kind = [s.id for s in specs if s.kind not in ("online", "prompt", "offline", "asset")]
    check("每张卡 kind 合法", not bad_kind, str(bad_kind[:5]))
    bad_status = [s.id for s in specs if s.effective_status() not in
                  ("draft", "shadow", "active", "disabled")]
    check("每张卡 effective_status 合法", not bad_status, str(bad_status[:5]))
    missing_impl = [s.id for s in specs
                    if s.impl and not (Path(s.path) / s.impl).exists()
                    and not Path(s.path).exists()]
    check("每张卡目录路径存在", not missing_impl, str(missing_impl[:5]))
    module_bad = [s.id for s in specs if s.module is None]
    check("非 prompt/asset 卡均完成模块装载",
          not [s.id for s in specs
               if s.kind not in ("prompt", "asset") and s.module is None],
          f"模块缺失: {module_bad[:5]}" if module_bad else "")


# ════════════════════════════════════════════════════════════════
# 4. chain 评估组件
# ════════════════════════════════════════════════════════════════

def section_chain() -> None:
    print("\n== 4. chain 评估组件 ==")
    from app.agent.chain import (card_judge, evaluator, kline_feed, judgment, store, schema)

    check("chain 模块导入成功", True, "schema/judgment/evaluator/kline_feed/store/card_judge 均导入")
    from app.agent.chain.schema import FactorItem, Layer, SkillReport
    check("SkillReport/FactorItem/Layer 存在",
          SkillReport is not None and FactorItem is not None and Layer is not None)
    check("SkillReport 含内容主体（analysis/factors/output_data）",
          all(k in SkillReport.__dataclass_fields__ for k in
              ("analysis", "factors", "output_data")),
          str(sorted(SkillReport.__dataclass_fields__)))
    check("SkillReport 含叠加buff（score/confidence/direction/signal）",
          all(k in SkillReport.__dataclass_fields__ for k in
              ("score", "confidence", "direction", "signal")),
          str(sorted(SkillReport.__dataclass_fields__)))
    check("SkillReport 含调用/缺失记录（tools_called/missing_data/status/error）",
          all(k in SkillReport.__dataclass_fields__ for k in
              ("tools_called", "missing_data", "status", "error")),
          str(sorted(SkillReport.__dataclass_fields__)))
    check("judgment 关键函数存在且视界口径一致",
          hasattr(judgment, "record_judgments") and hasattr(judgment, "extract_pending")
          and hasattr(judgment, "looks_like_holds") and judgment.HORIZONS == ("T+1", "T+3", "T+5"),
          str(judgment.HORIZONS))
    check("evaluator 关键函数存在",
          hasattr(evaluator, "auto_evaluate") and hasattr(evaluator, "evaluate_pending")
          and hasattr(evaluator, "update_weights") and hasattr(evaluator, "get_eval_report"))
    check("card_judge 关键函数存在（judge）", hasattr(card_judge, "judge"))
    check("kline_feed 关键函数存在（daily_bars/market_bars/enough）",
          hasattr(kline_feed, "daily_bars") and hasattr(kline_feed, "market_bars")
          and hasattr(kline_feed, "enough"))
    check("store 关键函数存在（save_tree/query_roots/upsert_weight/get_factor_weights）",
          hasattr(store, "save_tree") and hasattr(store, "query_roots")
          and hasattr(store, "upsert_weight") and hasattr(store, "get_factor_weights"))

    # 轻量运行 card_judge（读库样本；样本不足时 verdict=insufficient，不抛错）
    try:
        summary = card_judge.judge()
        _LAST_CARD_JUDGE = summary
        cards = summary.get("cards", []) if isinstance(summary, dict) else []
        check("card_judge.judge 运行成功（读库出判定）",
              isinstance(summary, dict) and bool(cards)
              and all("verdict" in c for c in cards),
              f"n_cards={len(cards)} n_samples={summary.get('n_samples')}")
    except Exception as e:
        check("card_judge.judge 运行成功（读库出判定）", False,
              f"{type(e).__name__}: {e}")


# ════════════════════════════════════════════════════════════════
# 5. 数据链路（data/ 缓存文件 + DB 可达）
# ════════════════════════════════════════════════════════════════

def _json_ok(path: Path):
    """校验 JSON 文件可读且顶层是 dict/list。返回 (ok, detail)。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        ok = isinstance(data, (dict, list))
        detail = "" if ok else f"顶层非 dict/list: {type(data).__name__}"
        return ok, detail
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _jsonl_ok(path: Path):
    """校验 JSONL 每行都可解析。返回 (ok, (rows, bad), detail)。"""
    try:
        rows = bad = 0
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    json.loads(s)
                    rows += 1
                except Exception:
                    bad += 1
        ok = (bad == 0)
        return ok, (rows, bad), "" if ok else f"坏行 {bad}（总行 {rows}）"
    except Exception as e:
        return False, (-1, -1), f"{type(e).__name__}: {e}"


def section_data_chain() -> None:
    print("\n== 5. 数据链路（data/ 缓存 + DB 可达） ==")
    base = AGENT_DIR / "data"

    p_json = base / "market_cn_cache" / "northbound_daily.json"
    ok, detail = _json_ok(p_json)
    check("market_cn_cache 缓存文件存在且为合法 JSON", ok,
          f"{p_json.name} {detail}" if detail else f"{p_json.name} ok")

    ok, detail = _json_ok(base / "calib" / "coefs_cal1.json")
    check("calib 系数文件存在且为合法 JSON", ok, f"{base / 'calib' / 'coefs_cal1.json'} {detail}")

    for name in ("pairs", "daily_universe", "evidence", "context_frames"):
        p = base / name / f"{name}_2026-12.jsonl"
        ok, (rows, bad), detail = _jsonl_ok(p)
        check(f"{name}_2026-12.jsonl 存在且可解析", ok,
              f"{p.name} 行 {rows} 坏行 {bad}" if (rows, bad) else f"{p.name} {detail}")

    nonempty = []
    for n in ("calib", "context_frames", "daily_universe", "evidence", "market_cn_cache", "pairs"):
        d = base / n
        if d.is_dir() and any(d.rglob("*")):
            nonempty.append(n)
    check("data 各子目录均非空", nonempty == ["calib", "context_frames", "daily_universe",
                                              "evidence", "market_cn_cache", "pairs"], str(nonempty))

    pg_reason = None
    try:
        from app.utils.db_postgres import get_pg_connection
        with get_pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        pg_reason = "OK"
    except Exception as e:
        pg_reason = f"{type(e).__name__}: {e}"
    check("PostgreSQL 可达（数据链路前置）", pg_reason == "OK", pg_reason)


# ════════════════════════════════════════════════════════════════
# 6. 工具面
# ════════════════════════════════════════════════════════════════

def section_tool_face() -> None:
    print("\n== 6. 工具面 ==")
    from app.agent.qd_tool_face import warmup_tool_face
    from app.agent.tools._base import ToolProvider

    warm = warmup_tool_face()
    provider = ToolProvider.get_or_build()
    names = provider.get_tool_names() or []
    check("工具面预热完成且非空", len(names) >= 50, f"{len(names)} 个工具")
    by_domain: dict = {}
    for n in names:
        by_domain.setdefault(provider.get_domain(n) or "?", []).append(n)
    doms = sorted(by_domain)
    check("工具面含 finance/common/code 域",
          {"finance", "common", "code"} <= set(doms), str(doms))
    fn = provider.get_functions() or []
    check("web_search 属 common 域且已注册",
          "web_search" in fn and provider.get_domain("web_search") == "common",
          provider.get_domain("web_search") if "web_search" in fn else "未注册")
    check("公共工具（activate_tools/read_skill/read_artifact）在面",
          {"activate_tools", "read_skill", "read_artifact"} <= set(fn),
          str(sorted(n for n in fn if n in {"activate_tools", "read_skill", "read_artifact"}))[:120])


# ════════════════════════════════════════════════════════════════
# 7. 冗余调用静态分析
# ════════════════════════════════════════════════════════════════

def _iter_py_files():
    for p in sorted(AGENT_DIR.rglob("*.py")):
        parts = p.parts
        skip = ("__pycache__" in parts or "tmp" in parts or "tests" in parts
                or ".temp" in parts)
        if skip:
            continue
        yield p


def section_redundant() -> None:
    print("\n== 7. 冗余调用静态分析 ==")
    file_defs: dict = {}
    file_dups: list = []        # (file, name, count)
    file_import_dups: list = []  # (file, module, count)
    for p in _iter_py_files():
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"  [skip] {p.name} 解析失败: {type(e).__name__}: {e}")
            continue
        names: dict = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                names.setdefault(node.name, 0)
                names[node.name] += 1
        for name, c in names.items():
            if c > 1:
                file_dups.append((str(p), name, c))
        imported: dict = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    imported[a.name] = imported.get(a.name, 0) + 1
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod:
                    imported[mod] = imported.get(mod, 0) + 1
        for mod, c in imported.items():
            if c > 1:
                file_import_dups.append((str(p), mod, c))
        for name in names:
            file_defs.setdefault(name, set()).add(str(p))

    print(f"  分析文件数: {sum(1 for _ in _iter_py_files())}（排除 tmp/__pycache__/tests/.temp）")
    if file_dups:
        print("  [REDUNDANT] 同文件重复定义函数（多次定义=冗余风险）:")
        for f, n, c in file_dups:
            print(f"    - {f}: {n} x{c}")
    else:
        print("  [REDUNDANT] 同文件重复定义函数：无")
    if file_import_dups:
        print("  [REDUNDANT] 同文件重复 import 同一模块（同一份代码重复依赖）:")
        for f, mod, c in file_import_dups:
            print(f"    - {f}: {mod} x{c}")
    else:
        print("  [REDUNDANT] 同文件重复 import：无")
    cross = [(n, sorted(fs)) for n, fs in sorted(file_defs.items()) if len(fs) > 1]
    if cross:
        print(f"  [REDUNDANT] 跨文件重复顶层定义（候选重复造轮子，共 {len(cross)} 组）:")
        for n, fs in cross:
            print(f"    - {n}: {len(fs)} 个文件 -> {', '.join(fs)}")
    else:
        print("  [REDUNDANT] 跨文件重复顶层定义：无")
    print(f"  冗余调用统计: 同文件重复定义={len(file_dups)} 同文件重复import={len(file_import_dups)} "
          f"跨文件重复顶层定义组={len(cross)}")

    for f, n, c in file_dups + file_import_dups:
        FINDINGS.append(f"冗余调用: {f}: {n} x{c}")
    for n, fs in cross:
        FINDINGS.append(f"重复定义: {n} 跨 {len(fs)} 文件")


# ════════════════════════════════════════════════════════════════
# 8. 输出结果深度检查
# ════════════════════════════════════════════════════════════════

def section_output_depth() -> None:
    print("\n== 8. 输出结果深度检查 ==")
    from app.agent.chain.schema import Layer, SkillReport
    from app.agent import domain_profiles as dp

    fields = set(SkillReport.__dataclass_fields__)
    core = {"analysis", "factors", "output_data"}
    buff = {"score", "confidence", "direction", "signal"}
    check("SkillReport 含内容主体（analysis/factors/output_data）",
          all(k in fields for k in core), str(sorted(fields)))
    check("SkillReport 含叠加buff（score/confidence/direction/signal）",
          all(k in fields for k in buff), str(sorted(fields)))

    if _LAST_CARD_JUDGE is not None:
        cards = _LAST_CARD_JUDGE.get("cards", [])
        sample = cards[0] if cards else {}
        has_horizon = bool(cards) and all(
            isinstance(c, dict) and "by_horizon" in c and "verdict" in c for c in cards)
        print(f"  [depth] card_judge 单卡字段: {sorted(sample.keys())}")
        check("卡片裁判输出含视界明细+verdict（有率差，非仅状态）",
              has_horizon and bool(cards),
              f"cards={len(cards)} fields={sorted(sample.keys())}")

    fp = dp.load_profile("finance")
    fp_fields = set(fp.__dict__.keys()) if fp is not None else set()
    check("域卡片含领域专属段（prompts/policy/domain_tools/patterns/keywords）",
          fp is not None and all(k in fp_fields for k in
                                 ("prompts", "policy", "domain_tools", "patterns", "domain_keywords")),
          str(sorted(fp_fields)))
    check("评估树分层定义（chain/skill/tool）",
          all(L.value in ("chain", "skill", "tool") for L in
              (Layer.CHAIN, Layer.SKILL, Layer.TOOL)),
          str([L.value for L in
               (Layer.CHAIN, Layer.SKILL, Layer.TOOL)]))

    if not (fields & core):
        FINDINGS.append("输出深度观察: SkillReport 缺少 analysis/factors/output_data（偏浅）")


# ════════════════════════════════════════════════════════════════
# 主入口
# ════════════════════════════════════════════════════════════════

def main() -> int:
    parser = argparse.ArgumentParser(description="cli 探针 + 组件/数据链路体检")
    parser.add_argument("--no-cli", action="store_true", help="跳过 CLI 子进程运行")
    args = parser.parse_args()

    PASS.clear()
    FINDINGS.clear()
    try:
        if not args.no_cli:
            section_cli()
        section_domain_profiles()
        section_cards_registry()
        section_chain()
        section_data_chain()
        section_tool_face()
        section_redundant()
        section_output_depth()
    except Exception:
        traceback.print_exc()
        print("\n[probe] 探针整体异常", file=sys.stderr)

    n_pass = sum(1 for x in PASS if x)
    n_fail = sum(1 for x in PASS if not x)
    print("\n===== 汇总 =====")
    print(f"断言 PASS {n_pass} / FAIL {n_fail}（观察项 {len(FINDINGS)} 条）")
    return 1 if n_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
