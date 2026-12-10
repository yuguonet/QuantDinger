- 何时用：全市场扫描/筛选/策略诊断等**批量流水线**任务（重活派活，不在主对话逐步取数）
- 怎么派：run_skill(name="{name}", arguments='{{"fn":"<入口>","kwargs":{{…}}}}')
- 入口：{fn_note}（默认 {default_fn}）
- 结果读法：返回体 {{ok, result(截断预览), full_path, elapsed_s}}——结论引用预览，明细看 full_path 文件，不要全量贴回对话
- **空结果 = 结论已成立**：`analyzed` 等结果清单为空时空本身就是答案——直接收尾交付（说清 pool_size / hard_reasons / missing）；至多换条件再派一次 run_skill，仍空即收尾；**不要**转为主对话逐个取数重跑
- **非空结果 = 结论已成立**：按返回体最前的 `report_guide` 落笔（证据齐不齐、字段含义、口径边界以它声明为准）；**run_skill 只调这一次**；跑完后**禁止** read_skill / search_resources / 逐只取数重验；补取**≤1 轮**：按 `report_guide` 的补充入口再派一次 run_skill（不支持的参数会明确报错，不要连试）
- 方法论原文（通常不必）：read_skill(name="{name}")

> AI生成

## 批量取数工作流（父代理要点；2026-12-10 自 qd_system 示例块下沉）
- ① 父一次写好参数文件（全部代码逗号分隔，别逐只写）→ ② 父一次进程批取数
  （`python -m app.agent.tools._runner <tool> @tmp/xxx.json`，结果落盘 stdout 只回摘要）
  → ③ 父只读摘要字段（别 cat 全文）→ ④ 需隔离上下文的维度派子代理（prompt 自包含：
  目标+代码段+输出形状）→ ⑤ 父收结论+摘要字段汇总。
- 并行：同工具不拆并行（一次传完列表）；并行只用于不同工具互不依赖取证。
- 红线：数据一律来自工具函数（禁止 shell 自算指标）；确认闸工具不可经 runner。
