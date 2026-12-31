# -*- coding: utf-8 -*-
"""能力卡（提智卡）包。

与 `domain_profiles/` 的「域卡片」区分：本包是执行核内嵌的**提智能力卡**
（ledger / anti_pattern / num_linter ...；self_check 卡已归档，2026-12-31），按 `cards/<id>/card.yaml`
动态装载，卡片只通过 `cards.runtime.Effect` 与宿主交互。

Phase A（V1 开工包）只落 4 张样板卡；Phase B/C 按失败分布再上。
"""