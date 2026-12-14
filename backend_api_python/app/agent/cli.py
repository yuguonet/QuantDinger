#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Agent CLI — 命令行入口（壳）。

用法（从 backend_api_python/ 目录运行）：
  # 交互模式
  python -m app.agent.cli

  # 单次对话
  python -m app.agent.cli "分析603466"

  # 显示配置信息
  python -m app.agent.cli --info

  # 列出可用工具
  python -m app.agent.cli --list-tools

  # 列出可用技能
  python -m app.agent.cli --list-skills
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time

# ★ stdout = 结果通道：在**任何第三方 import 之前**先把日志钉到 stderr
# CLI 的 stdout 要能被直接消费（`python -m app.agent.cli "问题" | ...`）。
# 但 mimoagent 及其依赖会在 import 期就 logger.info(...)，若那时 root 还没有
# handler，后配置的人只能"事后补救"——**已经写出去的那几行追不回来**
# （实测：`--info` 的 stdout 前 6 行就是 mimo 的 ripgrep / Git 工具链日志）。
# ⇒ 入口处**最先** basicConfig（后续 `app.agent.log` 检测到已有 handler 会跳过，
#   且其"stdout handler 一律改指 stderr"的收口仍保留，双保险）。
logging.basicConfig(
    stream=sys.stderr,
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").strip().upper(), logging.INFO),
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)

# gbk 控制台编码保护（与 run.py 一致）：模型输出可能含 emoji/特殊符号，
# 若 stdout 为 gbk 控制台会因无法编码崩溃。统一重配置为 utf-8 + replace。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# 路径设置（**直接**运行 cli.py 时需要；`python -m app.agent.cli` 由 Python 自带）
# 只挂 backend_api_python 一层（保证 `import app.*` 可用）。
# ★  修正（对照  红线）：原实现还把 `app/agent` 本身也 insert 到
#   sys.path[0]，注释写着"agent 包内一律用裸名"——那是 ** 之前**的旧口径。
#    起全包统一 `app.agent.*`、活代码裸名 import 0 处，这段既无必要又有害：
#   实证（`tmp/probe_cli_syspath_20261014.py`）显示它执行后裸名 `tools`/`memory`/
#   `rag` 均可被 import，且 **`tools` 裸名与 `app.agent.tools` 是两个不同的
#   module 对象**（同一份文件加载两遍）= 事故 M-1（模块级单例双份、状态互不可见）
#   在 CLI 进程里的活跃风险敞口。
#   ⚠ 残留（解释器行为，改不掉）：直接跑 `python app/agent/cli.py` 时 Python 会
#   自动把脚本所在目录放进 sys.path[0]，裸名仍然可达 —— 所以**统一用
#   `python -m app.agent.cli`**（docstring 里的用法），别直接跑脚本文件。
def _find_backend_root() -> str:
    """向上搜索 backend 根（含 `app/__init__.py` 的目录）。

    支持 `python cli.py` **直跑**（无包上下文，不能用相对导入）与
    `python -m app.agent.cli`；不依赖 agent 的嵌套深度 ⇒ agent 目录搬到哪都能
    定位 backend（迁移无关）。`QD_BACKEND_ROOT` env 可显式指定。
    """
    env = (os.getenv("QD_BACKEND_ROOT") or "").strip()
    if env and os.path.isdir(env):
        return os.path.abspath(env)
    p = os.path.dirname(os.path.abspath(__file__))
    for _ in range(16):
        if os.path.isfile(os.path.join(p, "app", "__init__.py")):
            return p
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))  # 兜底

_project_root = _find_backend_root()
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(_project_root, ".env"), override=False)
except ImportError:
    pass

# ★ stdout = 结果通道
# mimoagent 重装为纯净上游版后，其 QD_LLM_DEBUG 调试转储
# （裸 print 摘要 + CWD 落 llm_inputs.log，历史调试产物）已从包内根除 ——
# 原「默认关」策略（曾在本入口、后上移 mimo_boot）随之撤销。
# 日志 handler 的 stderr 收口见 `_pin_mimo_log_to_stderr()` 与 mimo_boot，仍有效。


def _pin_mimo_log_to_stderr():
    """把 mimoagent 的日志钉到 stderr，返回本次被改指的 handler 数。

    ★ 调用时机是**硬要求**：必须赶在「可能触发 mimoagent 子模块 import 的动作」
      **之前**。它绕开 root（具名 logger + propagate=False），入口的 basicConfig
      与 `log.py` import 期的收口都管不到；而 ripgrep / Git 工具链模块是
      **import 当场**就往 stdout 打就绪日志 —— 晚一步那几行就追不回来。
    """
    from app.agent import mimo_boot
    mimo_boot.ensure_mimoagent()  # noqa: F401  # 解析链：pip → MIMOAGENT_SRC → 源码候选；
    # 裸 import 会绕过解析链，环境差时只有裸 ModuleNotFoundError（2026-12-11 实测）
    from app.agent.log import ensure_console_on_stderr
    return ensure_console_on_stderr()


def _import_agent():
    """延迟导入 agent 组件（避免包命名空间冲突）。"""
    # 原来这里还导出一个进程级 `llm` 实例（旧自建 llm/ 包的
    # create_llm()），交互循环退出时 `await llm.close()`。LLM 出口统一到
    # `app.agent.llm` 后没有这个对象了 —— mimo 的 Model 没有 async close，
    # 连接随进程退出回收即可。
    # ★ 收口必须**卡在 mimoagent import 之后、agent 包 import 之前**：
    #   mimoagent 在 **import 期**就给具名 logger `mimoagent` 挂 RichHandler→stdout
    #   并 `propagate=False`（`.venv/.../mimoagent/utils/log.py` 的
    #   `_setup_root_logger()`）——它绕开 root，入口的 basicConfig 与 `log.py`
    #   import 期的收口都管不到它；而它 import 链里（ripgrep / Git 工具链就绪
    #   日志）**当场就往 stdout 写**，晚一步那几行就追不回来。
    #   ⚠ 顺序不能换：先 import mimoagent 让它把 logger 配完，再收口，
    #   然后才 import agent 包（此时它 import 链里的日志已全部走 stderr）。
    _pin_mimo_log_to_stderr()

    from app.agent.agent import agent, settings, skills, DEFAULT_SESSION_ID
    from app.agent.log import ensure_console_on_stderr
    ensure_console_on_stderr()  # agent 包 import 期可能又带进新的第三方 logger
    return agent, settings, skills, DEFAULT_SESSION_ID


#  核心：统一 Agent 对话（组件从 agent.py 导入）

import concurrent.futures as concurrent_futures_timeout


async def _run_chat(message: str, session_id: str = None, _future_sink: list = None):
    """统一对话入口：通过消息队列执行，和 Flask/Cron 同一条链路。

    _future_sink: 可选列表，调用方传入后本次任务的 Future 会被 append 进去，
    供 SIGINT handler / KeyboardInterrupt 分支置取消位（Ctrl+C 协作中止）。
    """
    from app.agent.message_queue import submit
    from app.agent.session_names import cli_session
    session_id = session_id or cli_session()

    print(f"\n[会话] Session: {session_id}", flush=True)
    print(f"[对话] Message: {message}", flush=True)
    print(f"[wrench] 模式: task | 技能: {len(_import_agent()[2])} 个", flush=True)
    print("-" * 50, flush=True)

    # 原先 300s 是硬编码，多阶段任务跑到一半就被掐断
    # （实测 phase #1 单阶段就 188s，4 阶段必然超时，日志里只看到 TimeoutError，
    #   极易被误判成 agent 崩溃）。改为可配置，默认不变。
    from app.agent.qd_config import _safe_env_int as _safe_env_int
    _timeout = _safe_env_int("CLI_RUN_TIMEOUT", 900)  # 300→900（用户定调，多阶段任务完整跑完）
    future = submit(message, session_id=session_id, timeout=_timeout)
    if _future_sink is not None:
        _future_sink.append(future)

    #  三修：future.result(900) 是一次 900s 的长等待——Windows 上
    # SIGINT handler 执行完返回后 wait 继续等、不抛 KeyboardInterrupt，
    # KeyboardInterrupt 分支永远不执行（用户体感"Ctrl+C 无效"）。
    # 改为 0.5s 分片轮询：每个分片醒来查一次停止位；停止位由 SIGINT handler /
    # KeyboardInterrupt 分支置上（message_queue.request_stop）——
    # worker 的中断探针在工具/步边界中止 agent.run，这里随即收尾。
    from app.agent.message_queue import request_stop as _req_stop, is_session_stop_requested

    _stop_asked = False
    deadline = time.time() + _timeout
    content = None
    while True:
        try:
            content = future.result(timeout=0.5)
            break  # 正常完成
        except concurrent_futures_timeout.TimeoutError:
            pass
        except KeyboardInterrupt:
            _stop_asked = True
        if _stop_asked or is_session_stop_requested(str(session_id)):
            if not _stop_asked:
                pass
            print("\n⚠ 已请求停止，等 worker 在当前工具/步边界停下…（再按 Ctrl+C 强制退出）")
            # 等 worker 收尾（探针中止 run → worker set_result('') → result 返回）
            try:
                content = future.result(timeout=30)
            except BaseException:
                content = "[run_error] 用户中断"
            break
        if time.time() > deadline:
            # P1-3（2026-12-14）：future.cancel() 是坏开关——对运行中任务恒 False 且
            # 不置位（concurrent.futures 语义），超时后 run 仍烧 token。改为 request_stop
            # 置停止位：孤儿 run 在下一个步/工具边界协作自停（与 Ctrl+C 同链路）。
            _req_stop(session_id)
            print("\n⚠ 超时，已请求停止，等 worker 在当前工具/步边界停下…")
            try:
                content = future.result(timeout=30)
            except BaseException:
                content = f"[run_error] 超过 {_timeout}s 未完成"
            break
    # ★ flush=True 必需（实测根因）：stdout 走管道/重定向时为**块缓冲**
    # ⇒ 不 flush 的话答案要等**进程退出**才可见，用户会误判成"被收尾（C3P）阻塞"。
    # ① 的结果先出本身是好的（agent 返回后立刻到这里），卡住的是缓冲区。
    print(f"\n{content}", flush=True)
    return content


def _flush_and_exit(code: int = 0) -> None:
    """确保输出落盘后直接结束进程。

    2026-09-14：任务跑完（结果已打印、决策树与 qd_agent_traces 已落库）后进程却挂住不退出。
    原因不在 agent：数据源层有**模块级长生命周期线程池**
    （`app/data_sources/coordinator.py` 的 `_timeout_pool` / `_mkline_timeout_pool`），
    而 `concurrent.futures` 自身注册的 atexit 钩子会 **join** 这些 worker——只要有一个
    worker 卡在无超时的网络请求上，进程就永远退不出去（后台 agent 线程都已是 daemon，
    不是它们的锅）。
    CLI 是一次性进程，跑完即退是正确语义，故显式 flush 后直接结束。
    """
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(code)


#  信息显示

def _print_info():
    """显示配置信息。"""
    # ⚠️ _import_agent() 返回 4 元组 (agent, settings, skills, DEFAULT_SESSION_ID)。
    _, settings, skills, _ = _import_agent()

    print("=" * 60)
    print("QuantDinger Agent — CLI")
    print("=" * 60)
    print(f"\n  环境: {settings.env}")
    print(f"  版本: {settings.version}")
    print(f"  技能: {len(skills)} 个")

    try:
        from app.agent.llm import resolve_provider
        spec = resolve_provider()
        print(f"\n  ── LLM（mimoagent models）──")
        print(f"  Provider: {spec.name}")
        print(f"  Base URL: {spec.base_url}")
        print(f"  Model: {spec.model}")
        print(f"  API Key: {'已配置' if spec.api_key else '未配置'}")
    except Exception as e:
        print(f"\n  LLM: {e}")

    print("\n" + "=" * 60)


def _list_tools():
    """列出**运行期**拼出来的工具面（按域分组）。

    ★ 2026-10-14：原来只打印一句"工具通过 list_tools/search_tools 动态发现"
      —— 等于这个入口什么也没给用户。工具面是**运行期拼装**的：
      域目录扫描 + 能力层让位（`capabilities.loader` 会按同名/近重名让位，
      实测 29 项工具层让位），**只看代码目录无法得知最终有哪些工具**，
      所以 CLI 必须能把它打出来（而不是让使用者去猜）。
    """
    # 工具面预热会 import mimoagent.tools.*（ripgrep / Git 工具链），那些模块
    # import 当场就往 stdout 打就绪日志 ⇒ 预热**之前**先收口（见
    # `_pin_mimo_log_to_stderr` 的时机说明）。
    _pin_mimo_log_to_stderr()

    from app.agent.qd_tool_face import warmup_tool_face
    from app.agent.tools._base import ToolProvider

    warm = warmup_tool_face()
    provider = ToolProvider.get_or_build()

    by_domain = {}
    for name in provider.get_tool_names() or []:
        by_domain.setdefault(provider.get_domain(name) or "?", []).append(name)

    print(f"\n[wrench] 工具面 {len(by_domain) and sum(len(v) for v in by_domain.values())} 个"
          f"（域工具 + 能力层 {warm.get('capabilities', 0)}；预热 {warm.get('elapsed', 0)}s）\n")
    for dom in sorted(by_domain, key=lambda d: (-len(by_domain[d]), d)):
        names = by_domain[dom]
        print(f"  ── {dom}  ({len(names)})")
        for i in range(0, len(names), 3):     # 每行 3 个，别把终端刷爆
            print("     " + "".join(f"{n:<34s}" for n in names[i:i + 3]).rstrip())
    print("\n  运行期还会按任务**预选**子集（`plan/tool_plan.py`），"
          "不是每轮全量下发。")
    if warm.get("error"):
        print(f"\n  ⚠ 能力层预热失败: {warm['error']}")


def _list_skills():
    """列出所有技能。"""
    _, _, skills, _ = _import_agent()   # 4 元组，见 _print_info 处的说明

    print(f"\n[skills] 可用技能 ({len(skills)} 个):\n")
    for info in skills.list_skills():
        print(f"  {info['name']:30s} {info['description'][:60]}")


#  主入口

def main():
    parser = argparse.ArgumentParser(description="QuantDinger Agent CLI")
    parser.add_argument("message", nargs="?", help="消息内容")
    parser.add_argument("--session", "-s", default=None, help="Session ID")
    parser.add_argument("--info", action="store_true", help="显示配置信息")
    parser.add_argument("--list-tools", action="store_true", help="列出可用工具")
    parser.add_argument("--list-skills", action="store_true", help="列出可用技能")

    args = parser.parse_args()

    if args.info:
        _print_info()
        return
    if args.list_tools:
        _list_tools()
        return
    if args.list_skills:
        _list_skills()
        return

    _import_agent()
    # 默认不再用共享 'default'，改为**进程级** cli:<pid> ——
    # 同一进程多轮共享历史，跨进程（含定时播报短进程）隔离。显式 --session 仍原样生效。
    from app.agent.session_names import cli_session
    session_id = args.session or cli_session()

    # LLM 录制探针（默认关闭）
    # ★ 位置是硬要求：必须在 `_import_agent()` **之后**。探针要 import
    #   mimoagent.models.openai_chat 才能打类级 patch，而 mimoagent 在
    #   **import 期**就往 stdout 写就绪日志——若赶在 _import_agent() 前
    #   触发它，那几行会污染 stdout 结果通道（`_pin_mimo_log_to_stderr`
    #   的收口还没执行，追不回来）。放在此处既已收口完毕，又远早于首次
    #   LLM 调用（submit 才触发），patch 对后续所有模型实例生效。
    # 用途：把每步真实 payload 录下来做离线复放/单步计时优化——
    # 定位「哪一步慢、慢在想还是慢在写」只能靠它，靠整链重跑既慢又不可控。
    try:
        from app.agent.llm_capture import maybe_install as _cap_install
        _cap_out = _cap_install()
        if _cap_out:
            print(f"[rec] LLM 录制已开启 -> {_cap_out}", flush=True)
            if args.message:
                from app.agent.llm_capture import _append as _cap_append
                _cap_append(_cap_out, {"event": "meta_message",
                                       "message": args.message,
                                       "session": session_id})
    except Exception as _cap_e:
        # 不静默：探针挂了 = 这轮没有可复放数据，事后无法归因
        print(f"[rec] ⚠ 录制探针安装失败（本次无录制数据）: {_cap_e}", flush=True)

    if args.message:
        try:
            from app.agent.llm import resolve_provider
            spec = resolve_provider()
            if not spec.api_key:
                print(f"⚠  警告: {spec.name} API Key 未配置")
        except Exception:
            pass

        from app.agent.message_queue import init_workers
        init_workers(4)
        asyncio.run(_run_chat(args.message, session_id))
        # ① 结果先出：收尾链在后台线程里（C3P 实测 80~155s）。此处显式等一次，
        #   否则 `os._exit` 会把本轮落库/追责/案例一起带走（结构性实证）。
        try:
            from app.agent.qd_aftercare import wait_tail_grace
            wait_tail_grace()
        except Exception:
            pass
        # 单次消息模式：跑完即退（见 _flush_and_exit 说明——否则会被数据源线程池拖住）
        _flush_and_exit(0)
    else:
        # 交互模式（单个事件循环，避免 PostgresMemory 连接池随循环销毁重建）
        import signal
        from app.agent.message_queue import init_workers
        init_workers(4)

        _ctrl_c_count = 0
        _active_future = []  # 当前在跑的任务 Future（_run_chat 注册，_force_exit 取消）

        def _force_exit(signum, frame):
            """第一次：置协作取消位；第二次：立即强退。

            2026-09-17 修复：旧实现计数被交互循环 finally 清零，强退通道永不可达。
            """
            nonlocal _ctrl_c_count
            _ctrl_c_count += 1
            if _ctrl_c_count >= 2:
                print("\n 强制退出!", flush=True)
                # ① 收尾保护：给了上限（默认 12s），超时即放弃；用户是有意强退
                try:
                    from app.agent.qd_aftercare import wait_tail_grace
                    wait_tail_grace()
                except Exception:
                    pass
                os._exit(0)
            try:
                from app.agent.message_queue import request_stop
                request_stop(session_id)
            except Exception:
                pass
            print("\n⚠ 已请求停止；再按一次 Ctrl+C 强制退出", flush=True)

        print(f"\n[机器人] QuantDinger Agent CLI")
        print(f"[会话] Session: {session_id}")
        print(f"[提示] /quit 退出，Ctrl+C 中断当前任务\n")

        async def _interactive_loop():
            nonlocal _ctrl_c_count
            _import_agent()
            while True:
                try:
                    _ctrl_c_count = 0  # 每轮重置
                    message = input("You> ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\n 再见!", flush=True)
                    break

                if not message:
                    continue
                _active_future.clear()
                if message == "/quit":
                    print(" 再见!")
                    break

                try:
                    signal.signal(signal.SIGINT, _force_exit)
                    await _run_chat(message, session_id, _future_sink=_active_future)
                except KeyboardInterrupt:
                    #  Ctrl+C 修复：置取消位让 worker 协作中止；
                    # 连续第二次 Ctrl+C 由 _force_exit 直接 os._exit（计数不再被清零）
                    print("\n⚠ 已请求中断（再按一次 Ctrl+C 强制退出）", flush=True)
                except Exception as e:
                    print(f"\n 异常: {e}")
                    import traceback
                    traceback.print_exc()
                finally:
                    signal.signal(signal.SIGINT, signal.default_int_handler)

            # 原先在这里 `await llm.close()` 关 LLM 客户端。
            # 统一到 `app.agent.llm` 后没有这个对象：mimo 的 Model 只持一个
            # openai client，没有 async close，连接随进程退出回收。
            # 需要显式释放的场合调 `app.agent.llm.clear_model_cache()`。

        try:
            asyncio.run(_interactive_loop())
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass  # 退出期信号，忽略
        try:
            from app.agent.qd_aftercare import wait_tail_grace
            wait_tail_grace()          # 正常退出（/quit、EOF）也等一次，有界
        except Exception:
            pass


if __name__ == "__main__":
    main()
