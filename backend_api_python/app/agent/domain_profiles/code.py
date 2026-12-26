# -*- coding: utf-8 -*-
"""code 域卡片（2026-12-18；方案 B1-3：编码域补「三处同名对齐」的第一处）。

【为什么需要这张卡】`tools/code/` 的 BaseTool 工具（bash/write/edit/glob/grep）
此前只靠 `plan/tool_groups` 的 `coding` 组特判参与组开关与工具地图——域表里没有
code 域，于是「域级 `QD_TOOL_CONNECT` / 预选域兜底 / 组描述派生」三条通道都绕开
它，且 qd_tool_face 要维护第二份名字表。补卡后：
  · 域知识 = `tools/code/` 目录 + 本卡（与 finance 同构）；
  · 组展开走 `DATA_DOMAIN_TOOLS["code"]`（装配层按类 `.domain` 补入，见
    `plan/__init__._assemble_domain_tables`）；
  · 组描述由 `tools/code/__init__` docstring 派生（`DOMAIN_LABELS["code"]`）。

【为什么没有 subject / resolver】code 域不做标的实体解析（无标的/时间口径），
固定段 subject/time 一律 `None` = 不挂载；因此也不需要
`resolvers/domain_resolvers/code`——「三处同名对齐」只对**产实体**的域成立。
"""
from . import DomainProfile

PROFILE = DomainProfile(
    name="code",
    policy={
        # 域路由声明（domain_router 读）：语义样例 + 强信号正则。
        # 路由是"这条消息涉及哪些域"的唯一事实源（多标签），plan 不再自报领域。
        "routing_examples": (
            "检查这个 Python 文件有什么缺陷",
            "帮我重构这段函数",
            "这段代码为什么报错",
            "跑一下单元测试",
            "给这个接口加参数校验",
            "读一下这个脚本并总结逻辑",
            "修复这个模块的类型错误",
        ),
        "routing_patterns": (
            r"\.(py|ipynb|js|ts|tsx|vue|java|go|rs|cpp|c|h|sql|sh)\b",
            r"(traceback|报错|异常栈|编译错误|单元测试|重构|函数|脚本)",
        ),
        # 交付核对是"结构化交付物词面比对"，代码审查交付是自由文本清单，
        # 词面核对天然误判（实测「严重等级」vs 表头「等级」被判未覆盖 ⇒
        # 多花 2 轮回炉）。本域只记录不驱动续跑/回炉；他域默认开启。
        "delivery_check": False,
        # 证据审查（qd_grounding._review_domain 读本键）：审查协议是"结论 vs 本轮
        # 工具语料"，代码/方法论交付没有可核验证据链（实测"写个去重函数"被必判
        # hold ⇒ 白花 1 次 LLM 且原答复不交付）⇒ 本域显式声明不审。
        # 未声明的域不审（qd_grounding 2026-12-24 裁定：仅显式声明 evidence_review 的域审）。
        "evidence_review": False,
    },
)