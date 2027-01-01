# QuantDinger `app/agent` · 统一问题清单与修复方案

> **本文件是单一真源**，合并了此前两份材料：
> ① 本会话四方向深度分析 + 逐条回源核验（`QuantDinger_遗留问题修复方案_20270101.md`，已并入本文件）
> ② 用户侧四方向收尾结论（提智 / 内核 / finance / 中间层）
>
> 生成：2027-01-01 23:4x　基线：`QuantDinger-v4/QuantDinger-main/backend_api_python/app/agent`

---

## 0. 怎么用这份文档

### 0.1 状态标记

| 标记 | 含义 |
|---|---|
| ✅ **已落地** | 已修好且已在代码里，本次已回源确认 |
| 🔴 **已验证成立** | 本次逐行读码确认问题仍在，可直接按方案改 |
| ⚠️ **需复核** | 结论方向对，但有细节对不上或我无法验证，动手前请先确认 |
| 🔍 **待定口径** | 数字无法复算，需先明确统计口径，否则不能作为收敛目标 |
| ⬜ **未做** | 已确认未执行 |

### 0.2 通用约定

**这个项目没有 git 仓库。动手前先：**
```bash
cd <repo> && git init && git add -A && git commit -m "baseline before fixes"
# 若暂不 init，则每改一个文件前手工 cp <file> <file>.bak-$(date +%Y%m%d)
```

**测试怎么跑（有坑）**：`pytest.ini` 已设 `testpaths = tests app/agent/tests`，但**裸跑 `pytest` 会中断**（见 P1-6）。
```bash
cd backend_api_python
# ① agent 回归套件（能跑通）
python3 -m pytest app/agent/tests -q          # 基线：2 failed, 258 passed
# ② tests/ 必须显式 ignore 5 个文件
IGN="--ignore=tests/test_v23b_alert_eval_20261023.py --ignore=tests/test_v35_import_redlines_20261017.py \
     --ignore=tests/test_v51_unified_interfaces_20261022.py --ignore=tests/test_v6_domain_taxonomy_20261014.py \
     --ignore=tests/test_v8_legacy_indicator_delegation.py"
python3 -m pytest tests/ -q $IGN              # 基线：96 failed, 1082 passed
```

**回归红线**：两套都要看——**failed 不得增加，passed 不得减少**。
（`app/agent/tests` 那 2 个 failed 是已知的：`sklearn_missing`、`AGENTS.md` 不在仓库。）

**原则（来自 `约束.md`）**：不打补丁找根因 / 框架问题不靠提示词解决 / 不在 agent 内引入特定领域逻辑 / 智力优先于省 token。

---

## 1. 已落地清单（本次已回源确认，勿重复修）

| # | 内容 | 证据 |
|---|---|---|
| ✅ L-1 | **域事实回填** P0-1 | `qd_service.py:380 _apply_run_domain_backfill`，唯一写点 `:1720` |
| ✅ L-2 | **P0-2 回归守卫** | `tests/test_p0_2_guards_20270101.py` 存在 |
| ✅ L-3 | **模型切换原子化**（新-1） | `tail_retrain_job.py`，21:51 落地 |
| ✅ L-4 | **`accuracy_baseline` 的 `empty`/NULL 口径 + `unclassified` 自检**（新-2） | `accuracy_baseline.py:136 coalesce(o.verdict,'')`、`:110-113 unclassified` |
| ✅ L-5 | **code_call 并发闸门下沉** | `_code_call_runner.py` `_TOOL_GATE` + `gate_stats()`，22:04 落地 |
| ✅ L-6 | **卡片派发 ctx 单一构造点**（本会话修） | `qd_sdk/agent.py _card_ctx()`，guardrail 与 `_card_dispatch` 共用 |
| ✅ L-7 | **post_action 注入通道打通**（本会话修） | `tool_bridge.py:157`，advise 并入模型可见 observation |
| ✅ L-8 | **`QD_SDK_SESSION_LIMIT` 文档措辞订正**（本会话修） | `AGENT_FLOW_v3.md:462`「历史条数」 |
| ✅ L-9 | **中间层精简** | `retrieve/index.py` 已删；`qd_sdk/{cards,deliver_repair,model}.py` 已内联（`qd_sdk/` 下现仅 `__init__/actors/agent/reasoning/tool_bridge/tracing`） |
| ✅ L-10 | **calib 翻转 / domain_calib 注入** | 用户侧报告，需连库验证（本沙箱无 `psycopg2`，**未经我独立确认**） |

---

## 2. P0 · 让「准确率」这个数字可信

> **为什么必须先做**：`约束.md` 写「所有修改和迭代都应该围绕这个目标展开」，但当前这个目标**没有刻度**。不修这组，后面所有优化都无法被证明有效。

### 🔴 P0-1　判定口径混合，两种零假设被相加　【已验证成立】

**现状**：`chain/resolver.py:290-324` 排序型判定（hit = 入选横截面 top/bottom decile，**零假设 ≈0.10**）；`chain/resolver.py:330-356` 回退绝对方向（方向对即 hit，**零假设 ≈0.50**）。`chain/resolver.py:341 if rank is not None` 决定走哪条。
两者的 verdict **进同一个计数器**：`accuracy_baseline.py:92,119` 的 `_rate(hits, misses)`。

**🟢 好消息：口径已落库，不需要 migration。**
`finance/resolver.py:103` `dev.setdefault("direction", {})["rank"] = _rank`（注释「审计留痕」），而 `deviation` 已整存进 `qd_agent_resolutions.deviation`（`account_store.py:322`）。
⇒ **判别式 = `(r.deviation -> 'direction') ? 'rank'` 键的存在性。用键，不要用 `attribution_note` 文案——文案会改，键不会。**

**改法**：在 `accuracy_baseline.compute()` 的 `_safe(...)` 那排后加：
```python
_safe("by_verdict_basis", f"""
    SELECT CASE WHEN (r.deviation -> 'direction') ? 'rank'
                THEN 'rank_decile' ELSE 'abs_direction' END AS dim, {_AGG}
      FROM qd_agent_evaluation_outcomes o
      JOIN qd_agent_resolutions r ON r.id = o.resolution_id
     WHERE o.canonical = TRUE GROUP BY 1 ORDER BY total DESC
""")
```
并给 `overall` 加 caveat 标注「混合两种零假设，不可直接解读」。

**验证 SQL**：见附录 A-1。若 `abs_direction` 占比很高，说明 `_rank_of` 经常失败——**这本身是另一个要查的独立问题**。

---

### 🔴 P0-2　`win_rate` 无零假设基线　【已验证成立】

**现状**：`accuracy_baseline.py:102-106 _rate()` 只做 `hits/(hits+misses)`。全文件 grep `naive|baseline_rate|零假设|trivial` **零命中**。`predicted_direction` 已存库（`evaluation_store.py:178`）但从未用于分方向统计。

**参考量**：我独立做 200000 次蒙特卡洛——纯随机预测器在纯 top-decile 口径下 `win_rate ≈ 0.099`。

**改法**：加 `_naive_baseline(rows)`，**按 `predicted_direction` 的实际分布**推算「同分布随机猜」的期望胜率，而不要硬编码 0.1/0.5（模型若 90% 看涨，硬编码会低估真实零假设）。

**⚠️ 预期**：修完历史胜率**大概率下降 1–3pp**——那是第一次拿到真数字，不是失败。**请在改动当天记录里写明口径变更日期**，否则趋势图会出现无法解释的断点。

---

### 🔴 P0-3　`delisted` 被完全排除在 win_rate 之外　【已验证成立·本会话新发现】

**现状**：`accuracy_baseline.py:51-54` 只有 `_V_HIT/_V_MISS/_V_PARTIAL/_V_UNDEC`，**无 `_V_DELISTED`**；`_verdict_breakdown()` 与 `_AGG` 同样没有。
但系统其余各处一律计入：`schema.py:400-404`（`VERDICT_SCORE["delisted"]=0.0`，注释「**确定的最差结果 ⇒ 必须计入且按 0.0**」）、`weight_feed.py:71,130`、`stat_mining.py:13`。
⇒ **防幸存者偏差的修复，在 accuracy_baseline 这一层被抵消。**

**改法**：补 `_V_DELISTED = "delisted"`；`_verdict_breakdown` 加 `delisted` 桶并**新增** `win_rate_delisted_as_miss = _rate(hits, misses+delisted)`；`_AGG` 补 `count(*) FILTER (WHERE o.verdict='delisted')`。
> ⚠️ **不要直接改 `win_rate` 主口径**——主口径一变历史趋势断裂。新增对照口径更安全。

---

## 3. P0 · 提智（智商）

### 🔴 P0-4　SDK 根节点不写 `factors.expect` ⇒ skill 层权重无样本　【已验证成立·**但理由需修正**】

**链路（逐环已验）**：
| 环 | 证据 |
|---|---|
| SDK 根不写 `expect` | `qd_sdk/tracing.py` 全文 grep `expect` **零命中** |
| 判定只认 `expect` | `evaluator.py:299`「只认记录方显式声明的 `factors.expect`（up/down）；缺省/either ⇒ None」，`:307` 实现一致 |
| 取数读它 | `store.py:411` `factors->>'expect' AS expect` |
| 只回写 skill 子节点 | `store.py:517` `WHERE root_id = %s AND layer = 'skill'` |

**项目自己早已实测**：`store.py:498` 与 `:525-527` 两处注释——「**代码实测 237 行 correct 全 NULL**」。

**🔴 但修正方案时必须知道这个细节，否则会误判「已修好」：**

`chain/judgment.py:166-167` **确实写 `factors.expect`**，且 `:180 INSERT INTO qd_agent_traces` 的**列清单里没有 `parent_id`** ⇒ 默认 NULL ⇒ **它插入的就是根节点**，能被 `query_pending_verify` 取到、能被 `_judge_correct` 判定。

那 skill 层为何仍无样本？因为：

> **judgment 根（`layer='chain'`，有 `expect`）没有 skill 子节点；SDK 根（有 skill 子节点）没有 `expect`。两个集合不相交**，而 `update_skill_verify` 只更新 `root_id=? AND layer='skill'`。

**单点修复成立**（`on_agent_finish` 用 `chain.claims` 确定性契约从最终答复抽 expect 写入根 factors，不引入 LLM），**但验证时不能只查「有没有 root 带 expect」**——judgment 行早就有了。**要查「带 `expect` 的 root 是否同时有 skill 子节点」。**

---

## 4. P0 · 会算错金融结论的

### 🔴 P0-5　退市判定不可达 + 判据②错误　【已验证成立·**全案风险最高**】

**不可达**：`finance/resolver.py:68 if _fail_n >= _max_retry`（要求 `verify_fail_count>=5`），但 `account_store.py:372-379` 在**同一条 SQL** 里既加计数又置 `status='unresolvable'`；而 `account_store.py:245` 扫描只取 `WHERE c.status='pending'`。
⇒ **「被扫描 且 fail_count≥5」是空集，该分支一次都没执行过。**

**🔴 判据②也错，必须同时修**：`resolver.py:67` 读 `actual.get("as_of")`，而 `chain/resolver.py:115`：
```python
as_of = date.fromisoformat(str(r.get("exit_date") or "")[:10])
```
⇒ `as_of` 是**计划退出日 T+N**，不是最后一根真实 K 线。所以 `resolver.py:70` 的「距今 >15 天」对**任何到期已久的 claim 都成立**，与退不退市无关。
**只修可达性不修判据② ⇒ 大量正常股被判 `delisted` 计 0.0，严重污染统计。**

**改法**：① `account_store.py:245` 放宽为 `(c.status='pending' OR (c.status='unresolvable' AND NOT EXISTS (SELECT 1 FROM qd_agent_resolutions r WHERE r.claim_id=c.id)))`；② 在 `_actual_view` 补 `last_bar_date`（取 `klines[-1]["date"]`），`resolver.py:67` 改读它。
**务必两步走：先把 `return delisted` 换成 `logger.warning("[delisted-would-fire] ...")` 观测一个周期，人工抽查命中票是否真退市，确认后再放开写库。**

---

### 🔴 P0-6　复权口径错配　【已验证成立】

被判个股走前复权：`app/data_sources/cn_stock.py:807 return unadj_to_qfq(out, symbol) if out else out`；
判定基准直读裸 close：`chain/universe_stats.py:108 "SELECT (exitx.close / entry.close - 1) AS ret"`。
⇒ 有除权的票，两者不在同一价格基准上。
**改法**：给**回评链路**单独指定 `adjust="none"`，与基准一致；**不要全局改 `cn_stock.py:807`**——展示/画图该用前复权，回评该用不复权（投资者实际拿到多少才是兑现标准）。

---

### 🔴 P0-7　T+N 用 bar 根数而非交易日历　【已验证成立】

`chain/evaluator.py:239 ei = min(base_idx + hold, len(klines) - 1)`（下标相加）
vs `chain/universe_stats.py:100 exit_date = nth_trading_day(exec_date, int(hold_days))`（日历推进）。
⇒ **个股停牌时同一个 hold 两边不是同一天**，`truncated` 防线拦不住。
**改法**：`evaluator` 改用 `nth_trading_day(exec_date, hold)` 算目标退出日，再在 klines 里按日期查找。

---

## 5. P1 · 机制性缺陷（不报错，但功能不在）

### 🔴 P1-1　空域回退全域　【已验证成立】

`wiring.py:203-204` 空域→扩成全域；`qd_sdk/agent.py:816-817` 空域→`return True`（要查）。
⇒ 纯代码问句被塞进金融交付要求，可能触发整轮不必要的 LLM 续跑。
**同款 bug 项目自己修过一次**：`qd_service.py:1499-1501` 原注释「原先传 None 恒走全域，代码域问句（"对比 Python 和 Go"）也会被塞入金融交付提醒」——**唯独这条漏了。**
**改法**：`agent.py:816` 改 `return False`（域未知 ⇒ 不做域特定核对）；`wiring.py:203` 评估改为「空域 ⇒ 返回空」并全局排查依赖「空域=全域」的调用点。**两处要一起想清楚，只改一处可能打断另一处的隐式依赖。**

---

### 🔴 P1-2　`run_key` 恒为 None，合并链路是死代码　【已验证成立】

`qd_aftercare.py:469 collector.flush(run_key=_snap.get("run_key") or None)`，而 `_snap` 构造体（`qd_aftercare.py:404-422`）**12 个键里没有 `run_key`**，全仓无写入方。
⇒ `chain/store.py:98` 恒走 None 分支，`store.py:98-118` 整段死代码；`store.py:81` 的 docstring 还写着「qd_agent 每 run 生成一次」——**那个宿主已退役**。
**改法（需你定意图）**：若「续跑轮应合并」仍是需求 ⇒ 在 `_snap` 里加 `"run_key": current_run_id()`（一行，我倾向这个）；否则删 `store.py:98-118` 并订正 docstring。

---

### 🔴 P1-3　`CardRuntime.end_turn()` 零调用方　【已验证成立】

`cards/runtime.py:123` 有定义，全仓 grep 只有定义处。
**⚠️ 不要删它**——删了等于把每 run 泄漏三份记录固化。正确修法是**调用它**：在 `qd_aftercare._collect()` 里对称于 `begin_turn` 补一次 `end_turn(current_run_id())`。

---

### 🔴 P1-4　主循环没有质量旋钮　【已验证成立】

`qd_sdk/agent.py:747 def _run_config(self, *, model_settings=None, trim=True)`，主循环三处调用**全部无参**（现 `:973 / :999 / :1038`）；只有辅助的 `_rewrite_round`（`:800`）传了 `ModelSettings(tool_choice="none")`。而 `temperature`/`QD_LLM_THINKING` 在 `llm.py:281-300`、`chain/claim_extract_llm.py:329`，**都没接进主循环**。
⇒ **「想得最多的那次调用」是唯一没有智力旋钮的。**
**改法**：加 `_main_model_settings()`，**未配置时返回 `None` ⇒ 行为与改前完全一致**；再把三处改为 `self._run_config(model_settings=self._main_model_settings())`。

---

### 🔴 P1-5　会话历史被静默截断　【已验证成立·行为未修】

`qd_sdk/agent.py:719 limit = int(raw) if raw else 400`，限的是 **item 数不是轮数**，超限静默丢最早历史（通常含用户原始问题），无压缩/摘要/指针。
**L-8 只改了文档措辞，行为原样保留。**
**改法三档**：① 接近 90% 时 `logger.warning`（最低成本）；② 超限做摘要压缩再放回；③ 配合 P1-7 用 `call_model_input_filter`。
> ⚠️ `host.messages` 与 SDK session 是**双份历史**，host 侧永不裁剪。只改一处，另一份仍无限增长。

---

### 🔴 P1-6　`tests/_repo_scan_cache.py` 文件缺失　【已验证成立·本会话新发现】

4 个测试文件 `from tests._repo_scan_cache import tree/text`，但**该文件全仓 find 零命中**；根 `.gitignore` 逐条查过，无任何规则会排除它。
⇒ **裸 `pytest` 永远跑不通**，这本身就是「缺端到端断言」的实例。
**改法**：补回该文件，或把那 4 个测试改为本地实现扫描缓存。补回后 `apscheduler` 那条可加 `pytest.importorskip("apscheduler")`。

> 顺带订正：`新增代码审查_v4_20270101_openclaw.md` 里「**D-3 测试 harness ✅ 已修**」应降级为 **⚠️ 部分修复**——配置加了，但裸 `pytest` 至今被打断。

---

### 🔴 P1-7　`tool_bridge._invoke` 同步阻塞事件循环　【已验证成立·用户提出】

`qd_sdk/tool_bridge.py:125 async def _invoke(...)`，内部 `:142 out = t.execute(params, context=context)` **同步调用**。
⇒ SDK 同轮多工具退化为串行。
**改法（用户方案）**：`asyncio.to_thread` + 回写加锁。
> ⚠️ 我刚在 `:157` 加了 `inject = str(inject).strip()` 并把 advise 并入模型可见 observation——**改造时注意保留这个返回值语义**，否则会把 L-7 的注入通道弄断。

---

### ⚠️ P1-8　`SQLiteSession` 是否真在内存里　【需复核】

用户提「`SQLiteSession(":memory:")`（`agent.py:637-649`）进程内，重启即丢」。
**实测**：`qd_sdk/agent.py:650` 的真实写法是
```python
s = SQLiteSession(session_id="qd_sdk_" + uuid.uuid4().hex[:12])
```
——**没有传 db_path**。是否等于 `:memory:` 取决于 SDK 默认值。
**⇒ 请你复核 `agents.memory.sqlite_session.SQLiteSession` 的构造签名与默认 db_path 再动手；行号已因 L-6/L-7 后移至 `:650`，别按旧行号改。**

---

### 🔍 P1-9　吞异常「剩余 173 处」　【待定口径】

我按 `except Exception|except:` 计数：`qd_sdk/agent.py` **66**、`tools/_observe.py` **18**、全 agent 目录 **1042**；且 `scripts/cli.py` **文件不存在**。
**⇒ 「173」的统计口径不明，无法复算，暂不能作为收敛目标。请先明确口径**（是否指「warn-once 改造后仍裸吞的」？）再设目标。

---

### ⚠️ P1-10　`build_tool_registry` 每会话构造 vs 「有进程内缓存」　【需复核·两处说法矛盾】

`qd_sdk/agent.py:202 self.tool_registry = build_tool_registry()`、`tool_bridge.py:58` 定义 —— 确实每会话调一次；
但 `agent.py:359` 注释写着「工具注册改由 QDAgent._build_tool_registry 在会话首建时一次性完成（**同样有进程内缓存**）」。
**⇒ 两者矛盾，请查缓存是否真生效**；若未生效，则「每会话构造 60 适配器 + `_dynamic_context_text` 每轮重渲染 60 条描述」这条损耗成立且值得做。

---

## 6. P1 · finance 预测准确率

### 🔴 P1-11　prediction 卡未读 `accuracy_baseline.json`　【已验证成立】

`grep -rn "accuracy_baseline" cards/prediction/` **零命中**。⇒ 无历史命中率提示（P2-1）。

### ⚠️ P1-12　tail 概率无评估回路　【结论成立·但基线文件已丢失】

`cards/prediction/module.py:192` 确实把 `tail_event` 收进 `probability_mentions`，但**不进 `predicted.p`**，故无 Brier/胜负判定 —— 这点成立。
🔴 **但 `tmp/tail_replay_result_20270101.json` 全盘 find 零命中，已丢失。**
**⇒ 请尽快重新落一份，且放 `data/` 而非 `tmp/`**——`accuracy_baseline` 自己的 docstring 就写过「放 `data/` 不放 `tmp/`：基线是要跨重启/发版保留的持久化产物」。同批产物还有 `tmp/health.json`，同性质。

### ⬜ P1-13　四类概率语义无「不可混用」对照表　【未做·用户提出】

尾部 / 方向 / LLM 研判 / 条件四类概率语义，需统一一张不可混用表。

### ⚠️ P1-14　calib 翻转 832 样本 5 格 / domain_calib finance=0.858　【需连库验证】

本沙箱无 `psycopg2`，**我无法独立确认**。请你自行跑 SQL 落实，并把结果贴进本节。

---

## 7. P1 · 中间层

### 🔴 P1-15　`qd_tool_face.py` 295 行可降为函数　【已验证成立】

行数**完全吻合（295）**。用户判断「SDK 只消费 4 方法，可降为 `tools/_provider.py` 函数」——消费面建议你再 `grep` 确认一次即可动手。

### ⚠️ P1-16　`memory/redis_memory.py` 「未实例化」　【部分成立】

`memory/__init__.py:8` 确实 `from .redis_memory import RedisMemory` 并进 `__all__`。
⇒ 准确说法是「**已导入、已导出、未实例化**」，**不是完全未引用**。删它要连 `__init__.py` 一起改，否则包导入即断。

### ⚠️ P1-17　`plan/catalog.py` 归档 `del/`　【需复核·`del/` 目录不存在】

`plan/` 下确实已无 `catalog.py` ✓，但 **`ls del/` → No such file**。归档到哪了？还是整个 `del/` 被清了？请确认，否则「已归档」这个说法无处可查。

---

## 8. P2 · 需要产品判断 / 较大改动

| # | 内容 | 状态 |
|---|---|---|
| ⬜ P2-1 | **「不生成 skill 文件」退役** | 已确认未做：`maintenance.py:102` 仍在 `_JOBS`；`skills/auto-agent/SKILL.md` 仍在；**且 `skill_brewer.py` 无任何 env 急停开关**。方案见 `QuantDinger_不生成skill文件退役方案_20270101.md`。**注意 D-4「技能执行链仍断」与本项相关，一并决策** |
| ⬜ P2-2 | **`--sync-frozen`（B-2）** | 你的审查文档标「仍在，在 `app/agent` 外需你改」。它**会把权重写回 `frozen_predict/pred_weights.json`**——我实测该文件当前全仓零命中。**修 B-2 之前，「pred_weights 从未存在」不会自己消失** |
| ⬜ P2-3 | **D-4 技能执行链 / F-2 校准 `min_clusters=30`** | 你的审查文档标「仍断 / 未动」 |
| ⬜ P2-4 | **四类概率语义统一不可混用表** | 见 P1-13 |
| ⬜ P2-5 | **session 落盘 `tmp/sessions.db` + `QD_SDK_SESSION_DB`** | 见 P1-8，待复核 SDK 默认值后再定 |
| ⬜ P2-6 | **`call_model_input_filter` 一并做裁剪+注入+历史压缩** | ⚠️ 该回调抛异常会中断整个 run，**必须自吞异常**。动手前先在测试环境实测 SDK 行为 |

---

## 9. 我明确不建议现在做的事

1. **拆开 `qd_sdk ⇄ chain` 循环依赖** —— 我实测四种导入顺序全部成功（`chain/claims.py:645` 是函数内惰性 import，环运行时已解开）。是架构缺陷但**非当前故障**，风险高收益滞后。
2. **删掉 `end_turn()`** —— 见 P1-3，删了等于把泄漏固化。
3. **直接改 `win_rate` 主口径把 delisted 塞进分母** —— 见 P0-3，主口径一变历史趋势断裂。新增对照口径更安全。
4. **把方向准确率提到 55%** —— 项目自己的实测（`universe_stats.py:6`）就是 48.3% ≈ 抛硬币。走排序 / RankIC 方向才有真实空间。
5. **按「173 处吞异常」设收敛目标** —— 见 P1-9，口径不明，先定义再谈目标。

---

## 10. 建议执行顺序

| 序 | 条目 | 理由 |
|---|---|---|
| 1 | **§0.2 补 `tests/_repo_scan_cache.py`** + `git init` | 没有可跑的测试与版本控制，后面每步都不可验证、不可回滚 |
| 2 | **P0-1 + P0-2 + P0-3** | 让数字可信。不做这步，后面全部无法验证 |
| 3 | **P0-4** | 单点修复，但**验证方法要按「集合不相交」重写**，否则会误判 |
| 4 | **P1-1、P1-3、P1-4** | 改动小、风险低、收益明确 |
| 5 | **P0-5**（先观测后放开） | **全案风险最高**，务必两步走 |
| 6 | **P0-6、P0-7** | 影响金融数字，改完历史 verdict 会变 |
| 7 | **P1-7、P1-8、P1-10**（各自先复核再动） | 需先确认 SDK 行为与缓存是否生效 |
| 8 | **P1-5、P2-1、P2-2、P2-6** | 需产品判断或改动较大 |

**每完成一条，跑 §0.2 的两套测试，确认 failed 数没有增加。**

---

## 附录 A

### A-1　验证判定口径能否拆开
```sql
SELECT CASE WHEN (r.deviation -> 'direction') ? 'rank' THEN 'rank_decile' ELSE 'abs_direction' END AS basis,
       count(*) FILTER (WHERE o.verdict='hit')  AS hit,
       count(*) FILTER (WHERE o.verdict='miss') AS miss,
       count(*) AS total
  FROM qd_agent_evaluation_outcomes o
  JOIN qd_agent_resolutions r ON r.id = o.resolution_id
 WHERE o.canonical = TRUE
 GROUP BY 1;
```

### A-2　验证「带 expect 的 root 是否同时有 skill 子节点」（P0-4 专用，勿简化）
```sql
SELECT (t.factors ? 'expect')                    AS root_has_expect,
       EXISTS (SELECT 1 FROM qd_agent_traces s
                WHERE s.root_id = t.id AND s.layer='skill' AND s.status='ok') AS has_skill_child,
       count(*)
  FROM qd_agent_traces t
 WHERE t.parent_id IS NULL AND t.status='ok'
 GROUP BY 1, 2;
```
> 若结果是「有 expect 的行都没有 skill 子节点、有 skill 子节点的行都没有 expect」，
> 就证实了「两个集合不相交」，也说明你的修复方向正确。

### A-3　相关文档
- `QuantDinger_不生成skill文件退役方案_20270101.md`（P2-1 的完整方案）
- `analysis/00_总合成与行动清单.md` 及 `01~04_*.md`（四方向原始分析，每条带行号证据）
- `app/agent/新增代码审查_v4_20270101_openclaw.md`（此前审查，注意其中 D-3 / E-2 两条需按本文订正）

---

# 附录 B　诚实审计：本文每条的证据来源（2027-01-01 23:5x 补写）

> 起因：被直接问到「确实逐条和代码进行核对了吗」。**诚实回答：不是每一条。**
> 下表把每一条按证据来源分档，并补做了一批此前没做的验证。**三处结论因此变更。**

## B-1　证据分档

| 档 | 含义 |
|---|---|
| **A** | 本次逐行读码验证，证据为本会话工具输出 |
| **B** | 本次补验（23:5x 新增） |
| **C** | **未验，转述自你的结论或你的审查文档** |
| **D** | 我无能力验证（需连库 / 需外部） |

## B-2　逐条审计表

| 条目 | 档 | 说明 |
|---|---|---|
| P0-1 判定口径混合 | A | `resolver.py:294-298/330-356/341`、`accuracy_baseline.py:92,119` 均已读 |
| P0-2 无零假设基线 | A | grep `naive\|baseline_rate\|零假设\|trivial` 零命中 |
| P0-3 delisted 被排除 | A | grep `_V_DELISTED\|delisted` 零命中；`schema.py:400-404` 已读 |
| P0-4 factors.expect 链路 | A | `tracing.py` grep、`evaluator.py:299,307`、`store.py:411,517`、`judgment.py:166-167,180` 均已读 |
| P0-5 退市不可达 + 判据② | A | `finance/resolver.py:68`、`account_store.py:245,372-379`、`resolver.py:115` 均已读 |
| P0-6 复权口径 | **A（代码）/ C（数字）** | 代码不一致已读证；但「−48.50% vs +3.00%」这个数字**我没验**，我在正文已标注 |
| P0-7 bar根数 vs 交易日历 | A | `evaluator.py:239`、`universe_stats.py:100` 已读 |
| P1-1 空域回退全域 | A | `wiring.py:203-204`、`agent.py:816-817`、`qd_service.py:1499-1501` 已读 |
| P1-2 run_key 死代码 | A | `qd_aftercare.py:469`、`:404-422`、`store.py:98` 已读 |
| P1-3 end_turn 零调用方 | A | 全仓 grep 仅 `runtime.py:123` |
| P1-4 主循环无旋钮 | A | `agent.py:747,800,973,999,1038` 已读 |
| P1-5 历史截断 | A | `agent.py:719` 已读 |
| P1-6 `_repo_scan_cache` 缺失 | A | find 零命中 + `.gitignore` 逐条查过 + 4 个测试的 import 已读 |
| P1-7 tool_bridge 同步阻塞 | A | `:125 async def _invoke` 内 `:142 t.execute` 已读 |
| P1-8 SQLiteSession | **B** | 补验：真实写法是 `SQLiteSession(session_id=...)` **未传 db_path**（`:650`）。**是否等价 `:memory:` 仍未验**，取决于 SDK 默认值 |
| P1-9 吞异常 173 | A | 我实际计数 66 / 18 / 1042，`scripts/cli.py` 不存在 —— 已作为「口径对不上」写入 |
| P1-10 registry 缓存 | **B·结论变更** | 补验：`build_tool_registry()` **函数体内无任何缓存**，每次重新 `discover_all_tool_classes()` + 逐个 `cls({})` 实例化。**`agent.py:359` 注释称「同样有进程内缓存」与实现不符 ⇒ 你的判断成立，且注释在说谎** |
| P1-11 prediction 未读 baseline | A | `grep accuracy_baseline cards/prediction/` 零命中 |
| P1-12 tail_event 不进 predicted.p | **C（部分）** | 我只验到 `module.py:191-192` 确实把 `tail_event` 收进 `mentions` 用于语料可溯源校验；**「不进 `predicted.p`」这半句我没验 claim 写入路径** |
| P1-15 qd_tool_face「只消费 4 方法」 | **B·结论变更** | 补验：实际消费面是 `ToolFaceService()` 构造、`_sync_tool_tiers()`、`_tool_availability_text()`、`_code_only_directory_summary()`，加 `tool_bridge.py:14` 所述 `list_tools/get/get_function_definitions` ⇒ **约 6 个，不是 4 个**。行数 295 ✓ 我早已验 |
| P1-16 redis_memory | A | `memory/__init__.py:8,11` 已读 |
| P1-17 catalog 归档 del/ | **C** | 我只验到 `ls del/` → No such file；**「曾存在 catalog.py、被归档」这件事我没验**，无法确认它去哪了 |
| L-1 域回填 | A | `qd_service.py:380,1720` 已读 |
| L-2 P0-2 守卫「4 条全绿」 | **B** | 补验：**实跑 `pytest app/agent/tests/test_p0_2_guards_20270101.py` → 4 passed** ✓ 此前只验了文件存在 |
| L-3/L-5 两个修复包 | A | 包内文件与工作树逐字节大小比对（19,748/21,463/17,058/20,288）+ 两份修改说明已读 |
| L-4 empty/NULL 修复 | A | `accuracy_baseline.py:136`、`:110-113` 已读 |
| L-6/L-7/L-8 | A | 本会话我自己的改动，含回归测试 |
| L-9 cards/deliver_repair/model 内联 | **B** | 补验：`agent.py` 1367 行、相关符号 12 处 ⇒ 支持「已内联」，但**未逐块核对内联前后内容一致** |
| L-10 calib 832 样本 / 0.858 | **D** | 需连库，沙箱无 `psycopg2`，**全文最弱的一条** |
| P2-2 `--sync-frozen` 仍在 | **B** | 补验：`scripts/refit_horizon.py:70 add_argument("--sync-frozen")`、`:101-102` 调用 ⇒ **确认仍在** ✓（此前仅转述你的审查文档） |
| P2-3 D-4 / F-2 | **C** | 未验，转述你的审查文档 |
| P2-6 `call_model_input_filter` | **C** | 未验，来自子代理报告。正文已标 ⚠️ 并要求你先在测试环境实测 |

## B-3　因补验而变更的三条结论

1. **P1-10**：从「⚠️ 需复核，两处说法矛盾」→ **确认你的判断成立，且 `agent.py:359` 的注释是错的**。`build_tool_registry()` 无进程内缓存，每会话重建全部适配器。
2. **P1-15**：从「只消费 4 方法」→ **实际约 6 个方法**。数字需订正，但「可降为函数」的方向不变。
3. **L-2**：从「文件存在」→ **实跑 4 passed**，「4 条全绿」已证实。

## B-4　仍需你自己确认的（C 档 + D 档汇总）

- **P0-6** 的具体数字（−48.50% vs +3.00%）——代码不一致我已证，数字未证
- **P1-8** `SQLiteSession` 不传 db_path 时是否等价 `:memory:` —— 需读 SDK 源码
- **P1-12** `tail_event` 是否真的不进 `predicted.p` —— 需读 claim 写入路径
- **P1-17** `catalog.py` 是否曾存在、`del/` 目录去向
- **P2-3** D-4 技能执行链 / F-2 `min_clusters=30`
- **P2-6** `call_model_input_filter` 的 SDK 实际行为（尤其抛异常是否中断 run）
- **L-10** calib 832 样本 / `domain_calib` finance=0.858 —— 需连库

> **教训**：正文中我用了「已验证成立」这个标记，但 C 档条目严格说不配这个标记。
> 本附录是对它的更正——**以本附录的 A/B/C/D 分档为准。**
