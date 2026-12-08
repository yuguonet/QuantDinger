"""run_skill 的子进程必须能**自行退出**。

子进程是一次性的，交还结果后不等任何常驻线程：
`scripts/skill_run.py` 的 `__main__` 显式 `os._exit(_rc)`，
不走可能被常驻线程拖住的解释器常规退出流程。
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL_RUN = ROOT / "app" / "agent" / "scripts" / "skill_run.py"


def test_skill_run_exits_immediately_after_output():
    """子进程交还结果后必须 os._exit，不走会被常驻线程拖住的常规退出流程。"""
    tree = ast.parse(SKILL_RUN.read_text(encoding="utf-8"))
    main_blocks = [
        n for n in tree.body
        if isinstance(n, ast.If) and "__main__" in ast.dump(n.test)
    ]
    assert main_blocks, "skill_run.py 缺少 `if __name__ == '__main__':` 块"

    body_src = "\n".join(ast.unparse(stmt) for blk in main_blocks for stmt in blk.body)
    assert "os._exit(" in body_src, (
        "skill_run.py 的 __main__ 块必须显式 os._exit()：一次性子进程"
        "走常规解释器退出会被常驻线程挂住。"
    )
