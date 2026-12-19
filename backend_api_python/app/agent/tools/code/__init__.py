# -*- coding: utf-8 -*-
"""code —— 编码域（两条通道同居本目录）。

【通道 1：BaseTool 编码工具（本目录顶层 `bash/write/edit/glob/grep`）】
它们是 `BaseTool` 子类（`domain = "code"`），**不走** `tools/_provider.py` 的函数
扫描面（provider 只注册模块级公开函数，类不注册），而由装配层
`qd_tool_face._build_tool_registry` 经 `_discovery.discover_code_tool_classes()`
发现后，填进 `MimocodeAgentConfig.extra_tool_classes` → 内核
`MimocodeToolRegistry.from_config(..., extra_classes=)` 装配（DI）。
→ 内核不认识任何 code 工具、无全局注册表、无 bootstrap 注入；依赖方向 app → kernel。
新增编码工具 = 本目录加一个文件（文件名不以 `_` 开头），无需改内核。
`code_call.py` 虽由本目录发现，但它是跨域混合动作入口，`domain="common"` 常驻；
`_code_call_runner.py` 是其子进程 bootstrap，只经 `_runner` 调用函数工具。

【通道 2：函数工具（`code_tools.py`）】
域 = 本子目录名 `code`（`ToolProvider` 扫描 `tools/code/*.py` 的公共函数自动注册）。
python_calc / regex_test 这类纯函数工具走这里。
★ 通道 1 的模块里，**实现细节函数必须 `_` 前缀**——本目录是 provider 自发现目录，
公开函数会被注册成函数工具（`keep_tail` 之类会污染工具面）。

【支撑模块】`paths`（Windows 路径）/ `prompts`（txt 加载）仍在内核
`kernel/tools/`；`_ripgrep.py`（rg 定位）/ `_edit_cc_impl.py`（edit 的 CC 实现，
类名 EditTool 会与小写 `edit` 撞名）以 `_` 前缀放在本目录，两条扫描通道都会跳过。
"""