# -*- coding: utf-8 -*-
r"""A股域 Profile 卡片 —— 抽取契约 + 实体解析的领域专属实现（拔插单元，2026-12-09）。

框架层只读本卡片接口，不出现金融词。换域 = 复制 `_template.py` 改名填空，
框架零改。本卡片内容 = 原 `chain/claims.py` / `chain/claim_extract_llm.py` /
`resolvers/stock.py` 硬编码**逐字搬入**（I4：抽取/解析结果不变）。

【段归属速查】
  subject   标的猜测：代码/指数别名/板块（原 claims._CODE_RE/_INDEX_ALIAS/_SECTOR_RE
            与 claim_extract_llm._CODE_ANY 合一——两处正则仅 lookaround 写法不同，
            统一后取 `(?<!\d)(\d{6})(?!\d)`，见设计 §3.3「code_re 替代 _CODE_ANY」）
  time      时间口径：term_map（LLM 通道自然周期词）+ horizon_rules/explicit_horizon
            （规则通道 guess_horizon 两遍扫描）+ bucket（对象引用）
  direction 方向轴词（LLM 通道极性校验 + _looks_directional）
  level     点位 kind 词（LLM 通道 level.kind 白名单，key 与 subject.kind 同名）
  exclude   域禁用词（条件句/仓位动作——LLM 通道丢弃判据）
  prompts   LLM 抽取的金融领域强化段（通用骨架在框架，append 拼接，不做整体替换）
  policy    域策略（horizon_default；原 DOMAIN_POLICY.horizon_default）
  resolver_profile  实体解析词表（原 resolvers/stock.py 三张表，单向注入）
  patterns  规则通道的领域模式段（原 claims.py 闸门/抽取正则，逐字搬入）
  domain_keywords  路由/归属词（原 claims._DOMAIN_KEYWORDS 的 finance 行；
            per-claim 归属与词面计分的唯一域内容源）

【留在框架层的两类（有意不搬，勿"补全"）】
  · **契约区**（claims.py）：结论表格式解析（T+N 表格/方向标签/把握括注/
    P(T+N涨)= 标定格式）；
  · **语言层通用**（claims.py / claim_extract_llm.py）：置信度词（高度确信/
    可能/或许…——换域复用，不进卡片，避免每个域重复搬一份）、相对日期词
    （明天/后天）与日期格式正则。

【组合分工】卡片只放**自由文本领域词表**（NLP 词汇）；**结论表契约**
（T+N 表格单元格词 看多/中性/未知…、把握括注格式、P(T+N涨)= 标定格式）是
claims 契约区（I1 豁免），留在 `chain/claims.py`，不进卡片——契约是给代码的
机器校验，词表是给自由文本的领域识别，两者别混。

【易错处】
  · `patterns.level`（规则通道正则，含「不跌破」）与 `level` 段（LLM 通道
    kind 白名单，无「不跌破」）**词集不同**——两通道历史口径如此，勿"顺手统一"。
  · `horizon_rules` 与 `term_map` 是**两套**自然周期词（规则通道 vs LLM 通道），
    同词不同档（如「中期」规则通道→1M 档、LLM 通道→T+5），不可合并。
  · horizon_ok 引用 `chain/label_spec.HORIZON_OK`（唯一真源派生），禁止复制字面量。
"""
from ..chain import label_spec as _label_spec      # schema 契约真源（plugin→core，I1 豁免）
from . import DomainProfile, SubjectProfile, TimeProfile   # 段类型从注册表导入，勿本地重定义
from . import _time_hooks                          # 框架通用时间工具（非领域词）
from ..resolvers.domain_resolvers.stock import StockResolver   # 直接类引用

PROFILE = DomainProfile(
    name="finance",
    # ── 固定段 ──────────────────────────────────────────────
    subject=SubjectProfile(
        kind="stock",
        code_pattern=r"(?<!\d)(\d{6})(?!\d)",
        resolver=StockResolver,
        index_alias=(                     # guess_subject 指数别名（先命中先赢，顺序即优先级）
            ("上证", "000001.SH"), ("沪指", "000001.SH"), ("大盘", "000001.SH"),
            ("上证指数", "000001.SH"), ("沪深300", "000300.SH"), ("创业板", "399006.SZ"),
            ("深证", "399001.SZ"), ("深成指", "399001.SZ"), ("科创50", "000688.SH"),
            ("北证50", "899050.BJ"),
        ),
        sector_pattern=r"([\u4e00-\u9fa5A-Za-z0-9]{2,8})\s*(?:板块|概念|题材)",
    ),
    time=TimeProfile(
        horizon_model="trading_days",
        horizon_ok=_label_spec.HORIZON_OK,          # 引用唯一真源派生常量，不复制字面量
        bucket=_time_hooks.trading_day_bucket,      # 对象引用，非字符串
        calendar="cn_stock",
        term_map=(                                  # LLM 通道 inferred 映射（原 _TERM_HZ）
            (("短期", "短线", "今日", "今天", "明日", "明天", "次日", "日内", "盘口"), "T+1"),
            (("中期", "中线", "本周", "一周", "3日", "三个交易日", "数日"), "T+5"),
            (("长期", "中长线", "长线", "一个月", "月度", "月内"), "T+10"),
        ),
        horizon_rules=(                             # 规则通道 guess_horizon（原 _HORIZON_RULES）
            (r"(明日|明天|次日|下一个交易日|T\+?1|短线|短期)", "T+1"),
            (r"(T\+?3|三天|3天|本周|本周内|3\s*个?\s*交易日)", "T+3"),
            (r"(T\+?5|一周|5天|下周|5\s*个?\s*交易日|周内)", "T+5"),
            (r"(两周|半个月|10\s*个?\s*交易日|2周)", "2W"),
            (r"(一个月|1个月|月内|中期|1M)", "1M"),
        ),
        explicit_horizon=r"T\+?\d|\d+\s*个?\s*交易日|[0-9一二三四五六七八九十两半]+\s*(?:天|周|个月|月)",
    ),
    # ── 开放段（空 = 不挂载）──────────────────────────────────
    direction={"default": (
        ("走强", "转强", "偏多", "看多", "看涨", "上攻", "修复", "强势",
         "向上", "回升", "没坏", "没有坏", "未走坏", "没走坏", "完好",
         "良性", "健康", "有支撑", "守住"),
        ("走弱", "转弱", "偏空", "看空", "看跌", "下探", "破位", "空头",
         "弱势", "向下", "回踩", "承压", "失守"),
    )},
    level={"stock": ("目标价", "目标位", "支撑", "支撑位", "压力", "压力位",
                     "止损", "止损位", "跌破", "跌穿", "站稳", "突破", "站上")},
    exclude={
        "advice": r"加仓|减仓|仓位|持有|买入|卖出|止损|分批|观望|不建议|不要买|不宜",
        "conditional": r"若|如果|一旦|假如|倘若|除非",
    },
    prompts={
        # 金融领域强化段（原 _PROMPT 的域专属部分；拼接 = 通用骨架 + 本段 append）
        "extract": """【金融领域补充】
2b. direction 的周期按自然周期词映射（原文没写 T+N 时用）：
    短期/短线/今日/明天/次日/日内 → T+1
    中期/中线/本周/一周内/数日 → T+5
    长期/中长线/月内 → T+10
   同一只票不同周期可给不同方向（如「中期结构没有坏、短期在走弱」
   = T+5 bullish + T+1 bearish 两条）。
3b. dir 的词义：bullish = 看多/看涨/偏多/走强/修复/强势；bearish = 看空/看跌/偏空/走弱/破位。
4b. 下列三类**不是**方向预测，不要输出 direction：
   - 条件句：「若/如果/一旦…就/则…」（条件未成立不算预测）
   - 纯仓位动作：只说买卖/持仓动作而不含趋势描述（如「仓位不动」「分批减仓」）
   - 中性表述：「震荡/横盘/无共振/反弹≠反转/方向中性/多空不明」
   注意：**含趋势或结构描述的句子，即使写在建议语境里也要输出方向**。
   如「中期结构没有坏，短期在走弱」→ 必须输出 T+5 bullish 与 T+1 bearish 两条。
5b. level 的 kind 只能取：目标价/目标位/支撑/支撑位/压力/压力位/止损/止损位/跌破/跌穿/站稳/突破/站上。
6. 不要输出涨跌幅、资金净占比、筹码比例、区间位置等任何幅度类数字。
7. p 是「把握度」：仅当原文明确写了「(把握XX%)」或「P(T+N涨)=0.xx」时才填
   （把握度给 0~100 的整数），否则一律 null。严禁自己估计或编造。

示例一（持仓建议文里夹着方向描述 → 要抽，code 填该票代码）：
原文：「结论：可以留，但不宜长期等待。中期结构没有坏，今天是缩量回踩，短期在走弱。」
输出：{"claims":[{"type":"direction","code":"300236","horizon":"T+5","dir":"bullish","p":null,"quote":"中期结构没有坏"},{"type":"direction","code":"300236","horizon":"T+1","dir":"bearish","p":null,"quote":"短期在走弱"}]}

示例二（条件句 + 仓位动作 → 一条都不抽）：
原文：「若跌破 14.44，则空头延续，明确不要加仓。已持仓者：仓位不动，以 14.44 作为止损参考位。」
输出：{"claims":[]}""",
    },
    policy={
        "horizon_default": "T+3",
        # A9（2026-12-19 域策略下沉）：证据审查适用性由卡片声明，框架不再写域名
        # （qd_grounding._review_domain 读本键；未声明域 2026-12-24 起不审）。
        "evidence_review": True,
        # 技能匹配域闸门（qd_service._skill_gate_re 读本键）：声明后本卡
        # domain_keywords 参与"范围/意图加分只在域语境下生效"的并集词表。
        "skill_gate": True,
        # B2（2026-12-26 域策略下沉）：追问补码放行（qd_service._followup_allows_code
        # 读本键）——仅声明的域允许"带标的的追问"补上一轮标的码。
        "followup_code_patch": True,
        # B2：技能匹配范围/意图信号（qd_service._skill_signals 跨卡聚合读本键；
        # 框架只做通用合并，不写领域词）。
        "skill_scope_terms": {
            "single": ("单只", "个股", "目标股票"),
            "screen": ("全市场", "筛选"),
        },
        "skill_intent_rules": (
            (r"分析|诊断|研判|怎么样|怎么看|能不能买|走势", r"分析|诊断|研判", 1),
            (r"查询|查一下|查查|多少|现价|最新价|行情|报价|多少钱", r"查询|行情|最新|涨跌幅", 1),
            (r"策略|不出信号|为什么不出|卡在哪|参数|调参", r"策略|调试", 1),
        ),
        # 域路由声明（domain_router 读）：语义样例 + 强信号正则。
        # A 股代码形态也在此（与 subject.code_pattern 同域，但不复用它——
        # 路由是"消息级"判定，subject 是"实体抽取"契约，两者生命周期不同）。
        "routing_examples": (
            "分析一下贵州茅台明天怎么走",
            "这只股票的资金流怎么样",
            "帮我看看最新财报",
            "今天大盘涨停家数",
            "这个策略回测收益如何",
            "我的持仓要不要止损",
            "北向资金今天流入多少",
        ),
        "routing_patterns": (
            r"\b[036]\d{5}\b",
            r"(涨停|跌停|均线|K线|资金流|龙虎榜|财报|估值|市盈率|市净率|"
            r"回撤|仓位|换手率|北向资金|主力|板块|大盘|个股|选股|止损|止盈|持仓)",
        ),
    },
    resolver_profile={                      # 单向注入 StockResolver（原 stock.py 三表逐字）
        "separators": r"[和、，,\s]+",
        "verbs": r"分析|看看|查一下|怎么样|什么股|股票|推荐|选|买|卖|对比|比较",
        "fillers": (r"^(?:请问|帮我|麻烦|给我|我想|我要|看一下|看下|一下|看看|瞧瞧|请|来|再)+"
                    r"|(?:多少钱|现价|现在|如今|今日|今天|最近|走势|行情|价格|报价|涨跌|涨了|跌了"
                    r"|技术面|基本面|资金面|消息面|筹码面|财报|业绩|怎么样|如何"
                    r"|的|了|呢|吗|吧|啊|呀|哦|哈)+$"),
    },
    # ★ domain_tools 有意留空（实施偏差，见《域拔插化_实施记录_20261209.md》）：
    #   工具名自 2026-11-28 解耦后只住 tools/<域>/ 自身文件、由注册表派生
    #   （plan/domain_state.init_domain_tables），"补位补出不存在的名字"结构上
    #   不可能再发生——把工具名抄进卡片会复活已根治的硬连接（约束.md 第 5 条）。
    #   本段保留给未来需要显式钉死候选子集的域；plan 侧读取顺序 = 卡片段优先、
    #   注册表派生兜底（`domain_state.data_domain_tools`）。
    domain_tools={},
    patterns={
        # 闸门可验证候选（原 _VERIFIABLE_RE）
        "verifiable": (r"(看多|看涨|看空|看跌|偏多|偏空|上涨|下跌|走强|走弱|震荡|盘整|横盘|"
                       r"反弹|回调|回落|突破|跌破|目标价|目标位|支撑|压力|"
                       r"[+-]?\d+(?:\.\d+)?\s*%|涨\d|跌\d|"
                       r"强于|弱于|优于|跑赢|跑输)"),
        # 点位抽取（原 _LEVEL_RE）
        "level": (r"(目标价|目标位|支撑|支撑位|压力|压力位|止损|止损位|不跌破|跌破|跌穿|"
                  r"站稳|突破|站上)\s*(?:在)?\s*(\d+(?:\.\d+)?)"),
        # 结论段定位（原 _conclusion_text；设计 §4.1 第 4 点"若含域词 → profile 提供"）
        "conclusion": r"(?:结论|一句话判断|核心判断|综合判断|判断[:：])",
        # 排序语（原 extract_claims ②-b；(?i)：原实现带 re.I）
        "rank_up": r"(?i)(跑赢|强于|优于|居前|进入前\s*\d+\s*%|top\s*decile|排名靠前)",
        "rank_dn": r"(跑输|弱于|垫底|掉队|排名靠后)",
    },
    domain_keywords=(
        "股票", "个股", "A股", "大盘", "指数", "板块", "题材", "涨停", "跌停",
        "K线", "均线", "资金流", "估值", "市盈率", "市净率", "龙虎榜",
        "仓位", "持仓", "选股", "回测", "财报", "业绩", "筹码", "换手",
        "支撑", "压力", "目标价", "止损", "建仓", "清仓",
        # 2026-12-14：_FINANCE_GATE（qd_service 域判定门）词表并入——单一真源
        # （框架不再硬编码域词表：港股/美股/行情/涨跌/买卖/走势/技术面/策略/信号等）。
        "港股", "美股", "行情", "涨跌", "买入", "卖出",
        "走势", "技术面", "基本面", "策略", "信号", "基金", "ETF", "标的",
    ),
)
