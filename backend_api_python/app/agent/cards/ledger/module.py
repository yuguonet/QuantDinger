# -*- coding: utf-8 -*-
"""ledger 卡 Phase 1：只写/只读现役 tool_io，补记失败与非数据调用。

设计（评审实锤修正版）：
- 成功数据调用已经由 `tools/_observe.py::_ledger_append` 落 tool_io；
  本卡**只读**，不重复写工具完成台账。
- 失败调用（_fn_adapter 失败路径不落盘）、非数据工具、规划播种、
  ledger_note 由本卡补记（内存，flush 为合并视图；不新建逐调用文件）。
- coverage 在失败行补齐前只叫 `ledger_coverage_data`，另记 tool_call_total。
"""
from __future__ import annotations
from ...paths import AGENT_ROOT, backend_root

from typing import Any, Dict, List, Tuple
import json
import time
import threading
from pathlib import Path

from ...log import logger
from ..runtime import Effect


_LOCK = threading.RLock()
_RUNS: Dict[str, Dict[str, Any]] = {}
_MAX_RUNS = 256


def _run_id(ctx: dict) -> str:
    rid = str((ctx or {}).get("run_id") or "").strip()
    if rid:
        return rid
    try:
        from ...qd_hooks import current_run_id
        return str(current_run_id() or "") or "adhoc"
    except Exception:
        return "adhoc"


def _state(run_id: str) -> Dict[str, Any]:
    with _LOCK:
        st = _RUNS.get(run_id)
        if st is None:
            st = {"started": time.time(), "tool_calls": 0, "supp": [],
                  "summary": "", "notes": []}
            _RUNS[run_id] = st
            if len(_RUNS) > _MAX_RUNS:
                # 简单 TTL/LRU：按开始时间淘汰最老
                for k in sorted(_RUNS, key=lambda x: _RUNS[x].get("started", 0))[:len(_RUNS) - _MAX_RUNS]:
                    _RUNS.pop(k, None)
        return st


def _parts(result: Any) -> Tuple[bool, str, Dict[str, Any]]:
    if isinstance(result, dict):
        return (result.get("success", True) is not False,
                str(result.get("output") or ""),
                dict(result.get("metadata") or {}))
    ok = getattr(result, "success", True) is not False
    return ok, str(getattr(result, "output", result) or ""), dict(getattr(result, "metadata", {}) or {})


def _toolio_dir() -> Path:
    try:
        from ...tools import _observe
        return Path(_observe.LEDGER_DIR)
    except Exception:
        return AGENT_ROOT / "traces" / "tool_io"


def _safe_seg(s: str) -> str:
    try:
        from ...tools._observe import _safe_seg as f
        return f(s)
    except Exception:
        import re
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", s or "x")[:80] or "x"


def _toolio_rows(run_id: str) -> List[dict]:
    p = _toolio_dir() / f"{_safe_seg(run_id)}.jsonl"
    if not p.is_file():
        return []
    rows = []
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
                if isinstance(o, dict):
                    rows.append(o)
            except Exception:
                continue
    except Exception:
        return []
    return rows


def _pointer(out: str) -> str:
    """out_file → ``read_artifact`` 可解析句柄（实现见 runtime.artifacts 单一口径）。

    【为什么不能用 basename】台账是压缩后的"数据指针地图"：2026-12-19 前这里只写
    basename，而原件在 ``<artifact_root>/run_<id>/`` 下，``read_artifact`` 的相对路径
    按 artifact 根解析 ⇒ 模型拿着 basename 根本打不开，只能重查（重付 token + 重等）。
    """
    if not out:
        return "inline"
    try:
        from ...runtime.artifacts import artifact_pointer
        return artifact_pointer(out) or str(out)
    except Exception:
        return str(out)


def _summary(st: dict, rows: List[dict]) -> str:
    lines = ["【分析台账（本轮已取事实）】"]
    seen = 0
    for r in rows:
        if seen >= 22:
            break
        tool = str(r.get("tool") or "?")
        rec = r.get("records")
        out = str(r.get("out_file") or "")
        ts = str(r.get("ts") or "")
        stamp = ts[11:16] if len(ts) >= 16 else ""     # HH:MM，数据时点是量化取数的关键口径
        lines.append(f"- {tool} | {stamp} | records={rec} | {_pointer(out)}")
        seen += 1
    for s in (st.get("supp") or [])[:8]:
        kind = s.get("kind")
        tool = s.get("tool")
        if kind == "failure":
            lines.append(f"- {tool} | 失败：{str(s.get('error') or '')[:80]}")
        else:
            lines.append(f"- {tool} | 非数据调用")
    if not rows and not st.get("supp"):
        lines.append("- （本轮无工具调用）")
    lines.append(f"- 统计：tool_calls={st.get('tool_calls', 0)} "
                 f"tool_io={len(rows)} supplement={len(st.get('supp') or [])}")
    return "\n".join(lines[:30])


def _on_post_action(ctx: dict) -> List[Effect]:
    st = _state(_run_id(ctx))
    action = ctx.get("action") if isinstance(ctx.get("action"), dict) else {}
    tool = str(action.get("tool") or ctx.get("tool") or "")
    params = action.get("params") if isinstance(action.get("params"), dict) else {}
    ok, output, meta = _parts(ctx.get("result"))
    st["tool_calls"] = int(st.get("tool_calls") or 0) + 1
    if not ok:
        st["supp"].append({"kind": "failure", "tool": tool,
                           "args": params, "error": output[:200]})
    else:
        # 成功数据工具由 observe 落 tool_io；无 out_file 的按非数据调用补记
        out_file = meta.get("out_file") or ("<path>" in output and "observe")
        if not out_file:
            st["supp"].append({"kind": "non_data", "tool": tool, "args": params})
    return []


def corpus(run_id: str, cap: int = 20000) -> str:
    """Phase 2 读取点：把本轮 tool_io 原件正文分工具段拼成语料（封顶）。

    P0-2 前置 A（2026-12-15）：每段加 `== tool=工具名 ==` 标注头——
    out_file 首段即工具名（`_build_name` 语义）；L2b"标注工具的输出含该数字"
    按段切片查（扁平拼接无归因时跨工具数字归属模糊）。
    """
    import os as _os
    rows = _toolio_rows(run_id)
    parts: List[str] = []
    total = 0
    for r in rows:
        p = str(r.get("out_file") or "")
        if not p:
            continue
        try:
            text = Path(p).read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        if not text:
            continue
        # 分工具段：工具名 = out_file 基名去哈希/时间戳后缀（get_kline_<hash>_<ts>_<uuid> → get_kline）
        import re as _re
        _m = _re.match(r"^(.+?)_[0-9a-f]{8}_[0-9]{8}-[0-9]{6}_[0-9a-f]{4,}", _os.path.basename(p))
        _tool = _m.group(1) if _m else _os.path.basename(p).split("_")[0]
        parts.append("== tool=%s ==\n%s" % (_tool, text))
        total += len(_tool) + len(text)
        if total >= cap:
            break
    return "\n".join(parts)[:cap]


def _on_pre_deliver(ctx: dict) -> List[Effect]:
    run_id = _run_id(ctx)
    st = _state(run_id)
    rows = _toolio_rows(run_id)
    summary = _summary(st, rows)
    st["summary"] = summary
    numerator = len(rows) + len(st.get("supp") or [])
    # 分母至少覆盖分子（smoke/adhoc 场景 wrapper 计数可能少于 tool_io 行），
    # 覆盖率封顶 1.0，禁止出现 10.0 这类不可比数值。
    denom = max(int(st.get("tool_calls") or 0), numerator)
    cov = min(1.0, (float(numerator) / float(denom))) if denom else 0.0
    effs = [
        Effect("metric", {"metric": "ledger_coverage_data", "value": round(cov, 4),
                          "window": "run", "card_id": "ledger", "card_version": 1}),
        Effect("metric", {"metric": "tool_call_total", "value": denom,
                          "window": "run", "card_id": "ledger", "card_version": 1}),
    ]
    # 停用卡在 runtime.emit 已整体跳过（effective_status == disabled），此处无需再判。
    effs.append(Effect("inject_context", summary))
    return effs


def _on_compact(ctx: dict) -> List[Effect]:
    # 每次压缩都**重算**：缓存只在首次压缩时是对的；同轮第二次压缩（模型自查 +
    # 轮界强压）若复用旧 summary，压缩后挂回的台账会缺后段新取的数据。
    st = _state(_run_id(ctx))
    st["summary"] = _summary(st, _toolio_rows(_run_id(ctx)))
    return [Effect("inject_context", st["summary"])]


def _on_replan(ctx: dict) -> List[Effect]:
    st = _state(_run_id(ctx))
    brief = (st.get("summary") or "")[:1200]
    if brief:
        return [Effect("inject_context", "【回炉台账摘要】\n" + brief)]
    return []


def _on_post_deliver(ctx: dict) -> List[Effect]:
    with _LOCK:
        _RUNS.pop(_run_id(ctx), None)
    return []


def register(rt, card) -> None:
    rt.register(card, "post_action", _on_post_action, priority=20)
    rt.register(card, "pre_deliver", _on_pre_deliver, priority=20)
    rt.register(card, "post_deliver", _on_post_deliver, priority=20)
    rt.register(card, "on_compact", _on_compact, priority=30)
    rt.register(card, "on_replan", _on_replan, priority=30)