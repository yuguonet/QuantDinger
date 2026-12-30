# -*- coding: utf-8 -*-
"""观测层 —— 全系统唯一裁切点 + 唯一落盘点（规格《观测层落盘与分页开窗》§4.2/§4.3）。

【职责】工具如实返回全量后，由本模块统一：
  ① 全量落盘（原始数据 = 唯一真源，sha256 可验证）。窗口走两条路：
     · jsonl/txt → 落盘文本的**字节/行切片子集**（行=记录，read 可按 offset 续读）；
     · json(dict) → 由同一 payload **等价再渲染**（统一 list[dict]→TOON 表，其余→紧凑 JSON）；
       数据零丢失（每个 key 都在、表逐行全给），磁盘紧凑 JSON 仍是权威真源（2026-12-14）。
  ② 按预算开窗，产出「指针行 + 窗口 + footer」观测文本喂 LLM；
  ③ footer 精确声明边界 + 续读地址（说真话，禁止谎称完整）；
  ④ 台账（traces/tool_io/<run_id>.jsonl）逐调用追加，只由本模块写。

【不变式】I1 唯一裁切点（其它任何地方不得再裁长度/条数）；I2 原始完整落盘且 sha 可验，
窗口对 jsonl/txt 为落盘切片子集、对 json(dict) 为 payload 等价视图（TOON/JSON，非字节子集）；
I3 footer 与实际裁切一致；I4 框架层 max_observation_length=0（不与本模块叠加）。

【纯函数】零 LLM、零领域词（域摘要投影器由 `domain_packs.wiring` 按工具名外挂，
缺席即走框架级通用表 `_generic_table`——只按形状（同构 dict-of-dict）投影、不认字段名），
便于单测。
落盘/台账失败一律 fail-open：降级为纯窗口输出 + 逐字披露错误，绝不假称已存。
"""
from __future__ import annotations
from ..paths import AGENT_ROOT, backend_root

import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Optional, Tuple

from ..runtime.artifacts import (
    artifact_run_dir, atomic_write_text, json_block_paths, safe_segment, utf8_prefix,
    write_artifact_bytes,
)

# ── 配置项（§8，唯一权威维度是字节；行数仅与 read.py 同源常量）────────────────────
# 2026-12-27：全部比例型预算改由 `runtime/budget.py` 从 QD_CONTEXT_WINDOW（模型窗口）
# 自动派生：声明窗口（>=64K、工作上限 256K）时 window/inline/summary/preview/表格
# 行字段/读取/锚点/尾快照按比例放大；未声明时 LEGACY 回退旧默认（2048/0/1024/...）
# 保持 envless 调用方与既有测试零漂移。模块级常量保留为可变属性（测试可 monkeypatch）。
from ..agent_config import ObserveConfig as _ObserveConfig

_OC = _ObserveConfig.from_env()
MAX_BYTES = _OC.window_bytes             # 初显窗口（legacy 2048；AUTO 0.06·W，8~16KB）
MAX_LINES = _OC.max_lines                # 同源 read.py max_view_lines（默认 2000）
PREVIEW_BYTES = _OC.preview_bytes        # 大结果预览（legacy 1024；AUTO 1~2KB）
SUMMARY_KEY_BYTES = _OC.summary_key_bytes
SUMMARY_BYTES = _OC.summary_bytes        # 摘要预算（legacy 1024；AUTO 1~8KB）
SPILL_BYTES = _OC.spill_bytes
NAME_RAND = _OC.obs_name_rand
SPILL_ALWAYS = _OC.obs_spill_always
RETENTION_DAYS = _OC.obs_retention_days
# 小结果整份内联（2026-12-26）：全量 ≤ INLINE_MAX_BYTES 的结果直接整份进上下文；
# 阈值从工作窗口派生（0.16·W token ×3B/token，8k~24k token → 24~72KB），不再手工配。
INLINE_MAX_BYTES = _OC.inline_max_bytes
# 落盘与台账基座锚定到模块位置 app/agent（与 final_answers.jsonl 同源），
# 不随 cwd 漂移：否则从 backend_api_python/ 跑 CLI 会把台账写进 backend_api_python/traces，
# 与对拍脚本默认读取的 app/agent/traces 错位、新样本装配不到 corpus（根因修复，非补丁）。
_ARTIFACT_BASE = AGENT_ROOT   # app/agent
OBS_DIR = _OC.obs_dir
LEDGER_DIR = _OC.obs_ledger_dir

# footer 文案（§5：标签照抄 read.py，文案按记录语义）
_F_CAP = "(Output capped at {kb} KB. Showing records {a}-{b} of {total}. Use offset={nxt} to continue.)"
_F_FULL = "(End of data - total {total} records)"
_F_DICT_CAP = ("(Output capped. Showing only a small preview of 1 record. "
                "Use read_artifact byte_offset={next} to continue from the full JSON.)")
_F_TXT = "(Output capped. Showing only a small preview. Use read_artifact byte_offset={next} to continue.)"
_F_BYTE_CAP = "(Output capped. Showing only a small preview. Use read_artifact byte_offset={next} to continue.)"
_F_FAIL = "full output could not be saved: {err}"
# 单次落盘超上限（§4.3 J）：不落盘 + 逐字披露，绝不假称已存。
_F_SPILL = ("full output could not be saved: exceeds QD_OBS_MAX_SPILL_BYTES "
            "({size} > {limit} bytes)")

def _safe_seg(s: str, fallback: str = "run") -> str:
    """保留既有测试/调用接缝；路径合法性唯一实现归 runtime.artifacts。"""
    return safe_segment(s, fallback)


def _resolve_run_id(run_id: Optional[str]) -> str:
    """run_id 解析（R3 分级）：显式入参 > qd_hooks 完整 run_id(<session>_<turn>) >
    会话绑定(session，旧口径回落) > env QD_RUN_ID > adhoc 时间戳。"""
    if run_id:
        return str(run_id)
    try:
        from ..qd_hooks import current_run_id
        rid = current_run_id()
        if rid:
            return str(rid)
    except Exception:
        pass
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


def _safe_default(o: Any):
    """JSON 序列化兜底：date/Decimal → 白名单字符串；其余抛 TypeError（不静默 str，K10）。"""
    import datetime as _dt
    import decimal as _dec
    if isinstance(o, (_dt.date, _dt.datetime)):
        return o.isoformat()
    if isinstance(o, _dec.Decimal):
        return str(o)
    raise TypeError(f"not JSON serializable: {type(o).__name__}")


def _payload_form(payload: Any) -> str:
    """形态判定：list/tuple/set → jsonl；dict → json；str → txt；标量 → scalar；其它 → reject（K9）。"""
    if isinstance(payload, (list, tuple, set)):
        return "jsonl"
    if isinstance(payload, dict):
        return "json"
    if isinstance(payload, str):
        return "txt"
    if payload is None or isinstance(payload, (int, float, bool)):
        return "scalar"
    return "reject"


def _dump_text(payload: Any, form: str) -> str:
    """全量序列化为落盘文本（list/tuple/set 紧凑 JSONL / dict indent=2 / 标量 / str 原样）。

    default=_safe_default + allow_nan=False：非 JSON 可序列化显式拒绝（不静默 str，K10）。
    """
    if form == "jsonl":
        return "\n".join(
            json.dumps(r, ensure_ascii=False, default=_safe_default, allow_nan=False)
            for r in list(payload)) + "\n"
    if form == "json":
        # 紧凑 JSON（indent=None）：仅去除缩进/空格空白，信息与语义完全不变；jq 照常可读；
        # 落盘与窗口同为这段紧凑文本 ⇒ 窗口仍为其前缀，I2「窗口 ⊆ 落盘」保持。
        # 实测 indent=2 使大 dict 体积约翻倍（get_fund_flow 落盘 98KB→紧凑 27KB），
        # 纯空白、无损，故改紧凑（2026-12-14）。
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                          default=_safe_default, allow_nan=False)
    if form == "scalar":
        return json.dumps({"value": payload}, ensure_ascii=False,
                          default=_safe_default, allow_nan=False)
    return payload  # txt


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
                if not lines:
                    # 首条即超预算：UTF-8 边界截断并标，降级不为空（K3/D8）
                    cut, _ = utf8_prefix(ln, max(budget, 4))
                    lines.append(cut + "…(record 1 truncated to fit window; "
                                       "full line in file)")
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


def _cell(v) -> str:
    """TOON 单元格：null→空，bool→true/false，其余 str；含逗号/引号/首尾空白则加引号，
    换行转义为字面 \\n（保持单行一行记录）。"""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v).replace("\r", "").replace("\n", "\\n")
    if any(c in s for c in (",", '"')) or s != s.strip():
        return '"' + s.replace('"', '\\"') + '"'
    return s


def _uniform_table(v):
    """若 v 是『统一字段的 list[dict]』返回其列名(按首元素序)，否则 None（尺寸不大才表化）。"""
    if not isinstance(v, list) or not v:
        return None
    if not all(isinstance(x, dict) for x in v):
        return None
    keys = list(v[0].keys())
    if not keys:
        return None
    ks = set(keys)
    for x in v[1:]:
        if set(x.keys()) != ks:
            return None
    return keys


def _cap_to_budget(text: str, budget: int):
    """按 UTF-8 字节预算裁到行边界（单行超预算则字节边界截断）。返回 (文本, capped)。"""
    if len(text.encode("utf-8")) <= budget:
        return text, False
    out, used = [], 0
    for ln in text.splitlines(True):
        b = len(ln.encode("utf-8"))
        if used + b > budget:
            break
        out.append(ln)
        used += b
    if not out:
        s, _ = utf8_prefix(text, max(budget, 4))
        return s + "\n…(window truncated to fit budget; full in file)", True
    return ("".join(out).rstrip("\n")
            + "\n…(window truncated to fit budget; full in file)"), True


def _toon_window(payload, budget: int):
    """dict 结果 → 『TOON 表(统一 list[dict]) + 紧凑JSON(其余字段)』窗口。
    返回 (窗口文本, capped, 是否有表)。无表则退化为紧凑 JSON（与落盘同形）。
    信息零丢失：每个 key 都在；表格逐行全给（裁到预算为止，footer 指回原件）。"""
    if not isinstance(payload, dict):
        s = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        t, c = _cap_to_budget(s, budget)
        return t, c, False
    blocks, any_table = [], False
    for k, v in payload.items():
        keys = _uniform_table(v)
        if keys is not None:
            any_table = True
            head = "%s[%d]{%s}:" % (k, len(v), ",".join(keys))
            rows = "\n".join(
                "  " + ",".join(_cell(r.get(kk)) for kk in keys) for r in v)
            blocks.append(head + "\n" + rows)
        else:
            blocks.append("%s: %s" % (
                k, json.dumps(v, ensure_ascii=False, separators=(",", ":"))))
    if not any_table:
        s = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        t, c = _cap_to_budget(s, budget)
        return t, c, False
    legend = ("（TOON表格：名字[N]{列,...} 为列定义，之后每行一条记录、逗号分隔、"
              "顺序对应列；其它字段为紧凑JSON）\n")
    t, c = _cap_to_budget(legend + "\n".join(blocks), budget)
    return t, c, True


def _atomic_write(path: Path, text: str) -> None:
    """保留观测层接缝；原子写唯一实现归 runtime.artifacts。"""
    atomic_write_text(path, text)


def _disk_low_error() -> "Optional[str]":
    """磁盘水位守卫：OBS_DIR 所在盘可用空间 < QD_OBS_MIN_FREE_MB 时返回说明（应降级不落盘），
    否则 None。纯读 stat、fail-open——探测失败/路径不存在一律放行（绝不因此阻断工具链）。"""
    try:
        import shutil
        min_mb = int(_ObserveConfig.from_env().obs_min_free_mb)
        if min_mb <= 0:
            return None
        probe = Path(OBS_DIR)
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        free_mb = shutil.disk_usage(str(probe)).free / (1024.0 * 1024.0)
        if free_mb < min_mb:
            return f"磁盘可用空间低于水位 {min_mb}MB（剩余 {free_mb:.0f}MB）"
        return None
    except Exception:
        return None


def _try_spill(out_file: Path, text: str) -> "Optional[str]":
    """尝试落盘；成功返回 None，失败返回错误首行（不抛，交调用方逐字披露）。

    含 mkdir（目标目录名非法/权限）与原子写两处潜在 OSError——统一在此收口，
    避免 NotADirectoryError 等向上冒泡打断工具链（P0）。
    """
    low = _disk_low_error()
    if low:
        return low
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


def _protected_run_segs() -> set:
    """N9 保留策略：被对拍/eval 引用（出现在 final_answers.jsonl）的 run 免删。

    fail-open——文件缺失/解析失败 ⇒ 空集（退回按保留期全清，旧行为），绝不阻断清扫。
    """
    try:
        fa = Path(os.getenv("QD_FINAL_ANSWERS")
                  or (AGENT_ROOT / "traces" / "final_answers.jsonl"))
        if not fa.is_file():
            return set()
        segs = set()
        with fa.open(encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rid = json.loads(line).get("run_id")
                except Exception:
                    continue
                if rid:
                    segs.add(_safe_seg(str(rid)))
        return segs
    except Exception:
        return set()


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
        led = Path(LEDGER_DIR)
        protected = _protected_run_segs()   # N9：被对拍/eval 引用(final_answers)的 run 免删
        for child in root.iterdir():
            try:
                if child.is_dir():
                    if child.name.startswith("run_") and child.name[4:] in protected:
                        continue                  # N9：采纳/引用 run 豁免
                    if now - child.stat().st_mtime > budget:
                        _rmtree(child)
                        # R3：被清理 run 的原件已删 → 留 <rid>.pruned 标记，供对拍/消费方识别
                        if child.name.startswith("run_"):
                            try:
                                led.mkdir(parents=True, exist_ok=True)
                                (led / (child.name[4:] + ".pruned")).write_text(
                                    str(int(now)), encoding="utf-8")
                            except Exception:
                                pass
                elif child.suffix == ".tmp":
                    if now - child.stat().st_mtime > 86400:
                        child.unlink()
            except Exception:
                continue
        # K5：清理 traces/tool_io 里 adhoc-* 台账（>7 天），不动真实 session 账
        if led.exists():
            for child in led.iterdir():
                try:
                    if child.is_file() and child.name.startswith("adhoc-"):
                        if now - child.stat().st_mtime > budget:
                            child.unlink()
                except Exception:
                    continue
        # M1：qd_agent_runs.jsonl 只追加、无界 → 超阈值按天归档轮转（离线审计文件；
        # append_jsonl 下次会重建当前文件）。★ final_answers 不在此轮转——它被 N9
        # 引用保护（_protected_run_segs）读取，须与读取端协同，留待单独处理。
        # M12 修复 2026-12-26：轮转与 append_jsonl 共用同一把跨进程文件锁
        # （锁内二次确认大小，防并发 append 与 replace 交错丢行；append_jsonl
        # 下次会重建当前文件）。
        try:
            _trc = Path(_ARTIFACT_BASE) / "traces" / "qd_agent_runs.jsonl"
            _cap = int(_ObserveConfig.from_env().trace_max_bytes)
            if _trc.is_file() and _trc.stat().st_size > _cap:
                from ..utils.jsonl_io import file_lock
                with file_lock(_trc):
                    if _trc.is_file() and _trc.stat().st_size > _cap:
                        _arc = _trc.with_name(f"qd_agent_runs.{today}.jsonl")
                        if _arc.exists():
                            _arc = _trc.with_name(
                                f"qd_agent_runs.{today}.{int(now)}.jsonl")
                        _trc.replace(_arc)
        except Exception:
            pass
        # P1-9（2026-12-14）：marker 写改原子——并发 sweep（多 worker 同时 lazy
        # 触发）写半截会被另一进程读到空 marker → 当天再扫一次（重删 OK 但
        # marker 损坏 → 永久不扫）。os.replace 原子替换避撕裂。
        _tmp = marker.with_suffix(".json.tmp")
        _tmp.write_text(today, encoding="utf-8")
        _tmp.replace(marker)
    except Exception:
        pass


def _ledger_append(ledger_dir: Path, run_id: str, row: dict) -> None:
    """台账逐调用追加（M12 修复 2026-12-26：走 `utils.jsonl_io.append_jsonl`
    的跨进程锁 + fsync + 原子追加，不再裸 open("a")——run_id 在无 run 上下文时
    可回落 session id，多进程写同一台账文件需与观测层其余写盘同一锁契约）。"""
    try:
        ledger_dir.mkdir(parents=True, exist_ok=True)
        from ..utils.jsonl_io import append_jsonl
        append_jsonl(ledger_dir / f"{_safe_seg(run_id)}.jsonl", [row])
    except Exception:
        pass  # 台账失败不阻塞主链（fail-open）


def _build_name(tool: str, args: dict, ext: str, ts: str) -> str:
    args8 = hashlib.sha256(
        json.dumps(args, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()[:8]
    rand = hashlib.sha256(os.urandom(16)).hexdigest()[:NAME_RAND]
    return f"{tool}_{args8}_{ts}_{rand}.{ext}"


def _summary_key(value: Any) -> str:
    """键名也有独立字节预算，控制字符转义，避免伪造摘要行。"""
    text = str(value).replace("\r", "\\r").replace("\n", "\\n")
    raw = text.encode("utf-8")
    if len(raw) <= SUMMARY_KEY_BYTES:
        return text
    prefix, _ = utf8_prefix(text, SUMMARY_KEY_BYTES - len("…".encode("utf-8")))
    return prefix + "…"


def _project_summary(tool_name: Optional[str], payload: Any) -> str:
    """域投影器给出的「结论摘要」（缺席/异常一律返回空串，fail-open）。

    投影器由域 pack 经 `domain_packs.wiring` 声明（工具名 → 函数），本模块
    **不出现任何领域字段名**——纯外挂：缺席时行为与旧版逐字一致。
    """
    if not tool_name:
        return ""
    try:
        from ..domain_packs.wiring import summary_projector
        fn = summary_projector(tool_name)
        if not callable(fn):
            return ""
        return str(fn(payload) or "").strip()
    except Exception:      # noqa: BLE001 —— 投影是增强，坏了退回结构摘要
        return ""


# 通用表格投影的确定性上限（与领域无关）：行数 / 每行额外字段数 / 短字符串长度。
# 三者只影响摘要形状，不改语义：超出行数只标「还有 N 行」，超长字符串整项丢弃
# （正文仍在 artifact 里，可用 json_paths 定向取回）。
_GENERIC_MAX_ROWS = _OC.table_rows
_GENERIC_MAX_FIELDS = _OC.table_fields
_GENERIC_STR_MAX = _OC.table_str_max


def _fmt_num(value: Any) -> str:
    """数值紧凑化：整数不带小数，浮点保留 2 位（turnover=9.152716636657715 这类 19 字节纯浪费）。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    if num == int(num) and abs(num) < 1e15:
        return str(int(num))
    return ("%.2f" % num).rstrip("0").rstrip(".")


def _generic_scalars(obj: Any, depth: int = 0) -> list:
    """摊平标量（嵌套 dict 用 a.b，最多下钻一层）；跳过长文本/空值/布尔。"""
    out = []
    if not isinstance(obj, dict):
        return out
    for key, value in obj.items():
        if isinstance(value, bool):
            continue
        if isinstance(value, (str, int, float)):
            if value is None or value == "":
                continue
            if isinstance(value, str) and len(value) > _GENERIC_STR_MAX:
                continue
            out.append((str(key), value))
        elif isinstance(value, dict) and depth < 1:
            out.extend(("%s.%s" % (key, k2), v2)
                       for k2, v2 in _generic_scalars(value, depth + 1))
    return out


def _dict_children(mapping: Any) -> list:
    """`{k: {...}}` → [(k, {...})]，跳过非 dict 子项（列表/标量交给结构摘要）。"""
    if not isinstance(mapping, dict):
        return []
    return [(k, v) for k, v in mapping.items() if isinstance(v, dict)]


def _homogeneous(rows: list) -> bool:
    """行是否同构（各行至少共享 2 个同名键）：表格只对同构行有意义。

    `{counts:{...}, details:{code:{...}}}` 这种「统计块 + 记录表」混合的顶层
    不同构，真正的行集合在下钻一层的 details 里。
    """
    if not rows:
        return False
    common = set(rows[0][1].keys())
    for _, row in rows[1:]:
        common &= set(row.keys())
    return len(common) >= 2


def _columnar_rows(mapping: Any) -> list:
    """列式 `{columns:[列名], rows:[[值...] | {列名:值}]}` → `[(行标签, {列名: 值})]`。

    【为什么需要·2026-12-25 实测】`screen_candidates` 池模式的候选表是列式的
    （`columns` 23 列 + `rows` 50+ 行），定制投影删除后由通用表兜底，但通用表只认
    同构 dict-of-dict ⇒ 列式表**完全不可摘要**，且同层 `sector_focus`（2 个 dict）
    被误当成"记录集合"顶在最前 ⇒ 模型看不到候选，连发 18 次 `read_artifact`
    盲翻 artifact 直到步数耗尽。列式是「表」的显式声明，比形状猜测更可靠。

    【口径】只做结构与列名映射，不认字段语义；首列同时作行标签（代码/名称），
    非字符串首列退回序号。`rows` 元素不是 list/dict 时跳过该行（不臆造）。
    """
    if not isinstance(mapping, dict):
        return []
    cols, rows = mapping.get("columns"), mapping.get("rows")
    if not (isinstance(cols, list) and cols and isinstance(rows, list) and rows):
        return []
    if not all(isinstance(c, str) and c for c in cols[:16]):
        return []
    out: list = []
    for i, row in enumerate(rows):
        if isinstance(row, dict):
            rec = {str(k): v for k, v in row.items() if isinstance(k, str)}
        elif isinstance(row, (list, tuple)):
            rec = {cols[j]: v for j, v in enumerate(row) if j < len(cols)}
        else:
            continue
        if not rec:
            continue
        first = rec.get(cols[0])
        label = str(first) if isinstance(first, (str, int, float)) and str(first).strip() \
            else str(i + 1)
        out.append((label, rec))
    return out


def _generic_rows(payload: Any) -> tuple:
    """定位「记录集合」：显式列式优先；否则顶层同构行；再否则下钻一层取最大者。

    2026-12-27 增补（只作为旧规则无结果时的兜底）：旧规则只认 dict-of-dict 与本层
    下的 dict children，遇到 `{"zt":{"stocks":[...]}, "periods":[...]}` 这类
    「dict 包一层 list[dict]」或顶层 list[dict] 的常见包装完全无表（实测
    `stock_rank` 36KB → 0 行表、`sector_flow_daily` 225KB → 无用包装行）。
    兜底按顶层顺序扫 list[dict] 与 dict→list[dict] 候选，取**最长**同构行集合，
    并在表头标出路径（如 `[table] 16 rows (periods)`），避免把不同语义的兄弟
    集合混成一张表。旧规则命中时行为/表头逐字不变。

    Returns: (rows, label) —— label 为空串表示沿用旧规则（表头不带路径）。
    """
    # 旧规则 1/2/3：命中即候选 old_rows（表头 label=""）
    col = _columnar_rows(payload)
    if col:
        old_rows = col
    else:
        top = _dict_children(payload)
        if _homogeneous(top):
            old_rows = top
        else:
            best: list = []
            best_col: list = []
            for _, value in top:
                inner = _dict_children(value)
                if _homogeneous(inner) and len(inner) > len(best):
                    best = inner
                col = _columnar_rows(value)
                if len(col) > len(best_col):
                    best_col = col
            old_rows = best_col if len(best_col) > len(best) else best

    # 兜底：list[dict] 与 dict→list[dict] 的同构行集合（有界一层）。
    # 旧规则只当「单行包装」也算命中（`_homogeneous` 对 1 行恒真，如 sector_flow 的
    # 顶层唯一 dict child `data` → 表只有 1 行无用包装）；故仅当兜底找到**更多行**的
    # 行集合时才采用它，否则原样返回旧结果（既有测试/输出零漂移）。
    deep = []
    if isinstance(payload, dict):
        def _rows_from_list(lst: Any) -> list:
            if not isinstance(lst, list) or not lst:
                return []
            pairs = [(str(i + 1), item) for i, item in enumerate(lst)
                     if isinstance(item, dict)]
            if len(pairs) != len(lst):
                return []
            return pairs if _homogeneous(pairs) else []

        for key, value in payload.items():
            if isinstance(value, list):
                rows = _rows_from_list(value)
                if rows:
                    deep.append((len(rows), str(key), rows))
            elif isinstance(value, dict):
                for key2, value2 in value.items():
                    if isinstance(value2, list):
                        rows = _rows_from_list(value2)
                        if rows:
                            deep.append((len(rows), "%s.%s" % (key, key2), rows))
    if deep:
        deep.sort(key=lambda item: -item[0])
        _n, label, rows = deep[0]
        if len(rows) > len(old_rows):
            return rows, label
    return old_rows, ""


def _generic_row_line(key: Any, value: Any, byte_budget: int) -> str:
    """单个记录 → 一行：行首固定保留前 3 个短字符串（名称/分类等定性字段），
    其后数值（round 2）、剩余短标量；超出行预算时从尾部整项丢弃。"""
    scalars = _generic_scalars(value)
    parts = ([str(v) for _, v in scalars if isinstance(v, str)][:3]
             + ["%s=%s" % (k, _fmt_num(v)) for k, v in scalars
                if isinstance(v, (int, float))]
             + ["%s=%s" % (k, v) for k, v in scalars if isinstance(v, str)][3:])
    parts = parts[:_GENERIC_MAX_FIELDS]
    label = str(key)
    # 行标签已给出实体标识（代码/键名），行内重复值（如 code 字段）与重复项一律去重
    uniq: list = []
    for part in parts:
        if part and part != label and part not in uniq:
            uniq.append(part)
    parts = uniq
    line = " ".join([label] + parts)
    while parts and len(line.encode("utf-8")) > byte_budget:
        parts.pop()
        line = " ".join([label] + parts)
    return line


def _generic_table(payload: Any, budget: int = 0) -> str:
    """通用表格投影：记录集合 → 每行一个子对象（框架级，与领域无关）。

    为什么存在：为单个工具写定制投影没有通用性（每加一个工具就要再写一份）。
    本函数只认形状与同构性，不认字段名，于是任何新工具的「多候选/多实体」
    结果都自动获得结论级摘要；细节仍在 artifact 里，可用 json_paths 定向取回。
    表最多占摘要预算的 3/5（其余留给结构摘要与 footer，避免表把 `[json_paths]` 挤掉）。
    """
    rows, label = _generic_rows(payload)
    if not rows:               # 单对象/无同构行：结构摘要已足够，不生成表
        return ""
    total = len(rows)
    limit = budget or max(256, SUMMARY_BYTES * 3 // 5)
    shown = rows[:_GENERIC_MAX_ROWS]
    head = "[table] %d row%s%s\n" % (
        total, "" if total == 1 else "s", (" (%s)" % label) if label else "")
    # 每行预算按「行数 + 1」均分，预留一行给「还有 N 条」提示
    row_budget = max(40, (limit - len(head.encode("utf-8"))) // (len(shown) + 1))
    lines, used = [], len(head.encode("utf-8"))
    for key, value in shown:
        line = _generic_row_line(key, value, row_budget)
        size = len(line.encode("utf-8")) + 1
        if used + size > limit:
            break
        lines.append(line)
        used += size
    hidden = total - len(lines)
    if hidden > 0:
        lines.append("…(%d more; use read_artifact json_paths for the rest)" % hidden)
    return head + "\n".join(lines)


def _shape_summary(payload: Any, form: str, total_bytes: int, records: int,
                   tool_name: Optional[str] = None) -> str:
    """大结果的确定性有界结构摘要；不调用 LLM，不复制整份正文或长键。

    结论级摘要排在结构摘要**之前**：域投影优先（域 pack 声明过的工具），缺席时用
    框架级通用表（`_generic_table`，只认形状不认字段名）；预算不够时先保结论、再砍
    结构行，末尾的「用 read_artifact 续读」提示始终保留（它是明细回读的唯一引导）。
    """
    lines = ["[Large result externalized: type=%s records=%d bytes=%d]"
             % (form, records, total_bytes)]
    if isinstance(payload, dict):
        # 可用块路径排在最前：预算不够时优先保它（比 keys 更能减少回读轮次）
        hints = json_block_paths(payload)
        if len(hints) >= 2:
            lines.append("[json_paths] " + " | ".join(_summary_key(h) for h in hints))
        keys = [_summary_key(k) for k in payload.keys()]
        lines.append("object keys: " + ", ".join(keys[:20]) + (" …" if len(keys) > 20 else ""))
        nested = []
        for key, value in payload.items():
            if isinstance(value, list):
                shape = "list[%d]" % len(value)
                if value and isinstance(value[0], dict):
                    shape += " keys=" + ",".join(_summary_key(k) for k in list(value[0])[:12])
                nested.append("%s=%s" % (_summary_key(key), shape))
        if nested:
            lines.append("nested collections: " + "; ".join(nested[:8]))
    elif isinstance(payload, (list, tuple, set)) and payload:
        first = list(payload)[0]
        if isinstance(first, dict):
            lines.append("record keys: " + ", ".join(_summary_key(k) for k in list(first)[:20]))
    tail = "Only a bounded raw preview is inline; use read_artifact to retrieve exact windows."
    body = "\n".join(lines)
    budget = SUMMARY_BYTES - len(tail.encode("utf-8")) - 1
    # 结构行（json_paths / object keys）先占预算、表只吃剩余——旧实现把表放前面再整块
    # 尾部截断，表一胖就把「去哪读」的指针行截掉（实测 screen_candidates 摘要截在
    # object keys 的 "session," 处）。域投影器不按预算裁，保持其在前（既有契约）。
    proj = _project_summary(tool_name, payload)
    if proj:
        body = proj + "\n" + body
    else:
        table_budget = max(0, budget - len(body.encode("utf-8")) - 1)
        table = _generic_table(payload, table_budget) if table_budget >= 160 else ""
        if table:
            body = body + "\n" + table
    if len(body.encode("utf-8")) > budget:
        marker = "\n…(summary capped)"
        keep = max(1, budget - len(marker.encode("utf-8")))
        body, _ = utf8_prefix(body, keep)
        body = body.rstrip() + marker
    return body + "\n" + tail


def _large_preview(payload: Any, form: str, full: str, total_bytes: int,
                   records: int, tool_name: Optional[str] = None) -> Tuple[str, int, str, str, int, int]:
    """返回 summary+preview、shown、encoding、续读类型/位置、原始预览字节数。"""
    preview, preview_size = utf8_prefix(full, PREVIEW_BYTES)
    continuation, next_pos, encoding = "byte", preview_size, form + "-bytes"
    shown = 1
    if form == "jsonl":
        preview, shown, _ = _window_text(full, form, PREVIEW_BYTES, MAX_LINES)
        first = full.splitlines()[0] if full.splitlines() else ""
        if shown == 1 and len(first.encode("utf-8")) + 1 > PREVIEW_BYTES:
            # 首条未完整显示时必须按字节续读，否则 offset=2 会跳过首条后半段。
            preview, _ = utf8_prefix(full, PREVIEW_BYTES)
        else:
            continuation, next_pos, encoding = "line", shown + 1, form
    preview_size = len(preview.encode("utf-8"))
    summary = _shape_summary(payload, form, total_bytes, records, tool_name)
    return summary + "\n" + preview, shown, encoding, continuation, next_pos, preview_size


def _wrap(obs: str, out_file: str, ftype: str) -> str:
    """指针行 + 窗口 + footer（标签照抄 read.py，footer 文案为记录语义）。"""
    return (f"<path>{out_file}</path>\n<type>{ftype}</type>\n<content>\n"
            f"{obs}\n</content>")


def observe(tool_name: str, args: dict, payload: Any, run_id: Optional[str] = None, *,
            out_dir: Optional[str] = None, ledger_dir: Optional[str] = None) -> Tuple[str, dict]:
    """全量落盘 + 开窗（对外唯一入口，整函数 fail-open，规格 §17 P0-3）。

    impl 内任何 serialize/sha256/落盘异常一律在此降级为「纯窗口 + 诚实 footer」，
    绝不让观测层拖垮工具链。仅非 JSON 可序列化 payload 仍抛 TypeError（引导 save_artifact）。
    """
    form = _payload_form(payload)
    if form == "reject":
        raise TypeError(
            f"observe: payload 非 JSON 可序列化（{type(payload).__name__}），走 save_artifact")
    try:
        return _observe_impl(tool_name, args, payload, run_id,
                             out_dir=out_dir, ledger_dir=ledger_dir)
    except Exception as e:
        try:
            from ..utils.health import record_degraded
            record_degraded("observe:" + str(tool_name or "unknown")[:60],
                            f"{type(e).__name__}: {e}")
        except Exception:
            pass
        try:
            base = _dump_text(payload, form)
        except Exception:
            base = str(payload)
        # 降级也按 MAX_BYTES 硬切，绝不把全量原文塞进上下文（K1）
        w, sh, _ = _window_text(base, form, MAX_BYTES, MAX_LINES)
        footer = _F_FAIL.format(err=f"observe-degraded: {type(e).__name__}: {e}")
        obs = (f"<path></path>\n<type>{form}</type>\n<content>\n"
               f"{w}\n{footer}\n</content>")
        return obs, {
            "out_file": None, "bytes": len(base.encode("utf-8")), "records": sh,
            "window": (0, sh), "capped": True, "sha256": None,
            "error": footer, "success": False}


def _observe_impl(tool_name: str, args: dict, payload: Any, run_id: Optional[str] = None, *,
            out_dir: Optional[str] = None, ledger_dir: Optional[str] = None) -> Tuple[str, dict]:
    """全量落盘 + 开窗。返回 (观测文本, 落盘元信息)。

    Args:
        tool_name: 注册表工具名（落盘文件名首段）。
        args: 工具入参（参与文件名哈希，可复现）。
        payload: ToolOutput.output 全量内容（dict/list/str）。
        run_id: 所属 run；None 时自动解析（qd_hooks → env → adhoc）。
        out_dir: 落盘根目录（默认 QD_OBS_DIR；runner 传 tmp/tool_output）。
        ledger_dir: 台账目录（默认 traces/tool_io）。
        # （meta_in 已删：§17 P1-1，工具不自裁、无幂等早退）

    Returns:
        (obs, meta)：obs 喂 LLM（指针行 + 窗口 + footer）；meta 只进日志/台账不渲染。

    Fail-open:
        落盘失败（目录名非法 / 权限 / 写盘）/ 单次落盘超上限，**均不抛**：降级为纯窗口
        观测，footer 逐字披露错误（D7，不假称已存），meta 带 error。仅 payload 不可
        JSON 序列化时抛 TypeError 引导改走 save_artifact。

    Raises:
        TypeError: payload 非 JSON 可序列化（转 save_artifact 通道）。
    """
    _sweep_once()

    form = _payload_form(payload)
    if form == "reject":
        # 非 JSON 可序列化 → 拒绝并转 save_artifact 通道（不让 json.dumps(default=str) 毁掉）
        raise TypeError(
            f"observe: payload 非 JSON 可序列化（{type(payload).__name__}），走 save_artifact")

    run_id = _resolve_run_id(run_id)
    out_root = Path(out_dir) if out_dir else Path(OBS_DIR)
    led_dir = Path(ledger_dir) if ledger_dir else Path(LEDGER_DIR)
    ext = {"jsonl": "jsonl", "json": "json", "txt": "txt", "scalar": "json"}[form]
    ts = time.strftime("%Y%m%d-%H%M%S")
    name = _build_name(tool_name, args or {}, ext, ts)
    # 目录名遵规格 §4.3 E「run_<id>」，且 run_id 先收敛为合法路径段
    # （会话 id cli:<pid> 含冒号，裸做 Windows 路径 → [WinError 267]。P0）
    _ws = None
    try:
        from ..runtime.workspace import current_workspace
        _ws = current_workspace(create=True)
    except Exception:
        _ws = None
    if _ws is not None:
        # Codex 风格工作区：code_call 子进程内的工具结果落到 workspace/data/，
        # 模型用 open("data/…") 直接读，不再依赖 read_artifact 逐块翻页。
        out_file = _ws / "data" / name
    else:
        out_file = artifact_run_dir(run_id, out_root) / name

    full = _dump_text(payload, form)
    total_bytes = len(full.encode("utf-8"))
    records = _count_records(form, full)

    # 观测窗口：
    #  · json(dict) → 对「统一字段 list[dict]」渲染 TOON 表、其余紧凑 JSON。窗口是**同一 payload
    #    的等价视图**（数据零丢失），磁盘紧凑 JSON 仍为权威真源。I2 由此放宽：json 路径不再要求
    #    「窗口是落盘字节前缀」，因 TOON 与 JSON 是等价再编码；jsonl/txt 仍维持字节切片子集。
    #  · jsonl/txt/scalar → 维持「落盘文本切片」（list=行=记录，read 可按 offset 寻址）。
    #  · 小结果整份内联（INLINE_MAX_BYTES）：给足预算让窗口直接装下全量；仍被行数上限截断
    #    （>MAX_LINES 行）时 capped=True，照旧落回 _large_preview 摘要路径。
    inline_small = 0 < INLINE_MAX_BYTES and total_bytes <= INLINE_MAX_BYTES
    win_budget = MAX_BYTES
    if inline_small:
        win_budget = (total_bytes + 2048) if form == "json" else (total_bytes + 1)
    if form == "json":
        window, capped, _has_table = _toon_window(payload, win_budget)
        shown = 1
        window_encoding = "toon" if _has_table else "json"
    else:
        window, shown, capped = _window_text(full, form, win_budget, MAX_LINES)
        window_encoding = form
    continuation, next_pos = ("line", shown + 1) if form == "jsonl" else ("byte", 0)
    preview_size = len(window.encode("utf-8"))
    if capped:
        window, shown, window_encoding, continuation, next_pos, preview_size = _large_preview(
            payload, form, full, total_bytes, records, tool_name)

    # 是否落盘：默认每次都落（盘上无原件）；SPILL_ALWAYS=0 时仅在截断时落（对照实验），
    # 但窗口无论如何都按预算裁。json+TOON 窗口是等价视图(非 full 前缀) ⇒ 始终落盘保真源/续读。
    should_spill = SPILL_ALWAYS or capped or (form == "json" and window_encoding == "toon")
    if should_spill:
        rng = f"records 1-{shown} of {records}"
        if total_bytes > SPILL_BYTES:
            # 单次落盘超上限：不落盘 + 逐字披露（§4.3 J / D7，绝不假称已存）
            footer = _F_SPILL.format(size=total_bytes, limit=SPILL_BYTES) + " · " + rng
            return _wrap(window + "\n" + footer, "", form), {
                "out_file": None, "bytes": total_bytes, "records": records,
                "window": (0, shown), "capped": True, "sha256": None, "error": footer,
                "success": False}
        err = _try_spill(out_file, full)
        if err is not None:
            # 落盘失败（含 mkdir 非法/权限/写盘）：降级纯窗口 + 逐字披露（D7），不抛
            footer = _F_FAIL.format(err=err) + " · " + rng
            return _wrap(window + "\n" + footer, "", form), {
                "out_file": None, "bytes": total_bytes, "records": records,
                "window": (0, shown), "capped": True, "sha256": None, "error": footer,
                "success": False}
        abs_path = str(out_file)
        sha = hashlib.sha256(full.encode("utf-8")).hexdigest()
    else:
        # 未落盘（对照实验：SPILL_ALWAYS=0 且本就未超预算，全量已内联）
        abs_path, sha = "", None

    if capped:
        if continuation == "byte" and form in ("json", "scalar"):
            footer = _F_DICT_CAP.format(next=next_pos)
        elif continuation == "byte" and form == "txt":
            footer = _F_TXT.format(next=next_pos)
        elif continuation == "byte":
            footer = _F_BYTE_CAP.format(next=next_pos)
        else:
            footer = _F_CAP.format(kb=MAX_BYTES // 1024, a=1, b=shown,
                                   total=records, nxt=next_pos)
    else:
        footer = _F_FULL.format(total=records)
    obs = _wrap(window + "\n" + footer, abs_path, form)
    meta = {
        "out_file": abs_path or None, "bytes": total_bytes, "records": records,
        "window": (0, shown), "capped": capped, "sha256": sha, "success": True,
        "window_encoding": window_encoding, "externalized": capped,
        "inline_small": bool(inline_small and not capped),
        "preview_bytes": preview_size,
        "continuation": {continuation: next_pos} if capped else None,
    }
    _ledger_append(led_dir, run_id, {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "run_id": run_id, "tool": tool_name,
        "args": args or {}, "out_file": abs_path or None, "bytes": total_bytes,
        "records": records, "window": [0, shown], "capped": capped,
        "sha256": sha, "success": True, "externalized": capped,
        "preview_bytes": preview_size, "window_encoding": window_encoding,
    })
    return obs, meta


def save_artifact(data: bytes, extension: str, run_id: Optional[str] = None, *,
                 out_dir: Optional[str] = None) -> str:
    """把模型无法 inline 接收的字节（图片/曲线/二进制）落盘并返回路径。"""
    run_id = _resolve_run_id(run_id)
    out_root = Path(out_dir) if out_dir else Path(OBS_DIR)
    ts = time.strftime("%Y%m%d-%H%M%S")
    name = f"artifact_{hashlib.sha256(os.urandom(16)).hexdigest()[:8]}_{ts}{extension}"
    path = artifact_run_dir(run_id, out_root) / name
    return write_artifact_bytes(path, data)["path"]
