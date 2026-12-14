# -*- coding: utf-8 -*-
"""self_check 卡：输出格式段的自检清单（纯 prompt）。

不挂 hook；qd_config._load_system_template 在 active 时把文本追加到 system 末尾。
"""

PROMPT = """## 回答前（只查成稿，不改变任务）
- 直接回答用户当前问题；不要为了自检额外调用工具、扩大任务或改变任务类型。
- 事实/数字有来源；没取到的写「未获取」；不编造、不承诺收益。
"""


def prompt_text() -> str:
    return PROMPT