# -*- coding: utf-8 -*-
"""TraceAdapter — mimoagent 轨迹 → qd_traces 事件流（闭环②：可追责审计）。

v2 迁移后事件源从 smolagents memory.steps 换成 mimoagent 的 messages/traj，
但审计事实源不变：JSONL 落盘 + repro 可复现字段（§3.15 run 级字段，2026-09-24 修订三）。

事件格式沿用 trace_collector 的语义（step_error / tool_call / decision / run_start /
run_finish），DB 落库（qd_traces 表）在 serve 层接线时复用现 trace_collector，
本模块只负责"摘事件"，不碰库。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ..utils.env_helpers import _warn_once
from ..utils.jsonl_io import append_jsonl


def _failsoft(name: str):
    """让 TraceAdapter 的落盘方法**永不抛**：失败时 warn-once 后吞掉（S3 可观测性）。

    ★ 根因收敛在**汇点**而非散落回每个 `self.trace.emit(...)` 调用点的
      `try/except: pass`：审计链的落盘失败（磁盘满/权限/序列化）此前被 8 处
      `except: pass` 静默吞掉 ⇒ 失败不可见、只能靠 trace 文件事后排查。在 sink
      处统一降级为"警告一次（进程内按方法去重）+ 丢弃本次事件"，既保住
      "trace 失败不阻断主链"，又让失败**至少可见一次**（非每次刷屏）。
    """
    def _deco(fn):
        def _wrap(self, *a, **kw):
            try:
                return fn(self, *a, **kw)
            except Exception as e:
                _warn_once("trace_adapter:" + name,
                           "[TraceAdapter] %s 落盘失败（fail-soft，丢弃本次事件）: %s: %s",
                           name, type(e).__name__, e)
                return None
        _wrap.__name__ = getattr(fn, "__name__", name)
        _wrap.__doc__ = getattr(fn, "__doc__", None)
        return _wrap
    return _deco


def _sha(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]


# 落盘串行化（发现； 回退后复现，故重新加回）
# 【症状】并发 emit 会把同一文件里的事件行**切成两半**（残留形如 `6}` 的孤立续行）
#   ⇒ 任何"逐行 json.loads 整个文件"的消费方直接 JSONDecodeError
#   （qd_smoke test_5_trace_events / test_20_prefetch_trace 实测失败）。
#   文件是**追加累积**的 ⇒ 坏行一旦产生就永久污染，之后每次跑都红。
# 【根因】`open(...,"a")` + write 无锁；收尾链后台线程（QD_TAIL_ASYNC）/ 并行子代理
#   与主线程**并发 emit 同一文件**。`open(...,"a")` 只保证单次系统调用的追加原子性，
#   而 record 序列化后可达数 KB，一次 `f.write` 会被拆成多次系统调用 ⇒ 交错成半行。
# 【修法】按**文件路径**加锁（不是按实例：每个 run 一个实例，但写同一个文件）。
#   本块只加互斥，不改任何事件语义与字段。
# emit 已改走 utils.jsonl_io.append_jsonl（跨进程锁 + fsync + 原子追加，M2 修复），
# 原先按文件的进程内锁 _lock_for / _TRACE_FILE_LOCKS 已退役删除（无其它调用方）。


# 纳入 prompt_sha 的文件后缀（扫描 app/agent/prompts/ 时用）
_PROMPT_SUFFIXES = (".txt", ".yaml", ".yml", ".md")


def code_version() -> str:
    """代码版本标识（run 级可复现字段的唯一口径）。

    **只有一个来源：构建期注入的 `QD_CODE_VERSION`。** 不在运行期读 `.git`：
    `.dockerignore` 排除了 `.git`（镜像里没有仓库），本地读 `.git` 又会与容器口径
    分叉（同一概念两个来源 = 复盘时对不上）。Docker 构建由
    `Dockerfile` 的 `ARG QD_CODE_VERSION` → `ENV` 落地，`docker-compose` 透传；
    未注入时为 `unknown`（明确表示"不知道"，不假装有）。
    """
    return (os.getenv("QD_CODE_VERSION") or "").strip() or "unknown"


def repro_meta(tool_manifest=None) -> dict:
    """run 级可复现指纹：prompt 哈希 + 模型/温度/seed + 工具清单哈希 + 代码版本。

    【来源】2026-12-19 从 `utils/tracing._repro_meta` 迁入：legacy 追踪链
    （AgentTraceRecorder）退役，但 `chain/evidence._prompt_sha` 仍按这个口径取
    指纹，不能出现两套 hash。复盘一个决策至少要能回答"这单结论是哪套配置给出的"。

    `code_version` 与 `TraceAdapter.build_repro` 共用 `code_version()` 单一口径
    （构建期 env 注入；不读 `.git`，容器里没有仓库）。
    """
    from ..paths import AGENT_ROOT

    def _sha_file(path: Path) -> str:
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        except Exception:
            _warn_once("trace.repro.prompt_unreadable",
                       "[Trace] prompt 无法读取 %s", path)
            return "missing"

    prompts = AGENT_ROOT / "prompts"
    # 扫描目录而非硬编码文件名：删/加 prompt 自动跟随，结构上不会再出现"恒 missing"。
    # QD_PROMPT_SHA_FILES 可显式指定（逗号分隔），用于只关心部分文件时收窄。
    listed = os.getenv("QD_PROMPT_SHA_FILES", "").strip()
    if listed:
        files = [prompts / n.strip() for n in listed.split(",") if n.strip()]
    else:
        files = sorted(p for p in prompts.glob("*")
                       if p.is_file() and p.suffix.lower() in _PROMPT_SUFFIXES)
    if not files:
        _warn_once("trace.repro.no_prompts",
                   "[Trace] prompts 目录未扫到任何 prompt 文件: %s", prompts)
    meta = {
        "prompt_sha": {p.name: _sha_file(p) for p in files},
        "model": os.getenv("OPENAI_MODEL", ""),
        "temperature": os.getenv("AGENT_LLM_TEMPERATURE", ""),
        "seed": os.getenv("AGENT_LLM_SEED", ""),
    }
    if tool_manifest:
        _m = ",".join(sorted(tool_manifest)).encode("utf-8", "ignore")
        meta["tools_sha"] = hashlib.sha256(_m).hexdigest()[:16]
        meta["tool_count"] = len(tool_manifest)
    meta["code_version"] = code_version()
    return meta


# read_artifact 的**定位参数**进 trace：其余工具仍只记 args_sha（防 trace 膨胀）。
# 为什么单独开这个口（2026-12-20）：观测层加了结论摘要后，模型仍并行读 5 次 artifact，
# 但 trace 只有 args_sha，看不出读了哪块 ⇒ 无法判断是补明细还是重复读。
# 2026-12-26 增补：加 json_paths——批量子树读是模型最常用的读法，旧投影漏记它，
# 实测 3 次 read_artifact 只看得到 path_name、看不出读了哪块，无法对账是否重复/探路。
_READ_ARTIFACT_ARG_KEYS = ("json_path", "json_paths", "offset", "byte_offset",
                           "max_bytes", "max_lines")


def _read_artifact_trace_args(raw: Any) -> dict:
    """read_artifact 参数投影：path 只留文件名（不落绝对路径），其余取显式值。

    fail-open：参数不是合法 JSON 对象时返回空 dict，不影响主链 trace。
    """
    try:
        args = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (ValueError, TypeError):
        return {}
    if not isinstance(args, dict):
        return {}
    out: dict = {}
    path = str(args.get("path") or "").strip()
    if path:
        out["path_name"] = path.replace("\\", "/").rsplit("/", 1)[-1]
    for key in _READ_ARTIFACT_ARG_KEYS:
        value = args.get(key)
        if value not in (None, "", -1):
            out[key] = value
    return out


class TraceAdapter:
    """轻量事件落盘器。每个 run 一个实例。"""

    def __init__(self, out_dir: str | Path | None = None, run_id: str | None = None):
        base = Path(out_dir) if out_dir else Path(__file__).resolve().parent.parent / "traces"
        base.mkdir(parents=True, exist_ok=True)
        self.path = base / "qd_agent_runs.jsonl"
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self._t0 = time.time()
        # 已摘取的 messages 游标（on_step 只摘"本步新增"的消息，见 on_step 说明）。
        self._msg_cursor = 0

    # repro（run 级可复现字段）
    @staticmethod
    def build_repro(agent: Any) -> dict:
        model = getattr(agent, "model", None)
        mcfg = getattr(model, "config", None)
        tool_defs = []
        try:
            tool_defs = agent.tool_registry.get_function_definitions()
        except Exception:
            pass
        return {
            "prompt_hash": _sha(getattr(agent, "config", None) and getattr(agent.config, "system_template", "")),
            "model": getattr(mcfg, "model_name", None) or type(model).__name__,
            "temperature": getattr(mcfg, "temperature", None),
            "seed": getattr(mcfg, "seed", None),
            "tool_list_hash": _sha([t.get("function", {}).get("name") for t in tool_defs]),
            "code_version": code_version(),
        }

    # 事件
    @_failsoft("emit")
    def emit(self, event: str, **fields: Any) -> None:
        record = {"ts": round(time.time(), 3), "run_id": self.run_id, "event": event}
        record.update(fields)
        # 走 jsonl_io.append_jsonl：跨进程锁 + fsync + 原子追加（M2）。
        # 原为 threading.Lock + open("a") 直写无 fsync —— gunicorn 多 worker 并发写同
        # 文件可交错半行，且与 utils/jsonl_io 的 flock/msvcrt 契约不一致。
        append_jsonl(self.path, [record])

    @_failsoft("run_start")
    def run_start(self, agent: Any, task: str) -> None:
        # 游标 = 本轮 task 入队前的消息数：本 run 只摘此后新增的消息。
        self._msg_cursor = len(getattr(agent, "messages", []) or [])
        self.emit("run_start", task_sha=_sha(task), repro=self.build_repro(agent))

    @_failsoft("on_step")
    def on_step(self, agent: Any, step_idx: int) -> None:
        """从 messages 摘**本步新增**的 assistant/tool 事件。

        【为什么用游标而不是 `msgs[-8:]`（2026-10-14 修复）】旧实现每步都遍历末尾
        8 条消息，导致同一条带 tool_calls 的 assistant 消息在后续多步被**反复 emit**
        （实测同一 tool_call_id 在 step1/2/3 各出现一次）⇒ 工具调用数被放大数倍、
        step 归属不可信。改为只摘 `_msg_cursor` 之后的新消息，每步只落一次。
        """
        msgs = getattr(agent, "messages", []) or []
        if len(msgs) < self._msg_cursor:
            self._msg_cursor = 0  # 压缩/重建后回退，重扫一遍（少见，宁多不漏）
        for msg in msgs[self._msg_cursor:]:
            role = msg.get("role")
            if role == "assistant" and msg.get("tool_calls"):
                for tc in msg["tool_calls"]:
                    fn = (tc or {}).get("function") or {}
                    _fields = {
                        "step": step_idx,
                        "tool": fn.get("name"),
                        "tool_call_id": tc.get("id"),
                        "args_sha": _sha(fn.get("arguments")),
                    }
                    if fn.get("name") == "read_artifact":
                        # 读的是哪一块（path 基名 + json_path）对账必需，见模块常量注释
                        _fields.update(_read_artifact_trace_args(fn.get("arguments")))
                    self.emit("tool_call", **_fields)
            elif role == "tool":
                content = msg.get("content")
                text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
                self.emit(
                    "tool_result",
                    step=step_idx,
                    tool=msg.get("name"),
                    tool_call_id=msg.get("tool_call_id"),
                    ok=(not text.startswith("Error:")
                        and not (msg.get("name") == "code_call"
                                 and text.startswith("[code_call success=False"))),
                    out_sha=_sha(text[:2000]),
                )
        self._msg_cursor = len(msgs)

    @_failsoft("on_error")
    def on_error(self, step_idx: int, exc: BaseException) -> None:
        self.emit("step_error", step=step_idx, error=repr(exc)[:500])

    @_failsoft("run_finish")
    def run_finish(self, agent: Any, result: str, status: str) -> None:
        # §16 A（2026-12-16）：补可观测字段——本轮实际生效/注入的卡 id 列表（对照基线原料）
        cards_active = getattr(agent, "_qd_cards_active", None) or []
        cards_injected = getattr(agent, "_qd_cards_injected", None) or []
        self.emit(
            "run_finish",
            status=status,
            result_sha=_sha(result),
            steps=getattr(agent, "_steps_taken", None),
            tool_call_errors=sum(1 for e in getattr(agent, "tool_call_errors", []) if e),
            duration_s=round(time.time() - self._t0, 3),
            cards_active=cards_active,
            cards_injected=cards_injected,
        )
