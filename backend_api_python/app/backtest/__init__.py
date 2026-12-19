# -*- coding: utf-8 -*-
"""backtest —— 全市场回测脚本包（2026-12-19 补包声明）。

`backtest_all_cnstock.py` 是**可独立运行的全 A 股多策略回测脚本**，此前目录
没有 `__init__.py`，只能靠 PEP 420 命名空间包 import，且脚本 docstring 自称
`app.services.backtest_all_cnstock`（该模块不存在）——按文档执行必然
ModuleNotFoundError。

包声明后稳定入口：
  · import：`from app.backtest.backtest_all_cnstock import backtest_all`
  · CLI   ：`python -m app.backtest.backtest_all_cnstock --indicator-id 1`

注：该脚本不在 agent 目录内（约束第 14 条），本包仅为修复可执行入口；
修改脚本本身前先确认归属方。
"""