"""Locate static ripgrep binary (压平自 mimoagent.tools.ripgrep). the Grep tools stage into
environments that do not ship ``rg``.

Resolution order:

1. ``MIMOAGENT_RG_PATH`` — an explicit host path to an ``rg`` binary.
2. The user cache (``$MIMOAGENT_CACHE_DIR`` or the platform cache dir,
   e.g. ``%LOCALAPPDATA%/mimoagent/Cache`` on Windows) under ``ripgrep/<version>/rg``.
3. Download ``MIMOAGENT_RG_URL`` (default: the ``x86_64-unknown-linux-musl``
   tarball of the pinned ripgrep release on GitHub; a fully static build that
   runs on glibc and musl images alike) into that cache.

The download is guarded by a file lock so parallel workers do not race, and
the binary is verified with ``rg --version`` before it is handed out.

═══ QD 补丁（已并入内核代码；原 patches/mimoagent_windows.patch）═════════
【根因】上游三处只认 Linux 形态，Windows 上永远解析不到可用 rg：
  ① RG_ASSET 只绑 linux musl tarball（解压出的 `rg` 是 ELF，非 PE）；
  ② 缓存文件名硬编码 `rg`（Windows 需 `rg.exe`）；
  ③ 缺口在链路之外：Grep/Glob 的 `_ensure_rg` 第一步 `command -v rg` 走
     bash PATH，找不到就落 POSIX 暂存 `copy_to("/usr/local/bin/rg")`——
     Windows 无此目录语义。
【Windows 行为】
  - 资产换 `ripgrep-<ver>-x86_64-pc-windows-msvc.zip`，缓存文件 `rg.exe`，
    `_download` 支持 zip 解压（rglob 找 `rg.exe`）；
  - 解析顺序保持与原 qd_agent shim 等价：env → PATH(which) → 缓存 → 下载；
  - 模块导入时（仅 nt）解析 rg 并**把其所在目录前置 PATH** ⇒
    `command -v rg` 直接命中，POSIX 暂存逻辑根本不执行；
    fail-soft：rg 缺失只 warning，grep/glob 按上游口径明确报错。
  - 缓存基目录 `MIMOAGENT_CACHE_DIR` 或 `~/.cache/mimoagent-qd`（与原
    shim 基线一致，不走 platformdirs 的 LocalAppData 形态）。
【平台】非 Windows 分支与上游逐字节一致。
═══════════════════════════════════════════════════════════════════════
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

RG_VERSION = "15.1.0"
RG_ASSET = f"ripgrep-{RG_VERSION}-x86_64-unknown-linux-musl.tar.gz"
DEFAULT_RG_URL = f"https://github.com/BurntSushi/ripgrep/releases/download/{RG_VERSION}/{RG_ASSET}"
RG_PATH_ENV = "MIMOAGENT_RG_PATH"
RG_URL_ENV = "MIMOAGENT_RG_URL"

logger = logging.getLogger(__name__)

# [QD] Windows 资产：上游只绑了 linux musl tarball，Windows 换官方 msvc zip。
RG_WIN_ASSET = f"ripgrep-{RG_VERSION}-x86_64-pc-windows-msvc.zip"
DEFAULT_RG_WIN_URL = (
    f"https://github.com/BurntSushi/ripgrep/releases/download/{RG_VERSION}/{RG_WIN_ASSET}"
)


class RipgrepUnavailable(RuntimeError):
    """No usable ``rg`` binary could be resolved for staging."""


def _rg_name() -> str:
    """缓存/归档内的二进制文件名：Windows 为 rg.exe，其余与上游一致。"""
    return "rg.exe" if os.name == "nt" else "rg"


def _cache_dir() -> Path:
    if os.name == "nt":
        # [QD] 与原 qd_agent shim 基线一致（~/.cache/mimoagent-qd），不走 platformdirs
        base = os.getenv("MIMOAGENT_CACHE_DIR") or os.path.join(
            os.path.expanduser("~"), ".cache", "mimoagent-qd")
        return Path(base) / "ripgrep" / RG_VERSION
    # platformdirs 未在 requirements 声明，缺失会让 glob/grep 整体导入失败；
    # 按 XDG 惯例手写同一路径（2026-12-20 本机实证）。
    base = os.getenv("MIMOAGENT_CACHE_DIR") or str(
        Path(os.getenv("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "mimoagent")
    return Path(base) / "ripgrep" / RG_VERSION


def _is_runnable(path: Path) -> bool:
    if not path.is_file() or not os.access(path, os.X_OK):
        return False
    try:
        return subprocess.run([str(path), "--version"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _download(url: str, dest: Path) -> None:
    """Fetch the release archive and extract ``rg`` to ``dest`` (atomic rename)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        if url.endswith(".zip"):  # [QD] Windows msvc zip（上游只处理 tar.gz）
            archive = Path(tmp) / "rg.zip"
            with urllib.request.urlopen(url, timeout=120) as response, archive.open("wb") as out:
                shutil.copyfileobj(response, out)
            extracted = Path(tmp) / "extracted"
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(extracted)
        else:
            archive = Path(tmp) / "rg.tar.gz"
            with urllib.request.urlopen(url, timeout=120) as response, archive.open("wb") as out:
                shutil.copyfileobj(response, out)
            extracted = Path(tmp) / "extracted"
            with tarfile.open(archive) as tar:
                tar.extractall(extracted, filter="data")
        candidates = list(extracted.rglob(dest.name))
        if not candidates:
            raise RipgrepUnavailable(f"{url} does not contain an rg binary")
        staged = Path(tmp) / dest.name
        shutil.copy2(candidates[0], staged)
        staged.chmod(0o755)
        os.replace(staged, dest)


def resolve_host_rg(*, download: bool = True) -> Path:
    """Return a runnable ``rg`` binary on the host, downloading it if needed.

    Raises :class:`RipgrepUnavailable` with instructions when no binary can be
    obtained (offline hosts: set ``MIMOAGENT_RG_PATH``).
    """
    explicit = os.getenv(RG_PATH_ENV)
    if explicit:
        path = Path(explicit).expanduser()
        if _is_runnable(path):
            return path
        raise RipgrepUnavailable(f"{RG_PATH_ENV}={explicit} is not a runnable rg binary")

    if os.name == "nt":  # [QD] PATH 优先（与原 shim 顺序 env → which → 缓存 → 下载 等价）
        on_path = shutil.which("rg.exe") or shutil.which("rg")
        if on_path and _is_runnable(Path(on_path)):
            return Path(on_path)

    cached = _cache_dir() / _rg_name()
    if _is_runnable(cached):
        return cached
    if not download:
        raise RipgrepUnavailable(f"no cached rg at {cached}")

    url = os.getenv(RG_URL_ENV) or (DEFAULT_RG_WIN_URL if os.name == "nt" else DEFAULT_RG_URL)
    asset = RG_WIN_ASSET if os.name == "nt" else RG_ASSET
    lock_path = cached.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock:
        _lock(lock)
        try:
            if not _is_runnable(cached):
                try:
                    _download(url, cached)
                except (OSError, tarfile.TarError, zipfile.BadZipFile) as e:
                    raise RipgrepUnavailable(
                        f"could not download ripgrep from {url}: {e}. Set {RG_PATH_ENV} to a local static rg "
                        f"binary, or {RG_URL_ENV} to a mirror of {asset}."
                    ) from e
        finally:
            _unlock(lock)
    if not _is_runnable(cached):
        raise RipgrepUnavailable(f"downloaded rg at {cached} is not runnable on this host")
    return cached


# ── [QD] 模块导入时把 rg 目录前置 PATH（仅 Windows）──────────────────────
# 使 Grep/Glob 的 `_ensure_rg` 第一步 `command -v rg` 即命中，其 POSIX 暂存
# `copy_to("/usr/local/bin/rg")` 分支不会执行。fail-soft：失败只 warning。
def _preflight_rg() -> None:
    try:
        rg = resolve_host_rg()
    except Exception as e:
        logger.warning(
            "[mimoagent-qd] 未找到可用 rg.exe（grep/glob 将按上游口径报错）：%s。"
            "请放置 rg.exe 到 PATH 或设置 %s。", e, RG_PATH_ENV)
        return
    rg_dir = os.path.dirname(os.path.abspath(str(rg)))
    path_env = os.environ.get("PATH", "")
    if rg_dir not in path_env.split(os.pathsep):
        os.environ["PATH"] = rg_dir + os.pathsep + path_env
    logger.info("[mimoagent-qd] ripgrep 已就绪并前置 PATH：%s", rg)


if os.name == "nt":
    _preflight_rg()


def _lock(handle) -> None:
    try:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX)
    except ImportError:  # non-POSIX: best effort, no lock
        pass


def _unlock(handle) -> None:
    try:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_UN)
    except ImportError:
        pass
