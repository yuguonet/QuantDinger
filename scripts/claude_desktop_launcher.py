"""Claude Desktop 桌面图标一键启动器（pythonw 无窗口运行）。

点击桌面图标时：
1. 探测本地模型映射代理（127.0.0.1:15723）是否健康；
2. 不在则分离式启动代理并等待就绪；
3. 通过 MSIX AppsFolder 启动官方 Claude 桌面应用。

设计点：
- 代理与桌面应用都脱离本进程，启动器自身随即退出，不留常驻窗口。
- 探测用 /health 而非端口占用，避免「端口在监听但代理假死」被误判为已就绪。
- 日志落 tmp/，是无窗口运行下唯一的排障入口。

易错点：
- pythonw 无 stdout/stderr，异常只能靠 _log 落盘，不要依赖 print。
- DETACHED_PROCESS 保证父进程（启动器）退出后代理不被连带结束。
"""
from __future__ import annotations

import os
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path

_ROOT = Path(r"D:\QuantDinger")
_PYTHONW = _ROOT / ".venv" / "Scripts" / "pythonw.exe"
_GATEWAY = _ROOT / "scripts" / "claude_desktop_gateway.py"
_LOG = _ROOT / "tmp" / "claude_launcher.log"
_PORT = int(os.environ.get("QD_CLAUDE_GATEWAY_PORT", "15723"))
_HEALTH = f"http://127.0.0.1:{_PORT}/health"
_AUMID = "Claude_pzs8sxrjxfjjc!Claude"


def _log(msg: str) -> None:
    try:
        _LOG.parent.mkdir(parents=True, exist_ok=True)
        with _LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except OSError:
        pass


def _gateway_alive() -> bool:
    try:
        with urllib.request.urlopen(_HEALTH, timeout=3) as resp:
            return resp.status == 200 and b'"ok"' in resp.read()
    except Exception:
        return False


def main() -> None:
    _log("launcher invoked")
    if _gateway_alive():
        _log("gateway already alive")
    else:
        _log("starting gateway (detached, pythonw)")
        subprocess.Popen(
            [str(_PYTHONW), str(_GATEWAY)],
            cwd=str(_ROOT),
            creationflags=subprocess.DETACHED_PROCESS,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(20):
            time.sleep(0.5)
            if _gateway_alive():
                _log("gateway ready")
                break
        else:
            _log("gateway NOT ready after 10s")

    _log("launching desktop app via AppsFolder")
    subprocess.Popen(
        ["explorer.exe", f"shell:AppsFolder\\{_AUMID}"],
        cwd=str(_ROOT),
        creationflags=subprocess.DETACHED_PROCESS,
    )
    _log("done")


if __name__ == "__main__":
    main()
