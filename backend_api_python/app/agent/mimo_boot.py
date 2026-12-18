# -*- coding: utf-8 -*-
"""mimoagent 依赖引导 —— 所有入口（cli/flask/message_queue/cron）统一从这里解析执行核。

解析顺序：
  1. 已安装的 mimoagent 包（pip install，生产推荐）
  2. 环境变量 MIMOAGENT_SRC 指向的源码目录（含 mimoagent/ 包的 src/）
  3. 相对路径候选（../mimoagent/src、<仓库根>/mimoagent/src 等常见放置位置）
  4. 都没有 → 报错并给出确切安装命令（不再抛裸 ModuleNotFoundError）

mimoagent 取码注意：XiaomiMiMo/mimoagent 的 **mimo-oss 分支**才是完整框架
（main 是上游 miniswe-agent 基线）；且必须按下方 `MIMOAGENT_PIN` 的 commit 取，
不能用分支名（分支会移动，装到的版本不可复现）。

★ 本模块还负责一件「第三方朝 stdout 输出」的收口（契约：stdout = 结果通道）：
  mimoagent 日志 handler 收口 stderr（下方 ensure_console_on_stderr）——
  RichHandler 的 Console 回落 stdout。必须放在**所有入口的共享引导**才覆盖得住：
  放在 cli.py 时 `scripts.exp_grind` 这类入口实测复现过污染。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# mimoagent 已重装为纯净上游版（patches/ 只打 Windows 补丁），其
# `models/openai_chat.py::_debug_dump_messages` / QD_LLM_DEBUG 调试转储
# （历史调试产物：裸 print 摘要 + CWD 落 llm_inputs.log）已从包内根除 ——
# 原「默认关」策略随之撤销，无需也不应再设该环境变量。

# ── 依赖 pin（2026-12-18 D2）─────────────────────────────────────────────
# 【为什么必须 pin】上游 `mimo-oss` 是**浮动分支**：此前安装提示直接指向
#   `refs/heads/mimo-oss.tar.gz`，容器重建/换机重装会静默换版本，而我们对上游
#   内部契约（_do_compact / _parse_tool_call / token_stats / MIMOCODE_CORE_TOOL_NAMES）
#   是 getattr 式访问——改了名不会报错，只会静默降级（见 upstream_compat.py 头注释）。
# 【口径】按 **commit** 取，不按分支、也不 pin tarball 哈希（GitHub 重新打包会变，
#   实测同一 commit 两次下载 sha256 不一致）。当前 pin = 本地已验证运行的版本基线
#   （mimoagent 0.1.0 @ 2026-10-15 分支头）。
# 【升级流程】改 MIMOAGENT_PIN → 重装 → 跑 tests/test_v9_mimo_upstream_contract_*.py。
#   本常量是 pin 的唯一真源，不另建 requirements 清单（避免两处漂移）。
# 【Windows 兼容补丁】上游四个文件假设 POSIX（路径/shell/rg/prompt），本机装好后需
#   一次性打 `backend_api_python/patches/mimoagent_windows.patch`——那是一次性的**环境
#   动作**，不并入本仓运行链路（agent 运行时既不检测也不自动补打）；补丁已在位时
#   四个文件带「QD 补丁」标记，可据此自查。
MIMOAGENT_PIN = "467f0a19016f0ac4d63b8d17a1f0da9ba07f232c"
MIMOAGENT_SPEC = ("mimoagent @ https://github.com/XiaomiMiMo/mimoagent/archive/"
                  f"{MIMOAGENT_PIN}.tar.gz")

_INSTALL_HINT = f"""\
未找到 mimoagent（QuantDinger agent 执行核）。请任选其一：

  A. 直接安装（推荐，无需 git；要求 Python 3.12.x）：
     pip install "{MIMOAGENT_SPEC}"

  B. git 方式（同样钉住 commit，禁止用分支名）：
     pip install "mimoagent @ git+https://github.com/XiaomiMiMo/mimoagent.git@{MIMOAGENT_PIN}"

  C. 源码方式（不安装包）：取同 commit 的源码后把 src/ 路径给环境变量：
     set MIMOAGENT_SRC=D:\\path\\to\\mimoagent\\src      (Windows)
     export MIMOAGENT_SRC=/path/to/mimoagent/src        (Linux/macOS)
"""


def ensure_mimoagent() -> None:
    try:
        import mimoagent  # noqa: F401
        return
    except ImportError:
        pass

    candidates: list[Path] = []
    env_src = os.getenv("MIMOAGENT_SRC", "").strip()
    if env_src:
        candidates.append(Path(env_src))
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidates.append(parent / "mimoagent" / "src")
        candidates.append(parent / "mimoagent-mimo-oss" / "src")

    for cand in candidates:
        if (cand / "mimoagent" / "__init__.py").is_file():
            sys.path.insert(0, str(cand))
            try:
                import mimoagent  # noqa: F401
                return
            except ImportError:
                sys.path.remove(str(cand))
                continue

    raise RuntimeError(_INSTALL_HINT)


ensure_mimoagent()

# ★ 第三方日志收口：mimoagent 的 `utils/log.py` 在 **import 时**
#   给 `"mimoagent"` logger 挂一个 RichHandler —— rich 的 Console 未显式指定
#   流时回落 `sys.stdout`，且该 logger `propagate=False`（记录上不到 root，
#   root 的 stderr handler 也接不住）⇒ 子 logger（environments.local /
#   tools.ripgrep 等）的 INFO 全打 stdout。实测 exp_grind 真跑 stdout 混入
#   三条「PATH 前置」INFO，管道消费方直接不可解析。
#   `app.agent.log` 的 `ensure_console_on_stderr()` 正是干这个的，但它只在自身
#   import 时扫一次已存在的 handler；mimoagent 的 handler 是**这里解析执行核
#   时才挂上的**，那次扫描永远看不到它 ⇒ 在共享引导层补一次（覆盖每一个入口，
#   不赌 import 顺序）。幂等，可安全重入。
from app.agent.log import ensure_console_on_stderr as _ensure_console_on_stderr

_ensure_console_on_stderr()
