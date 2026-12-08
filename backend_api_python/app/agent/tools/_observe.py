# -*- coding: utf-8 -*-
"""观测层 —— 全系统唯一裁切点 + 唯一落盘点（规格《观测层落盘与分页开窗》§4.2/§4.3）。

【职责】工具如实返回全量后，由本模块统一：
  ① 全量落盘（原始数据 = 唯一真源，窗口 ⊆ 落盘内容，sha256 可验证）；
  ② 按字节/行数预算开窗，产出「指针行 + 窗口 + footer」观测文本喂 LLM；
  ③ footer 精确声明边界 + 续读地址（说真话，禁止谎称完整）；
  ④ 台账（traces/tool_io/<run_id>.jsonl）逐调用追加，只由本模块写。

【不变式】I1 唯一裁切点（其它任何地方不得再裁长度/条数）；I2 原始完整落盘；
I3 footer 与实际裁切一致；I4 框架层 max_observation_length=0（不与本模块叠加）。

【纯函数】零 LLM、零领域词、零注册表依赖（除 run_id 解析），便于单测。
落盘/台账失败一律 fail-open：降级为纯窗口输出 + 逐字披露错误，绝不假称已存。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Optional, Tuple

# ── 配置项（§8，唯一权威维度是字节；行数仅与 read.py 同源常量）────────────────────
MAX_BYTES = int(os.getenv("QD_OBS_MAX_BYTES", "51200"))
MAX_LINES = int(os.getenv("QD_OBS_MAX_LINES", "2000"))
FIELD_MAX_BYTES = int(os.getenv("QD_OBS_FIELD_MAX_BYTES", "2000"))
SPILL_BYTES = int(os.getenv("QD_OBS_MAX_SPILL_BYTES", str(64 * 1024 * 1024)))
NAME_RAND = int(os.getenv("QD_OBS_NAME_RAND", "6"))
SPILL_ALWAYS = os.getenv("QD_OBS_SPILL_ALWAYS", "1").strip().lower() not in ("0", "false", "off")
RETENTION_DAYS = int(os.getenv("QD_OBS_RETENTION_DAYS", "7"))
OBS_DIR = os.getenv("QD_OBS_DIR", "tmp/tool_output")
LEDGER_DIR = os.getenv("QD_OBS_LEDGER_DIR", "traces/tool_io")

# footer 文案（§5：标签照抄 read.py，文案按记录语义）
_F_CAP = "(Output capped at {kb} KB. Showing records {a}-{b} of {total}. Use offset={nxt} to continue.)"
_F_FULL = "(End of data - total {total} records)"
_F_DICT_CAP = "(Output capped at {kb} KB. Showing partial of 1 record. Use read(file_path) to page the full JSON.)"
_F_FAIL = "full output could not be saved: {err}"
# 单次落盘超上限（§4.3 J）：不落盘 + 逐字披露，绝不假称已存。
_F_SPILL = ("full output could not be saved: exceeds QD_OBS_MAX_SPILL_BYTES "
            "({size} > {limit} bytes)")

# Windows 文件名禁用字符（含控制字符）。会话 id 形如 cli:<pid> 的冒号在此列——
# 直接用做路径会 [WinError 267] 目录名无效。收敛为合法单段是落盘前的前置。
_UNSAFE_SEG = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_seg(s: str, fallback: str = "run") -> str:
    """把任意字符串收敛为一个合法文件/目录名段（Windows 非法字符换 `_`，去尾部空格/点）。"""
    seg = _UNSAFE_SEG.sub("_", str(s or "")).strip().rstrip(" .")
    return seg or fallback


def _resolve_run_id(run_id: Optional[str]) -> str:
    """run_id 解析：显式入参 > qd_hooks 会话绑定 > env QD_RUN_ID > adhoc 时间戳。"""
    if run_id:
        return str(run_id)
    try:
        from ..qd_hooks import current_session_id
        sid = current_session_id()
        if sid:
            return str(sid)
    except Exception:
        pass
    env = os.getenv("QD_RUN_ID")
    if env:
        return str(env)
    return "adhoc-" + time.strftime("%Y%m%d-%H%M%S")


def _payload_form(payload: Any) -> str:
    """形态判定：list → jsonl；dict → json；str → txt；其它 → reject。"""
    if isinstance(payload, list):
        return "jsonl"
    if isinstance(payload, dict):
        return "json"
    if isinstance(payload, str):
        return "txt"
    return "reject"


def _dump_text(payload: Any, form: str) -> str:
    """全量序列化为落盘文本（list 紧凑 JSONL / dict indent=2 / str 原样）。"""
    if form == "jsonl":
        return "\n".join(
            json.dumps(r, ensure_ascii=False, default=str) for r in payload) + "\n"
    if form == "json":
        return json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    return payload  # txt


def _truncate_str(s: str, limit: int) -> str:
    """单字段截断：按 UTF-8 字节边界不裂半个汉字；超限则标 (field truncated to N bytes)。"""
    if len(s.encode("utf-8")) <= limit:
        return s
    raw = s.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
    return raw + f"…(field truncated to {limit} bytes)"


def _truncate_fields(obj: Any) -> Any:
    """递归截断超长字符串字段（仅用于观测窗口；原始数据仍完整落盘）。"""
    if isinstance(obj, str):
        return _truncate_str(obj, FIELD_MAX_BYTES)
    if isinstance(obj, dict):
        return {k: _truncate_fields(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_truncate_fields(v) for v in obj]
    return obj


def _window_text(full: str, form: str, budget: int, max_lines: int) -> Tuple[str, int, bool]:
    """按字节 + 行数双预算切窗口（UTF-8 边界，不裂半个汉字）。返回 (窗口, 记录数, capped)。

    list：逐行累加字节到预算即停（行 = 记录，行号即续读地址）；
    dict/txt：按字符累加字节到预算即停。
    """
    if len(full.encode("utf-8")) <= budget and _count_records(form, full) <= max_lines:
        return full, _count_records(form, full), False
    if form == "jsonl":
        lines, used = [], 0
        for ln in full.splitlines():
            b = len(ln.encode("utf-8")) + 1
            if used + b > budget or len(lines) >= max_lines:
                break
            lines.append(ln)
            used += b
        return "\n".join(lines), len(lines), True
    # json / txt：按字符累加（UTF-8 字节近似）
    used, out = 0, []
    for ch in full:
        b = len(ch.encode("utf-8"))
        if used + b > budget:
            break
        out.append(ch)
        used += b
    return "".join(out), 1, True


def _count_records(form: str, full: str) -> int:
    if form == "jsonl":
        return len([ln for ln in full.splitlines() if ln.strip()])
    return 1


def _atomic_write(path: Path, text: str) -> None:
    """先写 .tmp 再 os.replace（Windows 上 os.replace 是原子替换，rename 会崩）。"""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _try_spill(out_file: Path, text: str) -> "Optional[str]":
    """尝试落盘；成功返回 None，失败返回错误首行（不抛，交调用方逐字披露）。

    含 mkdir（目标目录名非法/权限）与原子写两处潜在 OSError——统一在此收口，
    避免 NotADirectoryError 等向上冒泡打断工具链（P0）。
    """
    try:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(out_file, text)
        return None
    except OSError as e:
        s = str(e).strip()
        return s.splitlines()[0] if s else type(e).__name__


def _rmtree(path: Path) -> None:
    """递归删除目录（fail-open，绝不阻断）。"""
    try:
        for child in path.iterdir():
            if child.is_dir():
                _rmtree(child)
            else:
                child.unlink()
        path.rmdir()
    except Exception:
        pass


def _sweep_once() -> None:
    """保留期清理：lazy 每天一次，删过期 run 目录 + *.tmp；fail-open，绝不阻断主链。

    只动 OBS_DIR（tmp/tool_output），不动 LEDGER_DIR（traces/tool_io）。
    以 marker 文件记上次清扫日，避免每次调用都全扫。
    """
    try:
        root = Path(OBS_DIR)
        if not root.exists():
            return
        marker = root / ".sweep_stamp"
        today = time.strftime("%Y%m%d")
        try:
            if marker.read_text(encoding="utf-8") == today:
                return
        except Exception:
            pass
        now = time.time()
        budget = RETENTION_DAYS * 86400
        for child in root.iterdir():
            try:
                if child.is_dir():
                    if now - child.stat().st_mtime > budget:
                        _rmtree(child)
                elif child.suffix == ".tmp":
                    if now - child.stat().st_mtime > 86400:
                        child.unlink()
            except Exception:
                continue
        marker.write_text(today, encoding="utf-8")
    except Exception:
        pass


def _ledger_append(ledger_dir: Path, run_id: str, row: dict) -> None:
    """台账逐调用追加（每 run 一份文件，Windows 下结构上无跨进程冲突）。"""
    try:
        ledger_dir.mkdir(parents=True, exist_ok=True)
        with (ledger_dir / f"{_safe_seg(run_id)}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass  # 台账失败不阻塞主链（fail-open）


def _build_name(tool: str, args: dict, ext: str, ts: str) -> str:
    args8 = hashlib.sha256(
        json.dumps(args, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()[:8]
    rand = hashlib.sha256(os.urandom(16)).hexdigest()[:NAME_RAND]
    return f"{tool}_{args8}_{ts}_{rand}.{ext}"


def _wrap(obs: str, out_file: str, ftype: str) -> str:
    """指针行 + 窗口 + footer（标签照抄 read.py，footer 文案为记录语义）。"""
    return (f"<path>{out_file}</path>\n<type>{ftype}</type>\n<content>\n"
            f"{obs}\n</content>")


def observe(tool_name: str, args: dict, payload: Any, run_id: Optional[str] = None, *,
            out_dir: Optional[str] = None, ledger_dir: Optional[str] = None,
            meta_in: Optional[dict] = None) -> Tuple[str, dict]:
    """全量落盘 + 开窗。返回 (观测文本, 落盘元信息)。

    Args:
        tool_name: 注册表工具名（落盘文件名首段）。
        args: 工具入参（参与文件名哈希，可复现）。
        payload: ToolOutput.output 全量内容（dict/list/str）。
        run_id: 所属 run；None 时自动解析（qd_hooks → env → adhoc）。
        out_dir: 落盘根目录（默认 QD_OBS_DIR；runner 传 tmp/tool_output）。
        ledger_dir: 台账目录（默认 traces/tool_io）。
        meta_in: 已带 truncated 标记时早退（幂等，对齐 opencode metadata.truncated）。

    Returns:
        (obs, meta)：obs 喂 LLM（指针行 + 窗口 + footer）；meta 只进日志/台账不渲染。

    Fail-open:
        落盘失败（目录名非法 / 权限 / 写盘）/ 单次落盘超上限，**均不抛**：降级为纯窗口
        观测，footer 逐字披露错误（D7，不假称已存），meta 带 error。仅 payload 不可
        JSON 序列化时抛 TypeError 引导改走 save_artifact。

    Raises:
        TypeError: payload 非 JSON 可序列化（转 save_artifact 通道）。
    """
    if meta_in and meta_in.get("truncated") is not None:
        # 幂等：工具已自行裁过并标 truncated，不再二次裁切（防双重截断 + 说谎 footer）。
        text = _dump_text(payload, _payload_form(payload)) if not isinstance(payload, str) else payload
        return text, {"out_file": None, "bytes": len(text.encode("utf-8")),
                      "records": _count_records(_payload_form(payload), text),
                      "window": (0, 0), "capped": True, "sha256": None,
                      "idempotent": True}

    _sweep_once()

    form = _payload_form(payload)
    if form == "reject":
        # 非 JSON 可序列化 → 拒绝并转 save_artifact 通道（不让 json.dumps(default=str) 毁掉）
        raise TypeError(
            f"observe: payload 非 JSON 可序列化（{type(payload).__name__}），走 save_artifact")

    run_id = _resolve_run_id(run_id)
    out_root = Path(out_dir) if out_dir else Path(OBS_DIR)
    led_dir = Path(ledger_dir) if ledger_dir else Path(LEDGER_DIR)
    ext = {"jsonl": "jsonl", "json": "json", "txt": "txt"}[form]
    ts = time.strftime("%Y%m%d-%H%M%S")
    name = _build_name(tool_name, args or {}, ext, ts)
    # 目录名遵规格 §4.3 E「run_<id>」，且 run_id 先收敛为合法路径段
    # （会话 id cli:<pid> 含冒号，裸做 Windows 路径 → [WinError 267]。P0）
    out_file = out_root / ("run_" + _safe_seg(run_id)) / name

    full = _dump_text(payload, form)
    total_bytes = len(full.encode("utf-8"))
    records = _count_records(form, full)

    # 观测窗口：字段截断 + 字节/行数双预算裁切（I1 唯一裁切点；原始数据另存）
    # 字段级截断仅对结构化数据（json/jsonl）的字符串字段；txt 顶层原文按整体预算裁，不按字段切。
    if form == "txt":
        win_text = full
    else:
        win_text = _dump_text(_truncate_fields(payload), form)
    window, shown, capped = _window_text(win_text, form, MAX_BYTES, MAX_LINES)

    # 是否落盘：默认每次都落（盘上无原件）；SPILL_ALWAYS=0 时仅在截断时落（对照实验），
    # 但窗口无论如何都按预算裁——绝不让全量原文裸进上下文。
    should_spill = SPILL_ALWAYS or capped
    if should_spill:
        if total_bytes > SPILL_BYTES:
            # 单次落盘超上限：不落盘 + 逐字披露（§4.3 J / D7，绝不假称已存）
            footer = _F_SPILL.format(size=total_bytes, limit=SPILL_BYTES)
            return _wrap(window + "\n" + footer, "", form), {
                "out_file": None, "bytes": total_bytes, "records": records,
                "window": (0, shown), "capped": True, "sha256": None, "error": footer}
        err = _try_spill(out_file, full)
        if err is not None:
            # 落盘失败（含 mkdir 非法/权限/写盘）：降级纯窗口 + 逐字披露（D7），不抛
            footer = _F_FAIL.format(err=err)
            return _wrap(window + "\n" + footer, "", form), {
                "out_file": None, "bytes": total_bytes, "records": records,
                "window": (0, shown), "capped": True, "sha256": None, "error": footer}
        abs_path = str(out_file)
        sha = hashlib.sha256(full.encode("utf-8")).hexdigest()
    else:
        # 未落盘（对照实验：SPILL_ALWAYS=0 且本就未超预算，全量已内联）
        abs_path, sha = "", None

    if capped:
        if form == "json":
            footer = _F_DICT_CAP.format(kb=MAX_BYTES // 1024)
        else:
            footer = _F_CAP.format(kb=MAX_BYTES // 1024, a=1, b=shown,
                                   total=records, nxt=shown + 1)
    else:
        footer = _F_FULL.format(total=records)
    obs = _wrap(window + "\n" + footer, abs_path, form)
    meta = {
        "out_file": abs_path or None, "bytes": total_bytes, "records": records,
        "window": (0, shown), "capped": capped, "sha256": sha, "success": True,
    }
    _ledger_append(led_dir, run_id, {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "run_id": run_id, "tool": tool_name,
        "args": args or {}, "out_file": abs_path or None, "bytes": total_bytes,
        "records": records, "window": [0, shown], "capped": capped,
        "sha256": sha, "success": True,
    })
    return obs, meta


def save_artifact(data: bytes, extension: str, run_id: Optional[str] = None, *,
                 out_dir: Optional[str] = None) -> str:
    """把模型无法 inline 接收的字节（图片/曲线/二进制）落盘并返回路径。"""
    run_id = _resolve_run_id(run_id)
    out_root = Path(out_dir) if out_dir else Path(OBS_DIR)
    ts = time.strftime("%Y%m%d-%H%M%S")
    name = f"artifact_{hashlib.sha256(os.urandom(16)).hexdigest()[:8]}_{ts}{extension}"
    path = out_root / ("run_" + _safe_seg(run_id)) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return str(path)
