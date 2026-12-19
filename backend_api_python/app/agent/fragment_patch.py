# -*- coding: utf-8 -*-
"""片段补丁（fragment patch）—— 挂在片段上的「用法微调经验」（A1，2026-12-19 TraeCode）。

【定位】它**不是片段本体**，也不进 `skills/`；只是针对某个片段（以目录名为锚）记录
"上次踩过的坑 / 纠偏提示"，在该片段下次被加载时附在末尾。命名为 fragment_patch
（而不是任何带 skill 关键字的标识），避免与真正的技能注册表混为一谈。

【存储】`agent_path("state", "fragment_patch")/<fragment>.jsonl`，env
`QD_FRAGMENT_PATCH_DIR` 可覆盖（相对路径锚定 agent 根）。每行一条记录：
    {ts, last_seen, fragment, source_hash, kind, text, hits}
  · source_hash = 片段源文件（SKILL.md）正文 sha256 前 12 位。源文一改 ⇒ 旧补丁
    自动失效（避免「源文已修好、旧坑还在提示」）；
  · kind = failure（执行失败）/ quirk（纠偏：换参死螺旋等）；
  · hits / last_seen 供去重与排序：同 (kind, text) 重复出现只累加次数。

【模式】env `QD_FRAGMENT_PATCH` = off | shadow | active，**默认 shadow**：
  · off    —— 不写不读；
  · shadow —— 写 + 累加 hits，**不注入**（先观测污染率，再决定开注入）；
  · active —— 读侧按 `hits × 0.5^(age_days/halflife)` 排序，注入前 N 条。
其余旋钮（全部 env，脏值回落默认）：
  QD_FRAGMENT_PATCH_MAX            单片段保留条数（默认 40）
  QD_FRAGMENT_PATCH_INJECT         active 注入条数（默认 3）
  QD_FRAGMENT_PATCH_HALFLIFE_DAYS  时间衰减半衰期（默认 30）
  QD_FRAGMENT_PATCH_TEXT_CHARS     单条文本上限（默认 200）

【易错点】
  · 读写一律 fail-open：补丁是增益层，挂了不能影响片段注入/执行（只记 debug）。
  · 哈希拿不到（片段不在目录/无正文）⇒ 读侧返回空：宁可无补丁，也不注入无法
    校验是否过期的补丁；写侧仍可落一条空哈希记录（等下次正文可见再校验）。
  · 片段名做文件名白名单化，防 `../` 路径穿越；同名文件跨片段混入的行读侧丢弃。
  · 并发写走 `utils.jsonl_io.update_jsonl`（文件锁 + 原子写），不裸写整文件。
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .log import logger
from .paths import anchored_path
from .utils.env_helpers import _env_float, _env_int
from .utils.jsonl_io import read_jsonl, update_jsonl

_MODES = ("off", "shadow", "active")
_KINDS = ("failure", "quirk")
_DEFAULT_MODE = "shadow"


def _mode() -> str:
    """当前模式（off/shadow/active）：脏值回落 shadow（默认先观测不注入）。"""
    raw = (os.getenv("QD_FRAGMENT_PATCH") or "").strip().lower()
    return raw if raw in _MODES else _DEFAULT_MODE


def mode() -> str:
    """对外只读模式名（测试/观测用）。"""
    return _mode()


def _dir() -> Path:
    """补丁目录：env 可覆盖，相对路径锚定 agent 根。"""
    return anchored_path("QD_FRAGMENT_PATCH_DIR", "state/fragment_patch")


def _max_records() -> int:
    return _env_int("QD_FRAGMENT_PATCH_MAX", 40, min_value=1, log=True)


def _inject_max() -> int:
    return _env_int("QD_FRAGMENT_PATCH_INJECT", 3, min_value=1, log=True)


def _halflife_days() -> float:
    return _env_float("QD_FRAGMENT_PATCH_HALFLIFE_DAYS", 30.0, min_value=0.0, log=True)


def _text_chars() -> int:
    return _env_int("QD_FRAGMENT_PATCH_TEXT_CHARS", 200, min_value=20, log=True)


def _safe_name(fragment: str) -> str:
    """片段名 → 安全文件名（白名单化，防路径穿越；空名退化为 _invalid）。"""
    s = re.sub(r"[^0-9A-Za-z_.-]", "_", str(fragment or "").strip())[:80].strip("._")
    return s or "_invalid"


def _file_for(fragment: str) -> Path:
    return _dir() / f"{_safe_name(fragment)}.jsonl"


def _default_catalog():
    """惰性取全局片段目录适配器（避免 ← agent 的导入环）。"""
    try:
        from .agent import skills as _cat
        return _cat
    except Exception:
        return None


def _resolve(fragment: str, catalog: Any = None):
    """名字归一：显示名 → 目录名（canonical）；同时取回条目信息与目录适配器。"""
    cat = catalog if catalog is not None else _default_catalog()
    raw = str(fragment or "").strip()
    info = None
    getter = getattr(cat, "get", None)
    if callable(getter):
        try:
            info = getter(raw)
        except Exception:
            info = None
    name = str(getattr(info, "name", "") or raw).strip()
    return name, info, cat


def _source_hash(info: Any) -> str:
    """片段源文（SKILL.md）正文 sha256 前 12 位；拿不到正文 → 空串（读侧据此不注入）。"""
    try:
        if info is None:
            return ""
        body = str(getattr(info, "body", "") or "")
        if not body:
            dp = str(getattr(info, "dir_path", "") or "")
            md = Path(dp) / "SKILL.md" if dp else None
            if md is not None and md.is_file():
                body = md.read_text(encoding="utf-8", errors="replace")
        if not body:
            return ""
        return hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
    except Exception:
        return ""


def _clean_text(value: Any) -> str:
    """补丁文本归一：空白折叠 + 定长截断（同一错误不同空白不产生两条记录）。"""
    s = re.sub(r"\s+", " ", str(value or "")).strip()
    return s[: _text_chars()]


def _as_ts(value: Any) -> float:
    """时间戳容错：epoch 数字 / ISO 字符串都接受，异常 → 0（排序时垫底）。"""
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value or "").strip()
    if not s:
        return 0.0
    try:
        return float(s)
    except ValueError:
        pass
    try:
        return time.mktime(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return 0.0


def _sanitize_rec(row: Any) -> Optional[Dict[str, Any]]:
    """把一行变成规范记录；不可用的行返回 None（坏行/空文本直接跳过）。"""
    if not isinstance(row, dict):
        return None
    fragment = str(row.get("fragment") or "").strip()
    text = _clean_text(row.get("text"))
    if not fragment or not text:
        return None
    kind = str(row.get("kind") or "failure")
    if kind not in _KINDS:
        kind = "failure"
    try:
        hits = max(1, int(row.get("hits") or 1))
    except (TypeError, ValueError):
        hits = 1
    return {
        "ts": _as_ts(row.get("ts")),
        "last_seen": _as_ts(row.get("last_seen") or row.get("ts")),
        "fragment": fragment,
        "source_hash": str(row.get("source_hash") or ""),
        "kind": kind,
        "text": text,
        "hits": hits,
    }


def _score(rec: Dict[str, Any], now: float) -> float:
    """排序分：命中次数 × 时间衰减。半衰期 <= 0 ⇒ 不衰减。"""
    hl = _halflife_days()
    hits = float(rec.get("hits") or 1)
    if hl <= 0:
        return hits
    age_days = max(0.0, (now - float(rec.get("last_seen") or 0.0)) / 86400.0)
    return hits * (0.5 ** (age_days / hl))


def record(fragment: str, kind: str, text: Any, catalog: Any = None) -> bool:
    """写入一条片段补丁（同 kind+text 去重累加 hits）；off 模式不写。永不抛。

    Returns: True=已落盘；False=被跳过（off/空文本/写失败）。
    """
    if _mode() == "off":
        return False
    name, info, _ = _resolve(fragment, catalog)
    body = _clean_text(text)
    if not name or not body:
        return False
    kind = kind if kind in _KINDS else "failure"
    now = time.time()
    kh = _source_hash(info)
    path = _file_for(name)

    def _mut(rows: List[Dict[str, Any]]) -> None:
        keep: List[Dict[str, Any]] = []
        hit: Optional[Dict[str, Any]] = None
        for raw in rows:
            rec = _sanitize_rec(raw)
            if rec is None or rec["fragment"] != name:
                continue
            if rec["kind"] == kind and rec["text"] == body:
                hit = rec
                continue
            keep.append(rec)
        if hit is not None:
            hit["hits"] = int(hit.get("hits") or 1) + 1
            hit["last_seen"] = now
            if kh:
                hit["source_hash"] = kh
            keep.append(hit)
        else:
            keep.append({
                "ts": now, "last_seen": now, "fragment": name,
                "source_hash": kh, "kind": kind, "text": body, "hits": 1,
            })
        keep.sort(key=lambda r: _score(r, now), reverse=True)
        rows[:] = keep[:_max_records()]

    try:
        update_jsonl(path, _mut)
        return True
    except Exception as e:
        logger.debug("[fragment-patch] 写入跳过(fail-open) %s: %s: %s",
                     name, type(e).__name__, e)
        return False


def record_failure(fragment: str, error: Any, catalog: Any = None) -> bool:
    """执行失败归因的语义入口（kind=failure）。"""
    return record(fragment, "failure", error, catalog=catalog)


def record_quirk(fragment: str, note: Any, catalog: Any = None) -> bool:
    """纠偏归因的语义入口（kind=quirk，如换参死螺旋）。"""
    return record(fragment, "quirk", note, catalog=catalog)


def load(fragment: str, catalog: Any = None) -> List[Dict[str, Any]]:
    """读取该片段**当前源文哈希**下的补丁，按衰减分降序；off/无法校验 → []。"""
    if _mode() == "off":
        return []
    name, info, _ = _resolve(fragment, catalog)
    if not name:
        return []
    kh = _source_hash(info)
    if not kh:
        return []
    now = time.time()
    out: List[Dict[str, Any]] = []
    for raw in read_jsonl(_file_for(name)):
        rec = _sanitize_rec(raw)
        if rec is None or rec["fragment"] != name:
            continue
        if rec.get("source_hash") != kh:
            continue
        out.append(rec)
    out.sort(key=lambda r: _score(r, now), reverse=True)
    return out[:_inject_max()]


def render(fragment: str, catalog: Any = None) -> str:
    """渲染注入块：仅 active 模式、有命中时返回文本；否则空串（零痕迹）。"""
    if _mode() != "active":
        return ""
    items = load(fragment, catalog)
    if not items:
        return ""
    name = str(items[0].get("fragment") or fragment or "").strip()
    lines = [f"[片段补丁·{name}·上次踩坑，先规避]"]
    for it in items:
        lines.append(f"- {it['text']}")
    return "\n".join(lines)


def status() -> Dict[str, Any]:
    """观测快照（诊断/测试用，不参与决策）。"""
    return {
        "mode": _mode(),
        "dir": str(_dir()),
        "max_records": _max_records(),
        "inject_max": _inject_max(),
        "halflife_days": _halflife_days(),
        "text_chars": _text_chars(),
    }