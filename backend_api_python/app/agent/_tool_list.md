TOTAL=43

### code/code_tools.py
| python_calc | 安全计算一个数学表达式（四则/幂/取整/取模 + 少量数学函数），**不执行任意代码**。 |
| regex_test | 用正则表达式在文本里做匹配测试，返回每条匹配的原文/区间/捕获组。 |

### exec_tools.py
| activate_tools | 点名激活按需层工具（激活后其完整 schema 才进入后续请求的工具清单）。 |
| call_capability | 调用一个准入能力函数（经护栏：写前缀复核/超时/结果体积）。低优先级派发。 |
| read_skill | 读取技能内容。三选一：全文（都不传）/ 按小节标题关键词 / 按资源相对路径。 |
<!-- run_skill 已于 2027-01-01 退役（B 方案，_run_skill 退出注册），本行移除 -->

### finance/auto_bt_tools.py
| agent_backtest_strategy | auto 泳道：对 auto 折叠策略跑回测（独立桥只读、零写共享表、删作业目录即回滚；全盘量级回测走 auto-backtest 技能）。 |
| agent_backtest_svc | svc 泳道：指标/脚本策略回测（子进程纯计算、零写共享表；code 载体或 DB strategy_id 对照组）。 |

<!-- 旧合并入口 agent_backtest(lane=auto|svc) 已于 2026-12-15 拆回上述两个独立工具（22 参数 → 6/15 参数） -->

### finance/backtest_tools.py
| backtest | 回测（指标/脚本策略链，BacktestService → qd_backtest_runs）：mode=run 对指定策略在某股 |

### finance/daily_analysis.py
| stock_daily_analysis | 日线族一次性分析：一次取数输出技术面/多空/形态/图形/统计/筹码六份结果。 |

### finance/data_tools.py
| resolve_stock | 股票名称/代码双向解析。输入名称返回代码，输入代码返回名称，支持模糊搜索。 |
| stock_profile | 个股档案：基本信息（名称/行业/价格/PE/PB/市值/ROE/EPS/股本，detail=true 含 50+ 字段） |

### finance/eltdx_auction_tools.py
| scan_eltdx_auction | 集合竞价：全市场异动扫描（热度榜+隔夜承接比），或指定个股竞价明细/强弱分析（本地 auction_0925）。 |

### finance/fund_flow_tools.py
| get_fund_flow | 个股资金流：mode=minute（盘中实时快照分钟级，盘后切当日 kline_1m 定稿）； |
| get_sector_fund_flow | 板块资金流向：board_type=industry 返回各行业板块资金净流入排名； |

### finance/index_tools.py
| get_index_quote | 指数/ETF 实时行情：最新价、涨跌幅、成交量、开高低收。 |

### finance/indicator_tools.py
| indicator | 指标策略四合一：mode=list 列表 / params 参数 / run 单股执行 / analysis 批量分析。 |

### finance/intraday_analysis.py
| stock_intraday_analysis | 个股分时族一次性分析：分时结构（VWAP/区间/均线）+ 多周期方向，两份同给。 |

### finance/kline_tools.py
| get_kline | K线数据：返回统一结构的 OHLCV 序列（kind=stock 个股，kind=index 指数）；1D/1W 走本地库直连。 |
| get_realtime_quote | 实时行情：最新价、涨跌幅、成交量、开高低收、名称、行情时间 + 涨跌停价； |

### finance/market_flow.py
| market_flow | 大盘资金/市场概览：view=overview 市场概览（恐惧贪婪指数+大盘主力净额+上证/深成涨跌抽样）； |

### finance/news_search_tools.py
| search_intel | 情报检索统一入口：按 scope 返回个股/板块/政策的新闻情报。 |

### finance/screen_pool.py
| screen_pool | 全市场选股管道（八池加载 → 均线/换手过滤），Agent/技能直调。 |

### finance/screener_tools.py
| search_stocks | 选股：根据自然语言条件（如"PE<20 半导体"）或结构化 filters 从全市场筛选股票， |

### finance/sector_analysis_tools.py
| sector_board | 板块看板：hot=实时热门板块（行业+概念，含涨跌幅/涨停家数/领涨股）；ranking=行业涨跌排名； |
| sector_members | 板块↔个股：mode=board_stocks 返回板块成分/强势个股（boards 一次传多个，代码或名称混用，≤8； |

### finance/signal_tools.py
| get_hot_stocks_with_reason | 当日强势股：同花顺数据源，返回涨幅居前个股及其涨停/强势的题材归因。 |
| get_lockup_expiry | 限售解禁日历：返回指定股票未来解禁日期、解禁数量、占总股本比例。 |

### finance/stock_rank_tools.py
| stock_rank | 当日个股榜单：view=hot 人气榜（关注度排名+热度分）；limit 涨停/跌停/炸板池（封板时间+连板天数）； |

### finance/trading_tools.py
| strategy | 策略五合一：mode=list 列表 / detail 详情 / start 启动 / stop 停止 / trades 交易记录。 |

### finance/watchlist_tools.py
| watchlist | 自选股三合一：mode=read 读取 / mode=add 增加 / mode=remove 删除。 |

### knowledge/knowledge_tools.py
| search_knowledge | 检索本系统沉淀的研究知识库（历史分析结论 + 历史案例），带来源，用于填补执行中的 |

### mcp_client.py
| mcp_call_tool | 调用 MCP 服务器上的一个工具（tools/call），返回它的文本结果。 |
| mcp_list_servers | 列出 .env 中配置的 MCP 服务器（不拉起进程），并标注命令是否在 PATH 中可用。 |
| mcp_list_tools | 列出一个 MCP 服务器提供的工具（tools/list），含每个工具的入参 JSON Schema。 |

### memory_tools.py
| recall | 召回长期记忆。query 非空时按关键词过滤，空则返回最近 count 条。 |
| remember | 把重要事实/结论存入长期记忆（用户偏好、决策背景、研究结论等）。 |

### resource_catalog.py
| list_resources | 统一发现口：列出技能/工具/能力（仅发现层，执行层动词不动）。 |
| search_resources | 统一发现口：按关键词检索并自动级联 skill→tool→capability。 |

### sysctl/schedule_tools.py
| create_alert_job | 创建**条件告警**：按节拍检查某个参数，达到阈值才提醒（不达不提醒、不跑分析）。 |
| create_cron_job | 创建定时任务：到点自动执行一段指令（可用于定时分析、盘中监视、到期提醒）。 |
| list_cron_jobs | 列出当前所有定时任务（含下次执行时间、上次运行状态、累计执行次数、错误）。 |
| remove_cron_job | 彻底删除一个定时任务。 |
| toggle_cron_job | 启用或禁用一个定时任务（任务记录保留，可再启用）。 |

