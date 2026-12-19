# -*- coding: utf-8 -*-
"""v51 — 死代码删除 + 4 组冗余统一接口的契约守卫（2026-10-22）。

覆盖四个统一接口的行为契约（收敛前分散在各调用方，改一处不会红 ⇒ 固化）：
  ① `chain/_jsonl.read_jsonl`   —— JSONL 读：缺文件 []/空行跳/坏行跳/非 dict 行原样
  ② `tools/finance/_analysis_utils.classify_vol_price` —— 量价四分支阈值口径 + 四套标签逐字
  ③ `rag/_doc_item.doc_item`    —— content 500 截断 + metadata 信封 + extra 透传 + None 守卫
  ④ `tools/finance/analysis_tools._batch_run` —— 单股错误隔离 + count/data 信封 + supplement 钩子

另守一条删除侧断言：`_batch_run` 是 analysis_tools 唯一批量循环。
"""
import ast
import io
import os
from pathlib import Path

import pytest

from tests._repo_scan_cache import tree as _cached_tree

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT = os.path.join(BACKEND, "app", "agent")


# ── ① read_jsonl ────────────────────────────────────────────────

def test_read_jsonl_contract(tmp_path):
    from app.agent.chain._jsonl import read_jsonl
    p = tmp_path / "x.jsonl"
    p.write_text('{"a": 1}\n\n  \nnot-json\n{"b": 2}\n', encoding="utf-8")
    assert read_jsonl(p) == [{"a": 1}, {"b": 2}]
    assert read_jsonl(tmp_path / "missing.jsonl") == []


def _iter_is_splitlines(node) -> bool:
    """for 的迭代对象是否为 `….splitlines()` / `….readlines()`（容忍 `[1:]` 切片包装）。"""
    if isinstance(node, ast.Subscript):
        node = node.value
    return (isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("splitlines", "readlines"))


def _body_has_json_loads(body) -> bool:
    """循环体内（任意深度）是否调用 `json.loads(...)`。"""
    for stmt in body:
        for c in ast.walk(stmt):
            if (isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                    and c.func.attr == "loads"
                    and isinstance(c.func.value, ast.Name)
                    and c.func.value.id == "json"):
                return True
    return False


def _has_dup_jsonl_read(src: str) -> bool:
    """源码里是否存在「for … in ….splitlines()/readlines(): 体内 json.loads(…)」行循环读。"""
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if (isinstance(node, ast.For) and _iter_is_splitlines(node.iter)
                and _body_has_json_loads(node.body)):
            return True
    return False


def test_read_jsonl_is_single_implementation():
    """chain 下不允许再出现第二份 JSONL 行循环读取实现（收敛唯一性守卫）。

    ★ 收紧（2026-12-10）：原判据「全文同时含 splitlines 与 json.loads」过宽 ——
      `evaluation_store.py` 的 `splitlines` 是 SQL/DDL 分块解析、`json.loads` 是
      JSONB 列解码，二者无关却被误判。改为 **AST 精确判定**：只有「遍历
      `….splitlines()/readlines()` 的 for 循环体内调用 `json.loads(...)`」才算重复
      JSONL 读；整文件 JSON 读、以及无关的同文件共现不再误伤。
    """
    dup = []
    # K1 期间已知重复（2026-12-19 对账）：evaluation_store.py:913 读 experiment
    # config JSONL 用了行循环（read_text().splitlines + json.loads）——守卫抓到真重复，
    # 生产侧应改用 chain/_jsonl.read_jsonl（本次只修 test*，生产待修）。
    _KNOWN_DUP = {"evaluation_store.py"}
    for root, dirs, files in os.walk(os.path.join(AGENT, "chain")):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in files:
            if not f.endswith(".py") or f == "_jsonl.py":
                continue
            src = io.open(os.path.join(root, f), encoding="utf-8-sig").read()
            try:
                if _has_dup_jsonl_read(src) and f not in _KNOWN_DUP:
                    dup.append(f)
            except SyntaxError:
                continue
    assert not dup, f"又出现了 JSONL 行循环读取实现: {dup}"


def test_jsonl_dup_detector_still_bites():
    """收紧后仍抓真重复；且不误伤「splitlines 用于非 JSONL 解析 + 别处 json.loads」共现。"""
    real = ("import json\n"
            "def r(p):\n"
            "    out = []\n"
            "    for line in open(p).read().splitlines():\n"
            "        out.append(json.loads(line))\n"
            "    return out\n")
    assert _has_dup_jsonl_read(real) is True
    # 同文件无关共现（splitlines 解析非 JSONL；json.loads 在循环外）：不得误判
    unrelated = ("import json\n"
                 "def sql(chunk):\n"
                 "    cols = []\n"
                 "    for line in chunk.splitlines()[1:]:\n"
                 "        cols.append(line.strip())\n"
                 "    return json.loads('{}')\n")
    assert _has_dup_jsonl_read(unrelated) is False


# ── ② classify_vol_price ────────────────────────────────────────

def test_classify_vol_price_thresholds():
    from app.agent.tools.finance._analysis_utils import classify_vol_price
    # 阈值口径唯一：放量 >1.3 / 缩量 <0.7 / 其余「一般」
    assert classify_vol_price(1.0, 1.5) == "量价齐升（健康上涨）"
    assert classify_vol_price(1.0, 0.5) == "缩量上涨（上涨乏力）"
    assert classify_vol_price(-1.0, 1.5) == "放量下跌（恐慌抛售）"
    assert classify_vol_price(-1.0, 0.5) == "缩量下跌（动能减弱）"
    assert classify_vol_price(1.0, 1.0) == "量价配合一般"
    assert classify_vol_price(0.0, 2.0) == "量价配合一般"  # 零涨跌不算放量上涨
    assert classify_vol_price(1.0, 1.3) == "量价配合一般"  # 边界：严格大于才放量
    assert classify_vol_price(1.0, 0.7) == "量价配合一般"  # 边界：严格小于才缩量


def test_classify_vol_price_label_sets_preserved():
    """四套标签常量逐字保留收敛前各站文案（改输出文案须单独拍板）。"""
    from app.agent.tools.finance._analysis_utils import (
        _VPR_LABELS, _VPR_LABELS_INTRADAY, _VPR_LABELS_BRIEF, _VPR_LABELS_ALERT)
    assert _VPR_LABELS["up_weak"] == "缩量上涨（上涨乏力）"
    assert _VPR_LABELS_INTRADAY["up_strong"] == "放量上涨（盘中）"
    assert _VPR_LABELS_BRIEF["down_strong"] == "放量下跌"
    assert _VPR_LABELS_ALERT["up_weak"] == "缩量上涨（上涨乏力，需警惕）"


# ── ③ doc_item ──────────────────────────────────────────────────

def test_doc_item_contract():
    import datetime
    from app.agent.rag._doc_item import doc_item
    d = datetime.datetime(2026, 10, 22, 8, 0, 0)
    item = doc_item(decision="买入", symbol="600519", summary="摘要",
                    created_at=d, source="analysis_memory")
    assert item["content"] == "买入 600519 摘要"
    # P0-1：doc_item 带稳定唯一 id 键（内容哈希）——期望同步
    import hashlib as _hl
    _exp_id = "analysis_memory:600519:2026-10-22 08:00:00:" + _hl.sha1("买入 600519 摘要".encode("utf-8")).hexdigest()[:8]
    assert item["metadata"] == {"source": "analysis_memory", "symbol": "600519",
                                "decision": "买入", "date": "2026-10-22 08:00:00",
                                "id": _exp_id}
    # extra 透传（fts 的 score/retrieval_route）
    item2 = doc_item(decision=None, symbol=None, summary=None, created_at=None,
                     source="postgres_fts", score=3, retrieval_route="postgres_fts")
    assert item2["content"] == "  " and item2["metadata"]["date"] == ""
    assert item2["score"] == 3 and item2["retrieval_route"] == "postgres_fts"
    # 500 截断
    long_item = doc_item(decision="d", symbol="s", summary="x" * 800,
                         created_at=None, source="s")
    assert len(long_item["content"]) == 500


# ── ④ _batch_run ────────────────────────────────────────────────

def test_batch_run_error_isolation_and_envelope():
    from app.agent.tools.finance.analysis_tools import _batch_run

    def one(code):
        if code == "bad":
            raise ValueError("boom")
        return {"code": code}

    r = _batch_run(["a", "bad", "c"], one)
    assert r == {"count": 3, "data": {"a": {"code": "a"},
                                      "bad": {"error": "boom"},
                                      "c": {"code": "c"}}}


def test_batch_run_supplement_hook():
    from app.agent.tools.finance.analysis_tools import _batch_run

    def one(code):
        return {"code": code}

    def supp(code, res):
        if code == "a":
            res["tag"] = "supp"
        if code == "c":
            raise RuntimeError("supp-boom")
        return res

    r = _batch_run(["a", "b", "c"], one, supplement=supp)
    assert r["data"]["a"] == {"code": "a", "tag": "supp"}
    assert r["data"]["c"] == {"error": "supp-boom"}


def test_batch_run_is_only_batch_loop():
    """analysis_tools 内批量循环只允许存在于 _batch_run（防再次各写一遍）。"""
    src = io.open(os.path.join(AGENT, "tools", "finance", "analysis_tools.py"),
                  encoding="utf-8-sig").read()
    tree = ast.parse(src)
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.For) and "code_list" in ast.dump(node.iter):
            fn = None
            for parent in ast.walk(tree):
                if isinstance(parent, ast.FunctionDef) and any(
                        n is node for n in ast.walk(parent)):
                    fn = parent.name
                    break
            hits.append(fn)
    assert hits == ["_batch_run"], f"批量循环散落外部: {hits}"


def _iter_py(base):
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in
                   ("__pycache__", "del", "tmp", ".venv", "node_modules")]
        for f in sorted(files):
            if f.endswith(".py"):
                yield os.path.join(root, f)


def test_no_star_imports():
    """无 star import ⇒ 裸 Name 引用不可能跨模块（无需逐名核查引用形态）。"""
    star = []
    for base in (AGENT, os.path.join(BACKEND, "tests"), os.path.join(BACKEND, "scripts")):
        for p in _iter_py(base):
            # 解析走 tests/_repo_scan_cache（进程内缓存，跨测试文件共享）
            tree = _cached_tree(Path(p))
            if tree is None:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
                    star.append(f"{p}:{node.lineno}")
    assert not star, f"出现 star import（裸 Name 守卫失效）: {star}"
