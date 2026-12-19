# -*- coding: utf-8 -*-
"""domain_packs —— 域插件的**组合根**包（2026-12-19 补包声明）。

【为什么现在补 `__init__.py`】
冻结前本目录是 PEP 420 命名空间包（无 `__init__.py`），导致：
  · `plan/tool_plan.py` 的 `from ..domain_packs import wiring` 被" dangling
    relative import"扫描判为指向不存在模块（`test_v9_preselect_pipeline`
    实报 3 处）——事实上运行期能 import，但静态口径与运行口径不一致，属于
    "看起来合法/实际靠解释器兜"的隐式约定；
  · IDE/类型检查/打包工具按普通包处理时解析失败。
补包声明后 `app.agent.domain_packs` 成为常规包，子目录（如 `finance/`）仍按
命名空间子包加载，`wiring._base_package()` 与 `importlib` 寻址不变。

【本包职责】
  · `wiring.py`   绑定表（PACK_BINDINGS）：域 → 块/工具/扫描面的唯一装配面；
  · `host.py`     宿主适配（框架侧只经绑定表调用，不直接 import 具体域）；
  · `pack_lint.py` 卡片/绑定完整性检查。
具体域（当前 `finance/`）是拔插单元，换域/加域 = 加目录 + 绑定表登记，
框架层零域名硬编码（约束 #2/#5）。
"""