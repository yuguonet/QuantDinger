# -*- coding: utf-8 -*-
"""mcp_client —— 通用 MCP 客户端工具（把外部 MCP 服务器的能力接进 agent 工具面）。

★ 为什么只需要「一个文件 + .env」
  工具面是零配置自发现的：`tools/*.py` 里的**公开函数**会被 ToolProvider 自动注册
  （`_` 开头的函数天然退出扫描）。所以接一个 MCP 服务器不需要改注册表、不需要新建
  域目录、不需要动 requirements，只要两步：
    1) 本文件放进 `tools/`（顶层目录 ⇒ domain=common，每个阶段都在场）；
    2) `.env` 里写 `QD_MCP_SERVERS`（服务器命令/参数）与 `QD_MCP_DEFAULT_SERVER`。
  MCP 服务器本身是**外部进程**（如 `uvx --from mcp-server-time mcp-server-time`），
  由本工具按需拉起，不常驻。

★ 传输：stdio + 换行分隔 JSON-RPC 2.0（只用标准库，零新增依赖）
  项目 requirements 并没有声明 `mcp` SDK；如果为了"加一个工具"去加一条硬依赖，
  容器/CI 任何一处漏装都会让整块工具面导入失败。因此这里直接按 MCP 规范实现
  stdio 传输：`subprocess` 拉起服务器，stdout 读线程收 JSON-RPC 消息、stderr 读线程
  收诊断日志。**不支持 HTTP/SSE 传输**（那需要额外依赖与长连接生命周期管理）。

★ 会话生命周期：进程内复用 + 空闲超时 + 退出清理
  单次 MCP 调用的固定开销 = 拉起服务器进程 + initialize 握手 ≈ 1.5s（实测：uvx、
  uvx --offline、uv tool 预装 exe 三者相同 —— 慢在**服务器端 Python + mcp SDK 的导入**，
  不是 uvx 解析环境）。所以这里按服务器名**复用会话**：同进程内第二次调用起约 10ms；
  空闲 `QD_MCP_SESSION_TTL` 秒（默认 120）后由下一次访问顺手回收，不额外起定时线程；
  进程退出时 atexit 统一关停（关 stdin → 超时按进程树强杀）。
  失败兜底：传输级错误（服务器已退出/写管道断）立即淘汰该会话并**重试一次**（换新进程）；
  超时不重试（否则最坏要等 2×timeout）。`QD_MCP_SESSION_TTL=0` 退回"每次一个短会话"。
  为什么不做全局长驻：会话本就是每进程一份（多 worker 各持一份是预期），真正要防的是
  泄漏 —— 靠 TTL + atexit + 进程存活检查（poll）三道兜住。

★ 易错点
  - stdout 是**协议通道**：非 JSON 行（有的服务器会往 stdout 打启动日志）一律丢弃，
    否则会把协议流解析坏；诊断信息只认 stderr，失败时把 stderr 尾部拼进错误里。
  - 服务器可能**反向发请求**（ping / sampling / roots/list…），不回应它就会一直等；
    这里对 `ping` 回空结果、其余方法回 -32601，避免双方互相等死。
  - 同一会话上的请求必须**串行**（等待逻辑会丢弃非本次 id 的响应，并发会互相吞消息），
    故每个会话带一把 RPC 锁；不同服务器/不同会话之间天然并行。
  - Windows 下 Popen 必须带 `CREATE_NO_WINDOW`，否则每次工具调用都闪黑框。
  - 图片/音频/二进制资源**不能原样塞进返回值**（base64 会撑爆内存与上下文），
    只回 `[image ...]` 摘要；`text` 与 `resource.text` 才进正文。
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from ._base import ToolResult

logger = logging.getLogger(__name__)

# ── 配置键（全部来自 .env，运行期实时读取）──────────────────────────────────
_ENV_SERVERS = "QD_MCP_SERVERS"            # JSON：{name: {command, args, env, cwd, timeout}}
_ENV_DEFAULT = "QD_MCP_DEFAULT_SERVER"     # 默认服务器名；空则取第一个
_ENV_TIMEOUT = "QD_MCP_TIMEOUT"            # 单次请求超时秒数（默认 30）
_ENV_SESSION_TTL = "QD_MCP_SESSION_TTL"    # 会话空闲回收秒数（默认 120；0=不复用，每次新进程）

_DEFAULT_TIMEOUT = 30.0
_CLIENT_INFO = {"name": "quantdinger-agent", "version": "1.0.0"}
# 先按最新协议协商，被拒再降级（老服务器只认 2024-11-05）
_PROTOCOL_VERSIONS = ("2025-06-18", "2024-11-05")
_MAX_LIST_PAGES = 20                       # tools/list 分页上限（防服务器游标死循环）


class _McpConfigError(RuntimeError):
    """配置错误（.env 未配置 / JSON 非法 / 缺 command）——直接回给模型看。"""


class _McpError(RuntimeError):
    """协议层错误（服务器返回 error、超时、进程退出）。"""

    def __init__(self, code: int, message: str, data: Any = None,
                 stderr_tail: str = ""):
        super().__init__("MCP error %s: %s" % (code, message))
        self.code = code
        self.message = message
        self.data = data
        self.stderr_tail = stderr_tail or ""

    def detail(self) -> str:
        """给模型看的完整错误文本（含服务器 stderr 尾部，便于定位启动失败）。"""
        tail = self.stderr_tail.strip()
        return "%s%s" % (self.message, ("\n服务器 stderr:\n" + tail[-1200:]) if tail else "")


# ── 配置解析 ───────────────────────────────────────────────────────────────
def _load_registry() -> Dict[str, dict]:
    """读 `QD_MCP_SERVERS` 并做形状校验，返回 {name: 规范化 cfg}。

    抛出 _McpConfigError（配置类错误要能直接告诉用户怎么改 .env）。
    """
    raw = (os.getenv(_ENV_SERVERS) or "").strip()
    if not raw:
        raise _McpConfigError(
            "未配置 %s。请在 .env 里写一个 JSON，例如：\n"
            '  %s={"time": {"command": "uvx", "args": ["--from", "mcp-server-time", "mcp-server-time"]}}'
            % (_ENV_SERVERS, _ENV_SERVERS)
        )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise _McpConfigError("%s 不是合法 JSON：%s" % (_ENV_SERVERS, e))
    if not isinstance(data, dict) or not data:
        raise _McpConfigError("%s 必须是非空 JSON 对象（name → 配置）" % _ENV_SERVERS)

    out: Dict[str, dict] = {}
    for name, cfg in data.items():
        if not isinstance(cfg, dict):
            raise _McpConfigError("服务器 %r 的配置必须是 JSON 对象" % name)
        command = str(cfg.get("command") or "").strip()
        if not command:
            raise _McpConfigError("服务器 %r 缺少 command（可执行命令）" % name)
        args = cfg.get("args") or []
        if isinstance(args, str):        # 允许 "a b c" 简写
            args = args.split()
        if not isinstance(args, list):
            raise _McpConfigError("服务器 %r 的 args 必须是数组或字符串" % name)
        try:
            timeout = float(cfg.get("timeout") or os.getenv(_ENV_TIMEOUT) or _DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            raise _McpConfigError("服务器 %r 的 timeout 不是数字" % name)
        out[str(name)] = {
            "command": command,
            "args": [str(a) for a in args],
            "env": {str(k): str(v) for k, v in (cfg.get("env") or {}).items()},
            "cwd": cfg.get("cwd") or "",
            "timeout": timeout,
        }
    return out


def _resolve_cfg(server: str = "") -> tuple:
    """定位目标服务器配置。返回 (name, cfg)；名字不存在时抛 _McpConfigError。"""
    registry = _load_registry()
    name = (server or os.getenv(_ENV_DEFAULT) or "").strip()
    if not name:
        name = next(iter(registry))
    if name not in registry:
        raise _McpConfigError(
            "未知服务器 %r；已配置：%s" % (name, ", ".join(sorted(registry)))
        )
    return name, registry[name]


def _command_path(cfg: dict) -> Optional[str]:
    """解析命令真实路径；返回 None 表示 PATH 里找不到。"""
    cmd = cfg["command"]
    if os.path.sep in cmd or (os.path.altsep and os.path.altsep in cmd):
        return cmd if Path(cmd).exists() else None
    return shutil.which(cmd)


# ── stdio 会话 ─────────────────────────────────────────────────────────────
class _StdioSession:
    """一次性的 MCP stdio 会话（spawn → initialize → request... → close）。"""

    def __init__(self, cfg: dict):
        self._cfg = cfg
        self._timeout = float(cfg.get("timeout") or _DEFAULT_TIMEOUT)
        self._proc: Optional[subprocess.Popen] = None
        self._queue: "queue.Queue[dict]" = queue.Queue()
        self._err_lines: "deque[str]" = deque(maxlen=60)
        self._junk_lines: "deque[str]" = deque(maxlen=20)
        self._id = 0
        self._write_lock = threading.Lock()
        # 同一会话的 RPC 必须串行：等待逻辑只认本次请求 id，并发会让响应互相被丢弃
        self.rpc_lock = threading.RLock()
        self.protocol_version = ""
        self.server_info: Dict[str, Any] = {}

    def alive(self) -> bool:
        """服务器进程是否还活着（池化会话复用前的存活检查）。"""
        proc = self._proc
        return proc is not None and proc.poll() is None

    # 启动 / 关停 -----------------------------------------------------------
    def open(self) -> "_StdioSession":
        exe = _command_path(self._cfg)
        if exe is None:
            raise _McpConfigError(
                "找不到命令 %r（请先安装并在 PATH 中可用，或在 .env 的 %s 里改 command）"
                % (self._cfg["command"], _ENV_SERVERS)
            )
        env = os.environ.copy()
        env.update(self._cfg.get("env") or {})
        kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                [exe] + list(self._cfg["args"]),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=self._cfg.get("cwd") or None, env=env,
                bufsize=0, close_fds=True, **kwargs,
            )
        except OSError as e:
            raise _McpError(-32000, "启动 MCP 服务器失败：%s" % e)
        threading.Thread(target=self._read_stdout, name="mcp-stdout", daemon=True).start()
        threading.Thread(target=self._read_stderr, name="mcp-stderr", daemon=True).start()

        # initialize + protocolVersion 协商（被拒则降级重试一次）
        last_err: Optional[_McpError] = None
        for ver in _PROTOCOL_VERSIONS:
            try:
                res = self.request("initialize", {
                    "protocolVersion": ver,
                    "capabilities": {},
                    "clientInfo": _CLIENT_INFO,
                })
                self.protocol_version = str(res.get("protocolVersion") or ver)
                self.server_info = res.get("serverInfo") or {}
                self.notify("notifications/initialized")
                return self
            except _McpError as e:
                last_err = e
                if e.code not in (-32602, -32600) and "protocol" not in str(e.message).lower():
                    raise
        raise last_err or _McpError(-32603, "initialize 失败")

    def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()          # 规范：stdin EOF ⇒ 服务器自行退出
        except Exception:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._kill_tree(proc.pid)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        except Exception:
            pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        self._proc = None

    def __enter__(self):
        return self.open()

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    @staticmethod
    def _kill_tree(pid: int) -> None:
        """Windows 上按进程树强杀（uvx/npx 会另起真正的服务器子进程）。"""
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True, timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                return
            except Exception:
                pass          # 退回单进程 kill
        try:
            os.kill(pid, 9)
        except Exception:
            pass

    # 读写线程 -------------------------------------------------------------
    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except Exception:
                    self._junk_lines.append(line.decode("utf-8", "replace")[:300])
                    continue
                if not isinstance(msg, dict):
                    continue
                # 服务器 → 客户端请求：必须回，否则服务器会阻塞等结果
                if "method" in msg and "id" in msg:
                    self._answer_server_request(msg)
                    continue
                if "id" in msg:
                    self._queue.put(msg)
                # 无 id 的通知：忽略
        except Exception:
            pass
        finally:
            self._queue.put({"_eof": True})

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for raw in iter(proc.stderr.readline, b""):
                text = raw.decode("utf-8", "replace").rstrip()
                if text:
                    self._err_lines.append(text)
        except Exception:
            pass

    def _answer_server_request(self, msg: dict) -> None:
        method = msg.get("method")
        if method == "ping":
            reply = {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}
        else:
            reply = {"jsonrpc": "2.0", "id": msg.get("id"),
                     "error": {"code": -32601, "message": "客户端不支持 %s" % method}}
        try:
            self._send(reply)
        except _McpError:
            pass

    # 协议请求 -------------------------------------------------------------
    def _send(self, payload: dict) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise _McpError(-32000, "MCP 会话已关闭")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as e:
                raise _McpError(-32000, "写入 MCP 服务器失败（进程可能已退出）：%s" % e,
                                stderr_tail=self._stderr_tail())

    def _stderr_tail(self) -> str:
        return "\n".join(list(self._err_lines)[-30:])

    def request(self, method: str, params: Optional[dict] = None,
                timeout: Optional[float] = None) -> dict:
        """发一个 JSON-RPC 请求并等匹配 id 的响应。"""
        limit = self._timeout if timeout is None else float(timeout)
        self._id += 1
        rid = self._id
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

        deadline = time.monotonic() + limit
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise _McpError(-32001, "等待 %s 响应超时（%ss）" % (method, limit),
                                stderr_tail=self._stderr_tail())
            try:
                reply = self._queue.get(timeout=remain)
            except queue.Empty:
                continue
            if reply.get("_eof"):
                self._queue.put(reply)      # 让后续等待也立即感知到 EOF
                raise _McpError(-32000, "MCP 服务器已退出", stderr_tail=self._stderr_tail())
            if reply.get("id") != rid:
                continue                    # 旧响应/异步响应，丢弃
            if "error" in reply:
                err = reply.get("error") or {}
                raise _McpError(int(err.get("code", -32603)), str(err.get("message", "")),
                                err.get("data"), stderr_tail=self._stderr_tail())
            return reply.get("result") if "result" in reply else {}

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    # 业务方法 -------------------------------------------------------------
    def list_tools(self) -> List[dict]:
        """tools/list，自动翻页（nextCursor）。"""
        tools: List[dict] = []
        cursor = None
        for _ in range(_MAX_LIST_PAGES):
            res = self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(res.get("tools") or [])
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments})


# ── 会话池（进程内复用 + 空闲回收）────────────────────────────────────────
# 为什么需要：单次调用固定开销 ≈1.5s，且实测与 uvx/exe 无关（慢在服务器端 Python 启动
# 与 mcp SDK 导入）。复用后同进程第二次调用起约 10ms。
# 只按"服务器名"做键：同一 .env 配置下同名服务器永远是同一条命令；配置改了由指纹作废旧会话。
_SESSION_LOCK = threading.Lock()
# 首次拉起串行锁（2026-12-12 实测）：两个 uvx 服务器**并发首次启动**会同时
# 装 mcp SDK → pywin32 wheel 装到同一 uv 缓存 tmp 目录互锁（os error 32，
# 实测 time/fetch 双服务器并发拉起即撞）。串行化首次 open()；会话复用路径
# 不持锁（快路径）；装完缓存热后第二次起秒级，锁代价仅首次。
_STARTUP_LOCK = threading.Lock()
_SESSIONS: Dict[str, dict] = {}          # name → {"sess": _StdioSession, "last_used", "sig"}
_DEFAULT_SESSION_TTL = 120.0


def _session_ttl() -> float:
    """空闲回收秒数：默认 120；<=0 表示不复用（每次一个短会话，退回旧行为）。"""
    try:
        return float(os.getenv(_ENV_SESSION_TTL, str(_DEFAULT_SESSION_TTL)))
    except (TypeError, ValueError):
        return _DEFAULT_SESSION_TTL


def _cfg_sig(cfg: dict) -> str:
    """配置指纹：command/args/env/cwd/timeout 任一变更 ⇒ 旧会话作废重建。"""
    return json.dumps({k: cfg.get(k) for k in ("command", "args", "env", "cwd", "timeout")},
                      sort_keys=True, ensure_ascii=False)


def _sweep_locked(ttl: float) -> None:
    """回收空闲超时/已死的会话（调用方持锁；纯惰性清扫，不起定时线程）。"""
    now = time.time()
    for name in list(_SESSIONS):
        entry = _SESSIONS[name]
        if entry.get("in_flight", 0) > 0:      # #14：RPC 在途视为活跃不回收
            continue
        if (now - entry["last_used"]) > ttl or not entry["sess"].alive():
            entry["sess"].close()
            _SESSIONS.pop(name, None)


def _acquire(name: str, cfg: dict) -> Tuple[_StdioSession, bool]:
    """取会话：池内命中则复用（第二返回 True），否则新建并登记。"""
    ttl = _session_ttl()
    fresh = _StdioSession(cfg)
    if ttl <= 0:
        return fresh.open(), False
    sig = _cfg_sig(cfg)
    with _SESSION_LOCK:
        _sweep_locked(ttl)
        entry = _SESSIONS.get(name)
        if entry and entry["sig"] == sig and entry["sess"].alive():
            entry["last_used"] = time.time()
            return entry["sess"], True
        if entry:                      # 配置变了/进程死了：先关旧
            entry["sess"].close()
            _SESSIONS.pop(name, None)
    # 首次拉起串行（uvx 装依赖互锁防护）；池命中复用不走到这
    with _STARTUP_LOCK:
        fresh.open()
    with _SESSION_LOCK:
        entry = _SESSIONS.get(name)    # 并发下别人可能已建好：以先登记的为准
        if entry and entry["sig"] == sig and entry["sess"].alive():
            entry["last_used"] = time.time()
            keep = entry["sess"]
        else:
            _SESSIONS[name] = {"sess": fresh, "last_used": time.time(), "sig": sig, "in_flight": 0}
            keep = fresh
    if keep is not fresh:
        fresh.close()
    return keep, True


def _evict(name: str, sess: _StdioSession) -> None:
    """淘汰出错会话（只清自己那一条，避免误伤并发重建的新会话）。"""
    with _SESSION_LOCK:
        entry = _SESSIONS.get(name)
        if entry and entry["sess"] is sess:
            _SESSIONS.pop(name, None)
    try:
        sess.close()
    except Exception:
        pass


def _close_all() -> None:
    """进程退出统一关停（atexit）：不把服务器进程留给操作系统慢慢收尸。"""
    with _SESSION_LOCK:
        entries = list(_SESSIONS.values())
        _SESSIONS.clear()
    for entry in entries:
        try:
            entry["sess"].close()
        except Exception:
            pass


atexit.register(_close_all)


def _rpc_once(name: str, sess: _StdioSession, pooled: bool,
              fn: Callable[[_StdioSession], Any]) -> Any:
    """执行单次 RPC；池化会话按对象身份独立计数，覆盖等待 rpc_lock 的期间。"""
    if pooled:
        with _SESSION_LOCK:
            entry = _SESSIONS.get(name)
            if entry and entry["sess"] is sess:
                entry["in_flight"] = entry.get("in_flight", 0) + 1
    try:
        with sess.rpc_lock:
            return fn(sess)
    finally:
        if pooled:
            with _SESSION_LOCK:
                entry = _SESSIONS.get(name)
                # 会话可能已被淘汰并按同名重建：只能递减自己实际使用的池项。
                if entry and entry["sess"] is sess:
                    entry["in_flight"] = entry.get("in_flight", 0) - 1


def _rpc(name: str, cfg: dict, fn: Callable[[_StdioSession], Any]) -> Any:
    """在（可能复用的）会话上执行一段 RPC；传输级故障淘汰会话并重试一次。

    重试范围刻意只限 -32000（服务器已退出/写管道断）：这类错误换新进程就能恢复。
    超时（-32001）不重试 —— 否则最坏要等 2×timeout，对调用方更糟。
    """
    sess, pooled = _acquire(name, cfg)
    try:
        return _rpc_once(name, sess, pooled, fn)
    except _McpError as e:
        _evict(name, sess)
        if e.code != -32000:
            raise
        logger.warning("[mcp] 会话 %s 中断（%s），重建后重试一次", name, e.message)
    sess2, pooled2 = _acquire(name, cfg)
    try:
        return _rpc_once(name, sess2, pooled2, fn)
    except _McpError:
        _evict(name, sess2)
        raise


# ── 结果规整 ───────────────────────────────────────────────────────────────
def _render_content(result: dict) -> str:
    """把 MCP 的 content 数组压成可读正文（二进制只留摘要）。"""
    parts: List[str] = []
    for item in result.get("content") or []:
        if not isinstance(item, dict):
            parts.append(str(item))
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append(str(item.get("text") or ""))
        elif kind in ("image", "audio"):
            size = len(str(item.get("data") or ""))
            parts.append("[%s %s，base64 %d 字符]" % (kind, item.get("mimeType") or "?", size))
        elif kind == "resource":
            res = item.get("resource") or {}
            if "text" in res:
                parts.append(str(res.get("text") or ""))
            else:
                size = len(str(res.get("blob") or ""))
                parts.append("[resource %s %s，%d 字符]" % (
                    res.get("uri") or "?", res.get("mimeType") or "?", size))
        else:
            parts.append(json.dumps(item, ensure_ascii=False, default=str))
    return "\n".join(p for p in parts if p != "")


def _client_error(exc: Exception, action: str) -> ToolResult:
    """统一失败出口：配置错/协议错/其他异常都收敛成 ToolResult。"""
    if isinstance(exc, _McpConfigError):
        return ToolResult(success=False, error="MCP 配置错误：%s" % exc)
    if isinstance(exc, _McpError):
        logger.warning("[mcp] %s 失败：%s", action, exc.message)
        return ToolResult(success=False, error=exc.detail(),
                          metadata={"code": exc.code, "retriable": exc.code == -32001})
    logger.warning("[mcp] %s 异常：%s: %s", action, type(exc).__name__, exc)
    return ToolResult(success=False, error="MCP 调用失败：%s: %s" % (type(exc).__name__, exc))


# ── 对外工具（公开函数 = 注册到工具面）────────────────────────────────────
def mcp_list_servers() -> Union[Dict[str, Any], ToolResult]:
    """列出 .env 中配置的 MCP 服务器（不拉起进程），并标注命令是否在 PATH 中可用。

    Returns:
        服务器清单：default（默认服务器名）、count、servers（每项含 name、command、
        args、timeout、command_found）；配置缺失或非法时返回 ToolResult(success=False)。
    """
    try:
        registry = _load_registry()
    except Exception as e:
        return _client_error(e, "mcp_list_servers")
    servers = []
    for name, cfg in registry.items():
        servers.append({
            "name": name,
            "command": cfg["command"],
            "args": cfg["args"],
            "timeout": cfg["timeout"],
            "command_found": _command_path(cfg) is not None,
        })
    default = (os.getenv(_ENV_DEFAULT) or "").strip() or next(iter(registry))
    return {"default": default, "count": len(servers), "servers": servers}


def mcp_list_tools(server: str = "") -> Union[Dict[str, Any], ToolResult]:
    """列出一个 MCP 服务器提供的工具（tools/list），含每个工具的入参 JSON Schema。

    调用服务器前先用它看有哪些工具、参数怎么传；入参形状来自服务器的
    inputSchema（JSON Schema 对象）。

    Args:
        server: 服务器名（.env 中 QD_MCP_SERVERS 的键）；留空用默认服务器。

    Returns:
        工具清单：server、server_info、protocol_version、count、tools（每项含 name、
        description、input_schema）；失败返回 ToolResult(success=False)。
    """
    try:
        name, cfg = _resolve_cfg(server)

        def _do(sess: _StdioSession):
            return sess.list_tools(), dict(sess.server_info), sess.protocol_version

        tools, info, proto = _rpc(name, cfg, _do)   # 会话复用：第二次起不再付启动开销
        return {
            "server": name,
            "server_info": info,
            "protocol_version": proto,
            "count": len(tools),
            "tools": [{
                "name": t.get("name"),
                "description": (t.get("description") or "")[:800],
                "input_schema": t.get("inputSchema") or {},
            } for t in tools],
        }
    except Exception as e:
        return _client_error(e, "mcp_list_tools(%s)" % (server or "default"))


def mcp_call_tool(tool_name: str, arguments: str = "",
                  server: str = "") -> Union[Dict[str, Any], ToolResult]:
    """调用 MCP 服务器上的一个工具（tools/call），返回它的文本结果。

    先用 mcp_list_tools 查工具名与入参 Schema；arguments 传**JSON 对象字符串**，
    键名与 Schema 一致（如 '{"timezone": "Asia/Shanghai"}'）。服务器返回 isError=true
    时本工具判失败。

    Args:
        tool_name: 服务器上的工具名（见 mcp_list_tools）。
        arguments: 入参 JSON 对象字符串，留空表示无参数。
        server: 服务器名；留空用默认服务器。

    Returns:
        调用结果：server、server_info、tool、is_error、content（文本正文）、structured
        （服务器结构化结果，若有）；失败返回 ToolResult(success=False)。
    """
    name_for_log = "%s@%s" % (tool_name, server or "default")
    try:
        if not str(tool_name or "").strip():
            return ToolResult(success=False, error="tool_name 不能为空（先用 mcp_list_tools 查询）")
        args: dict = {}
        if isinstance(arguments, dict):          # 模型偶尔直接给对象
            args = arguments
        elif isinstance(arguments, str) and arguments.strip():
            try:
                parsed = json.loads(arguments)
            except json.JSONDecodeError as e:
                return ToolResult(success=False, error="arguments 不是合法 JSON：%s" % e)
            if not isinstance(parsed, dict):
                return ToolResult(success=False, error="arguments 必须是 JSON 对象（键值对）")
            args = parsed
        elif arguments not in (None, ""):
            return ToolResult(success=False, error="arguments 只接受 JSON 对象字符串")

        name, cfg = _resolve_cfg(server)
        result, server_info = _rpc(
            name, cfg,
            lambda s: (s.call_tool(str(tool_name).strip(), args), dict(s.server_info)))
        text = _render_content(result)
        out: Dict[str, Any] = {
            "server": name,
            "server_info": server_info,
            "tool": tool_name,
            "is_error": bool(result.get("isError")),
            "content": text,
        }
        if result.get("structuredContent") is not None:
            out["structured"] = result.get("structuredContent")
        if out["is_error"]:
            logger.warning("[mcp] 工具 %s 返回 isError", name_for_log)
            return ToolResult(success=False, error=text or "MCP 工具返回 isError",
                              metadata={"server": name, "tool": tool_name})
        return out
    except Exception as e:
        _r = _client_error(e, "mcp_call_tool(%s)" % name_for_log)
        # 指路（2026-12-12 实测）：模型常把**本地工具面已有**的工具（sector_members/
        # get_fund_flow 等金融数据工具）当 MCP 工具调 @default 服务器——配置里只有
        # time/fetch 服务器，根本没有金融工具，白跑 uvx 还撞依赖安装锁。指路纠错。
        if isinstance(_r, ToolResult) and not _r.success:
            try:
                from ._base import ToolProvider
                _names = ToolProvider.get_or_build().get_functions() or {}
                if str(tool_name).strip() in _names:
                    _r.error = ("%s\n【指路】%s 是**本地工具面已有**的工具——"
                              "直接调用它（不在 MCP 服务器上），不要用 mcp_call_tool。"
                              % (_r.error, tool_name))
            except Exception:
                pass
        return _r
