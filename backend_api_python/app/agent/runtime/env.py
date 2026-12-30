"""Environment implementations for mimoagent."""

import copy

from ..kernel.protocols import Environment


from ..kernel.env import TransportError  # 契约类型留在内核，此处仅导入


def get_environment(config: dict, *, default_type: str = "") -> Environment:
    """构造本地执行环境（本项目唯一后端）。

    不再按 ``environment_class`` 字符串 + importlib 映射分发——那是上游为
    local/k8s/docker 等多后端预留的通用机制，本项目（含 docker 化后"容器内
    local"）没有第二种后端，属多余抽象。OS/shell/Git-Bash 差异由
    ``LocalEnvironment`` 内部自动检测，无需外部选择。

    ``default_type`` 仅为调用方签名兼容保留（不再参与分发）。
    """
    cfg = copy.deepcopy(config or {})
    cfg.pop("environment_class", None)   # 兼容可能带该键的旧配置，忽略之
    env = LocalEnvironment(**cfg)
    env.start()
    return env


import datetime
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from typing import Any

# ══ QD 补丁（已并入内核代码；原 patches/mimoagent_windows.patch）══════════
# 【根因】上游 execute 用 subprocess.run(shell=True)，Windows 上恒走 cmd.exe，
# 而工具发的命令是 POSIX 形态（`[ -f ]` / `[ -r x ] && echo OK` / `find|sort` /
# `shopt -s globstar`）——cmd.exe 不是"命令找不到"，是**语法层不认**
# （实测 `cmd /c "if [ -f x ]"` → 「此时不应有 -f」），单行同样会挂。
# ⇒ 统一把执行通道路由到 Git Bash（写临时 .sh 执行），mimo 原版
# read/edit/grep/glob/write/bash 全部原样可用，无需替代实现。
#
# 【三件关键处理】
#  1. 路径 token 转正斜杠（只转盘符/UNC 开头的 token，不碰正则里的 \\d、\\1）
#     + MSYS_NO_PATHCONV=1：防 bash 把 `C:\Users` 的 `\U` 当转义吃掉（方案 A
#     `bash -c` 即因此被否）。
#  2. LANG=C.UTF-8 / PYTHONIOENCODING=utf-8：zh-CN(GBK) 环境子进程按旧代码页
#     输出会乱码（实测目录列表 `?????ļ???`）——官方 shell.ts 的 chcp 65001 等价物。
#  3. copy_to 同走 bash 通道：POSIX 目标路径（edit 投递的 /tmp/mimo_edit_*）
#     经 shutil 会落到"当前盘 \tmp"，与 bash 的 MSYS /tmp 不是一处 ⇒ awk
#     getline 打不开（MIMO_EDIT:AWKFAIL:6）。经 bash mkdir+cp 后语义一致。
#
# 【前置依赖】Git for Windows 的 usr\bin 前置进程 PATH（POSIX 工具可达）；
# 找不到 bash.exe 则回退原 cmd.exe 路径（fail-soft，不引入新崩溃）。
# 【解释器注入】顺带把 venv Scripts（sys.executable 所在目录）移到 PATH 最前，
# 并幂等补齐 python3.exe 别名 —— 后端进程 PATH 常无真 python3，bash 会命中
# WindowsApps 的 Store 占位 stub（rc=49 零输出，llm_inputs.log 实证）。
# 【平台】所有分支仅 os.name == "nt" 生效，Linux/macOS 与上游逐字节一致。
# ════════════════════════════════════════════════════════════════════════

logger = logging.getLogger(__name__)


@dataclass
class LocalEnvironmentConfig:
    cwd: str = ""
    env: dict[str, str] = field(default_factory=dict)
    timeout: int = 30


# ── [QD] Windows：Git 工具链定位与 PATH 前置 ──────────────────────────────
def _locate_git_bin_dirs() -> list:
    """定位 Git for Windows 的 POSIX 工具目录（usr/bin + bin），按存在性返回。"""
    candidates = []
    _bash = shutil.which("bash")
    if _bash:
        _bdir = os.path.dirname(os.path.abspath(_bash))
        candidates.append(_bdir)                              # …\Git\bin
        candidates.append(os.path.join(os.path.dirname(_bdir), "usr", "bin"))
    prog = os.environ.get("ProgramFiles", r"C:\Program Files")
    prog86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    for base in (prog, prog86, r"C:\msys64", r"C:\scoop\apps\git\current"):
        candidates.append(os.path.join(base, "Git", "usr", "bin"))
        candidates.append(os.path.join(base, "Git", "bin"))
        candidates.append(os.path.join(base, "usr", "bin"))
        candidates.append(os.path.join(base, "bin"))
    seen = set()
    out = []
    for d in candidates:
        d = os.path.normpath(d)
        if d in seen:
            continue
        seen.add(d)
        if os.path.isdir(d) and os.path.exists(os.path.join(d, "cat.exe")):
            out.append(d)
    return out


def _find_git_bash_exe() -> str:
    """定位 Git for Windows 的 bash.exe（POSIX 执行后端）。"""
    candidates = []
    for d in _locate_git_bin_dirs():
        parent = os.path.dirname(d)
        candidates.append(os.path.join(d, "bash.exe"))
        candidates.append(os.path.join(parent, "bin", "bash.exe"))
        candidates.append(os.path.join(parent, "bash.exe"))
    for c in candidates:
        if os.path.isfile(c):
            return c
    return ""


def _front_python_interpreter() -> str:
    """[QD] 把真解释器目录（venv Scripts）移到 PATH 最前，返回该目录。

    - python.exe 以 sys.executable 为准，必然真实可用；
    - python3.exe 缺失时幂等复制 python.exe（同目录副本可正常解析
      pyvenv.cfg 进入 venv，已实测 import venv 包无误）。
    动机：后端进程 PATH 常无真 python3，bash 搜索会落到 WindowsApps 的
    Store 占位 stub（AppInstallerPythonRedirector，rc=49 零输出，
    llm_inputs.log 实证），且该别名 os.path.islink=False 无法可靠识别
    ⇒ 不做探测，直接用"已知真解释器前置"消除竞态。
    """
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    py, py3 = os.path.join(exe_dir, "python.exe"), os.path.join(exe_dir, "python3.exe")
    if os.path.isfile(py) and not os.path.isfile(py3):
        try:
            shutil.copyfile(py, py3)
            logger.info("[mimoagent-qd] 已补齐 python3.exe 别名：%s", py3)
        except OSError as e:
            logger.warning("[mimoagent-qd] 补齐 python3.exe 别名失败（%s）；"
                           "bash 内 `python3` 可能命中原系统 stub。", e)
    if not os.path.isfile(py):
        logger.warning("[mimoagent-qd] sys.executable 不可用：%s", sys.executable)
        return ""
    # 无论是否已在 PATH，都移到最前（已在 PATH 但排在 WindowsApps 之后同样致命）
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep)
             if p and os.path.normpath(p).lower() != os.path.normpath(exe_dir).lower()]
    os.environ["PATH"] = os.pathsep.join([exe_dir] + parts)
    logger.info("[mimoagent-qd] 真解释器目录已前置 PATH：%s", exe_dir)
    return exe_dir


# 路径 token 转正斜杠：判据是"以盘符 `C:` 或 UNC `\\` 开头"⇒ 必是路径；
# 正则里的 `\d`、`\1`、`[a\-z]` 等转义序列不以盘符开头，不受影响。
_WIN_PATH_TOKEN = re.compile(
    r"""(?:"(?:[A-Za-z]:|\\\\)[^"]*"|'(?:[A-Za-z]:|\\\\)[^']*'"""
    r"""|(?:[A-Za-z]:|\\\\)[^'"\s;|&<>()]*)"""
)


def _win_paths_to_posix(cmd: str) -> str:
    """把命令里的 Windows 路径 token（盘符 / UNC 开头）内反斜杠转正斜杠。"""
    return _WIN_PATH_TOKEN.sub(lambda m: m.group(0).replace("\\", "/"), cmd)


_GIT_BASH = ""
_POSIX_ENV_READY = False
_POSIX_ENV_LOCK = threading.Lock()


def _ensure_posix_env() -> str:
    """[QD] Windows POSIX 执行环境**惰性**初始化（幂等；返回 bash.exe 路径）。

    原实现放在模块导入期：`import env` 即改进程 PATH、必要时在解释器目录写
    python3.exe、`which("bash")` —— 导入副作用不可控、测试与 CLI 都被牵连
    （P2-13，2026-12-20）。现收敛到 `LocalEnvironment.start()` 与首次执行。
    """
    global _GIT_BASH, _POSIX_ENV_READY
    with _POSIX_ENV_LOCK:
        if _POSIX_ENV_READY:
            return _GIT_BASH
        if os.name != "nt":
            _POSIX_ENV_READY = True
            return _GIT_BASH
        # Git POSIX 工具链前置进程 PATH（cat/[.exe 等；含 rg 目录由 ripgrep 补丁负责）
        _git_dirs = [d for d in _locate_git_bin_dirs()
                     if d not in os.environ.get("PATH", "").split(os.pathsep)]
        if _git_dirs:
            os.environ["PATH"] = os.pathsep.join(
                _git_dirs + [os.environ.get("PATH", "")])
            logger.info("[mimoagent-qd] Git POSIX 工具链已前置 PATH：%s",
                        os.pathsep.join(_git_dirs))
        else:
            logger.warning(
                "[mimoagent-qd] 未找到 Git for Windows 的 POSIX 工具链（cat.exe）；"
                "Windows 上 POSIX 命令可能失败。请安装 Git for Windows。")
        # 真解释器目录移到最前（必须在 Git 前置之后执行，否则被 Git dirs 顶掉）
        _front_python_interpreter()
        _GIT_BASH = _find_git_bash_exe()
        if not _GIT_BASH:
            logger.warning(
                "[mimoagent-qd] 未找到 bash.exe；execute 将回退 cmd.exe（POSIX 命令会失败）。")
        _POSIX_ENV_READY = True
        return _GIT_BASH


class LocalEnvironment:
    def __init__(self, *, config_class: type = LocalEnvironmentConfig, **kwargs):
        """This class executes bash commands directly on the local machine."""
        self.config = config_class(**kwargs)

    def start(self):
        """[QD] 惰性初始化 Windows POSIX 环境（原在模块导入期，P2-13）。"""
        _ensure_posix_env()

    # ── [QD] 超时回收整棵进程树（2026-12-24）────────────────────────────
    def _communicate_bounded(self, proc, timeout: int) -> dict:
        """按 timeout 收输出；超时则**杀掉整棵进程树**并返回部分输出 + rc=124。

        【根因】旧实现 `subprocess.run(..., timeout)` 只 kill 直接子进程
        （Windows 上是 bash.exe），Git Bash 里起的 python/node 孙进程会被"托孤"
        继续跑——实测「写段跑马灯并运行」：工具已按 timeout 返回，跑马灯仍在后台
        滚动，用户看到"代码一直在运行、没有退出"（2026-12-24 CLI 实证）。
        只有拿到 pid 才能 taskkill /T（Windows）或 killpg（POSIX），故改用 Popen。
        """
        try:
            out, _ = proc.communicate(timeout=int(timeout))
            return {"output": out or "", "returncode": proc.returncode}
        except subprocess.TimeoutExpired:
            self._kill_process_tree(proc.pid)
            try:
                out, _ = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, _ = proc.communicate()
            tail = (out or "").rstrip()
            msg = "Command timed out; process tree killed."
            return {"output": f"{tail}\n{msg}" if tail else msg, "returncode": 124}

    @staticmethod
    def _kill_process_tree(pid: int) -> None:
        """回收进程树：Windows 用 taskkill /T，POSIX 用 killpg；失败不改变超时语义。"""
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10)
            else:
                import signal
                os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:  # noqa: BLE001 —— 回收失败不应把超时变成异常
            try:
                os.kill(pid, 9)
            except OSError:
                pass

    # ── [QD] POSIX 执行后端：命令写临时 .sh 交 Git Bash ──────────────────
    def _run_via_gitbash(self, command: str, cwd: str, timeout: int) -> dict:
        path = ""
        try:
            script = _win_paths_to_posix(command)
            fd, path = tempfile.mkstemp(suffix=".sh", prefix="qd_bash_")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(script if script.endswith("\n") else script + "\n")
            env = dict(os.environ)
            env.update(getattr(self.config, "env", None) or {})
            env["LANG"] = "C.UTF-8"
            env["PYTHONIOENCODING"] = "utf-8"
            env["MSYS_NO_PATHCONV"] = "1"
            proc = subprocess.Popen(
                [_GIT_BASH, path], cwd=cwd, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            )
            return self._communicate_bounded(proc, timeout)
        except OSError:
            # fail-soft：Git Bash 起不来就退回 cmd.exe，不引入新崩溃
            return self._run_via_comspec(command, cwd, timeout)
        finally:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    def _run_via_comspec(self, command: str, cwd: str, timeout: int) -> dict:
        """上游原版 shell=True 路径（cmd.exe / POSIX sh），保持逐字节一致。"""
        proc = subprocess.Popen(
            command,
            shell=True,
            text=True,
            cwd=cwd,
            env=os.environ | self.config.env,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            # POSIX 下单独进程组，超时才能 killpg 回收孙进程（Windows 走 taskkill /T）
            start_new_session=(os.name != "nt"),
        )
        return self._communicate_bounded(proc, timeout)

    def execute(self, command: str, cwd: str = "", timeout: int = None):
        """Execute a command in the local environment and return the result as a dict."""
        if timeout is None:
            timeout = self.config.timeout
        cwd = cwd or self.config.cwd or os.getcwd()
        bash = _ensure_posix_env() if os.name == "nt" else ""
        if bash:
            return self._run_via_gitbash(command, cwd, timeout)
        return self._run_via_comspec(command, cwd, timeout)

    def execute_detached(self, command: str, cwd: str = "", timeout: int = None, **_ignored) -> dict[str, Any]:
        """No transport to detach from locally: a plain execute."""
        return self.execute(command, cwd=cwd, timeout=timeout)

    def copy_to(self, src_path: str, dest_path: str, *, timeout: int = 300, max_retries: int = 10) -> None:
        """Copy a file or directory into the "environment" (plain local copy)."""
        # [QD] POSIX 目标路径必须与 execute 同走 bash 通道（/tmp 语义一致性）
        if os.name == "nt" and _ensure_posix_env() and str(dest_path).startswith("/"):
            import shlex as _shlex

            src = str(src_path)
            # src 通常是 Windows 绝对路径（bash 认盘符形态）；不存在时
            # 下方 cp 自然失败并被包装为 OSError，无需预检。
            q_src, q_dst = _shlex.quote(src), _shlex.quote(str(dest_path))
            # 目录走"合并式"拷贝（对齐 shutil.copytree(dirs_exist_ok=True)），
            # 文件走 cp -f。edit 工具 ship 的是整个 local_dir（目录）。
            if os.path.isdir(src):
                cmd = "mkdir -p %s && cp -Rf %s/. %s/" % (q_dst, q_src, q_dst)
            else:
                parent = str(dest_path).rsplit("/", 1)[0] or "/"
                cmd = "mkdir -p %s && cp -f %s %s" % (
                    _shlex.quote(parent), q_src, q_dst)
            r = self._run_via_gitbash(
                cmd, cwd=self.config.cwd or os.getcwd(), timeout=timeout)
            if r.get("returncode") == 0:
                return
            raise OSError(f"copy_to 经 bash 失败：{r.get('output', '')[:300]}")
        src_path = os.path.abspath(src_path)
        if not os.path.exists(src_path):
            raise FileNotFoundError(f"source not found: {src_path}")
        dest_dir = os.path.dirname(dest_path)
        if dest_dir:
            os.makedirs(dest_dir, exist_ok=True)
        if os.path.isdir(src_path):
            shutil.copytree(src_path, dest_path, dirs_exist_ok=True)
        else:
            shutil.copy(src_path, dest_path)

    def get_template_vars(self) -> dict[str, Any]:
        # `today` 注入模板：让模型无需自查日历即可知道当前日期；交易日/数据日
        # 仍由域工具内部归一（app.utils.trading_calendar.current_data_day）。
        return asdict(self.config) | platform.uname()._asdict() | os.environ | {
            "today": datetime.date.today().isoformat(),
        }
