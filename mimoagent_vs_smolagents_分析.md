# mimoagent vs smolagents 核心框架深度分析

> 分析对象：`XiaomiMiMo/mimoagent`（fork 自 mini-swe-agent v1.9.0 后大幅重写）与 `huggingface/smolagents`
> 分析范围：README、AGENTS.md、核心源码（`base.py`/`default.py`/`antihack.py`/`surgery.py`/`prompt.py`/`tools/base.py`/`factory.py`/`subagents.py`/`datasets/base.py` vs `agents.py`/`local_python_executor.py`）

---

## 一、定位与哲学：两条完全不同的路

两个项目都自称"轻量"，但轻量的方向截然相反。

- **mimoagent** 是工程优先的 rollout 框架——核心命题是"在 SWE-bench 上跑出 >74% 分、采集训练轨迹、按数据集评分"。
- **smolagents** 是 HuggingFace 的通用 agent 库——核心命题是"让 agent 用 Python 代码思考（think in code），~1000 行核心代码就能跑起来"。

| 维度 | mimoagent | smolagents |
|------|-----------|------------|
| 出身 | fork mini-swe-agent，重写 | HuggingFace 原生 |
| 目标场景 | SWE 评测 / rollout / 训练数据采集 | 通用 agent（代码/网页/多模态） |
| 核心抽象 | Agent / Model / Environment / Dataset 四层分离 | MultiStepAgent + Tool + Model 三件套 |
| 动作表示 | 原生工具调用（bash/read/write/edit） | CodeAgent 写 Python 代码 / ToolCallingAgent 写 JSON |
| 规模 | 566 commits，多后端多数据集 | 1099 commits，Hub 生态 |

---

## 二、mimoagent 核心框架与逻辑技巧（源码级）

### 2.1 BaseAgent：核心循环骨架与三态退出

`BaseAgent.run()` 只拥有循环骨架，具体 `step()` 由子类实现。**循环骨架和单步逻辑彻底分离**是最干净的设计。

#### 2.1.1 run() 完整逻辑

```python
def run(self, task, **kwargs) -> tuple[str, str]:
    first_turn = not self.messages          # 首次 vs resume
    task_text = content_text(task.get("content")) if isinstance(task, dict) else task
    self.extra_template_vars |= {"task": task_text, **kwargs}
    if first_turn:
        self.add_message("system", self.render_template(self.config.system_template))
    if isinstance(task, dict):
        self.add_message(**{"role": "user", **task})   # 多模态 payload 原样追加
    elif first_turn:
        self.add_message("user", self.render_template(self.config.instance_template))
    else:
        self.add_message("user", task)                  # resume: 追加新 user message
    while True:
        try:
            if self.step() is None:                      # ← Idle 退出
                return self.IDLE_STATUS, self._last_assistant_text()
            self.after_step()                           # 非 idle 步后钩子
        except NonTerminatingException as e:            # ← 可恢复异常
            self.add_message("user", str(e))            # 异常消息作为 user message 喂回模型
            self.after_step()
        except TerminatingException as e:               # ← 终止异常
            self.add_message("user", str(e))
            return type(e).__name__, str(e)             # 返回异常类名作为 status
```

**三态退出语义**：

| 状态 | 触发条件 | 返回值 | 语义 |
|------|----------|--------|------|
| **Idle** | `step()` 返回 `None` | `("Idle", last_assistant_text)` | 正常退出，**不是异常**，是控制流返回 |
| **LimitsExceeded / ModelQueryError / InfraError** | `TerminatingException` 子类被抛出 | `(ExceptionClassName, str(e))` | 异常终止 |
| **格式错误恢复** | `NonTerminatingException`（如 `FormatError`）被抛出 | 不退出，异常消息作为 user message 追加，loop 继续 | 可恢复 |

关键设计：**Idle 不是异常**——`step()` 返回 `None` 是控制流返回，而非抛异常。这使得 agent 可以在同一实例上 resume。

#### 2.1.2 resume 机制

resume 不需要特殊代码——它是 `run()` 设计的自然结果：

```python
first_turn = not self.messages    # 关键判断
```

- **首次调用**：`self.messages` 为空 → `first_turn = True` → 添加 system template + 渲染 instance template
- **resume 调用**（同一实例）：`self.messages` 非空 → `first_turn = False` → **跳过 system/instance template**，直接将新 `task` 作为 user message 追加

对话历史（`self.messages`）和环境状态（`self.env`）都保留在 agent 实例上，所以 resume 时从断点继续。

#### 2.1.3 query()：调用模型的唯一入口

```python
def query(self) -> dict:
    # 1. 步数限制检查
    if 0 < self.config.step_limit <= self._steps_taken:
        raise LimitsExceeded()
    # 2. query 前快照 token stats
    prev_in, prev_out = _model_io_tokens(self.model)
    # 3. 调用 model.query()，任何异常包装为 ModelQueryError
    try:
        response = self.model.query(self.messages, **self.get_model_query_kwargs())
    except Exception as e:
        raise ModelQueryError(f"{e}\n{traceback.format_exc()}") from e
    # 4. query 后快照，计算本次请求 token 差值
    now_in, now_out = _model_io_tokens(self.model)
    self._last_request_tokens = max(0, (now_in - prev_in) + (now_out - prev_out))
    # 5. 空响应检查
    if not (response.get("content") or response.get("reasoning_content") or response.get("tool_calls")):
        raise LimitsExceeded("Empty assistant response")
    # 6. 步数 +1，追加 assistant message
    self._steps_taken += 1
    self.add_message("assistant", **response)
    return response
```

**四个关键设计**：

1. **`_steps_taken` 每 agent 独立**——注释明确解释为什么不用 `model.n_calls`：`model.n_calls` 是全局计数，parent 和 subagent 共享，在 parent 已花光预算后 subagent 第一步就超限。
2. **`_last_request_tokens` 用 usage block 差值**——`token_stats` 是累计值，通过 before/after 快照差值得到**本次请求**的精确 token 数，不是字符估算、不是累计值。
3. **空响应检查**——模型返回空 content + 空 reasoning + 空 tool_calls → 抛 `LimitsExceeded`，防止无效步继续循环。
4. **异常包装**——任何 model.query() 异常包装为 `ModelQueryError`（Terminating），不让底层异常类型泄漏到循环骨架。

#### 2.1.4 异常分层

```python
class NonTerminatingException(Exception):
    """可恢复——循环在展示消息给模型后继续。"""
class FormatError(NonTerminatingException):
    """模型输出不符合预期格式。"""
class TerminatingException(Exception):
    """异常终止——以非 Idle 状态结束运行。"""
class LimitsExceeded(TerminatingException): ...
class ModelQueryError(TerminatingException): ...
class InfraError(TerminatingException): ...
```

**区分逻辑**：NonTerminatingException（格式错误→喂回模型继续）vs TerminatingException（步数/模型/基础设施→终止）。这让"模型输出格式不对"不会白白浪费一次 rollout。

### 2.2 DefaultAgent：两个 seam 的拦截器设计

#### 2.2.1 step() 完整逻辑

```python
def step(self) -> dict | None:
    response = self.query()
    tool_calls = _collect_tool_calls(response)
    if not tool_calls:
        self.tool_call_errors.append(False)
        return None  # → base loop 返回 ("Idle", last_assistant_text)
    outcomes = self._run_tool_calls(tool_calls)
    self.tool_call_errors.append(any(isinstance(o, FormatError) for o in outcomes))
    terminating: TerminatingException | None = None
    for call, outcome in zip(tool_calls, outcomes):
        self._emit_outcome(call, outcome)
        if isinstance(outcome, TerminatingException) and terminating is None:
            terminating = outcome
    if terminating is not None:
        raise terminating
    return {"outcomes": outcomes}
```

**关键设计**：`outcomes` 列表与 `tool_calls` **1:1 对齐**（`executor.map` 保持原始顺序），确保每个 `tool_call_id` 都有匹配的 tool response。

#### 2.2.2 tool_calls 解析

```python
def _parse_tool_call(self, call: dict) -> dict:
    fn = call.get("function") or {}
    tool_name = fn.get("name")
    if not tool_name:
        raise FormatError("Tool call missing function name.")
    available = self.tool_registry.list_tools()
    if tool_name not in available:
        raise FormatError(f"Unknown tool '{tool_name}'. Available tools: {available}")
    return {"tool": tool_name, "params": _parse_arguments(tool_name, fn.get("arguments", {})), "tool_call_id": call.get("id")}
```

`_parse_arguments()` 处理 JSON 字符串参数：字符串→json.loads→dict，非字符串→原样，非 dict→FormatError。解析失败返回 FormatError 对象（不抛出）。

#### 2.2.3 并行执行：run_one 从不抛异常

```python
def _run_tool_calls(self, tool_calls: list[dict]) -> list:
    def run_one(call: dict):
        try:
            action = self._parse_tool_call(call)
        except FormatError as e:
            return e                                    # 解析失败 → 返回 FormatError 对象
        try:
            return self.execute_action(action)          # 正常执行
        except (TerminatingException, NonTerminatingException) as e:
            return e                                    # 异常 → 返回异常对象（不抛出！）
        except Exception as e:
            return NonTerminatingException(str(e))     # 其他异常 → 包装为 NonTerminating

    if len(tool_calls) == 1:
        return [run_one(tool_calls[0])]                 # 单调用：同步执行

    parent_log_ctx = get_log_context()                  # 快照 log context
    def run_in_parent_ctx(call):
        with use_log_context(parent_log_ctx):           # worker 内重绑 log context
            return run_one(call)
    workers = min(len(tool_calls), max(1, self.config.tool_parallel_workers))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        return list(executor.map(run_in_parent_ctx, tool_calls))  # map 保持原始顺序
```

**关键不变量**：`run_one` **从不抛异常**——每个调用恰好产生一个 outcome（成功结果 dict 或捕获的异常对象），这样下游 `_emit_outcome` 能为每个 call 发射 message。1 个调用同步执行，>1 个并行。

#### 2.2.4 contextvars 处理（易错点）

ThreadPoolExecutor worker 线程启动时是空 context（contextvars 不继承到新线程）。不能直接用 `contextvars.copy_context()` + `Context.run()`——**`Context.run()` 不可重入**，两个并发 worker 共享同一个 Context 实例会报 `cannot enter context: ... is already entered`。

**解决方案**：只快照真正关心的那一个值（log context），在每个 worker 内用 `use_log_context()` 重新绑定。

#### 2.2.5 两个 seam：策略 vs 装饰

```python
def execute_action(self, action: dict) -> dict:
    for intercept in self._action_interceptors:
        result = intercept(action)
        if result is not None:
            return result                               # ← interceptor 短路，不走 _execute_tool
    return self._execute_tool(action)                   # ← 只有真实结果才走 _execute_tool
```

- `add_action_interceptor`：**预分发策略**，返回非 None dict 短路（工具不跑）。antihack 守卫走这条。
- `_execute_tool`：**装饰真实结果**。两者分开意味着"被拦截的 dummy 永远不会被装饰"——否则 dummy 的 metadata 会告诉模型"守卫触发了"。

`_execute_tool` 的异常映射表：

| 异常类型 | 映射 | 终止性 |
|----------|------|--------|
| `LimitsExceeded` | 直接传播 | 终止 |
| `TransportError` | → `InfraError` | 终止 |
| `ToolException` | → `NonTerminatingException` | 可恢复（作为 tool response 喂回模型） |
| 其他 `Exception` | → `NonTerminatingException` | 可恢复 |

### 2.3 工具系统：ToolOutput / ToolException / BaseTool

#### 2.3.1 ToolOutput 标准格式

```python
@dataclass
class ToolOutput:
    output: str
    success: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)
    media: list[dict[str, str]] = field(default_factory=list)  # 多模态 media
    def to_dict(self) -> dict:
        return asdict(self)
```

`media` 字段支持 image/audio/video，agent 将其转为 multimodal content parts，model 层转为 wire format。

#### 2.3.2 ToolException vs success=False 的区分

```python
class ToolException(Exception):
    """调用本身不可用：参数错误/缺 context/传输失败。
    操作失败（文件不存在/命令超时/非唯一匹配）→ 返回 ToolOutput(success=False) + Error: ... 消息，
    使所有失败对模型看起来一样，且保留 metadata。"""
```

**关键区分**：`ToolException` = 调用不可用（参数错误、缺 context、传输失败）→ 抛异常 → 映射为 NonTerminatingException。`success=False` = 调用可用但操作失败 → 返回 ToolOutput → 作为 tool response 喂回模型。这让"文件不存在"和"参数写错"对模型呈现不同的恢复路径。

#### 2.3.3 BaseTool ABC

```python
class BaseTool(ABC):
    @property @abstractmethod
    def name(self) -> str: ...
    @property @abstractmethod
    def description(self) -> str: ...
    @abstractmethod
    def execute(self, params, context=None) -> ToolOutput: ...
    def get_function_parameters(self) -> dict: ...  # JSON Schema
    def get_function_definition(self) -> dict: ...  # OpenAI function calling 格式
```

`context` 包含 `env`/`model`/`agent`（供 subagent 工具使用），工具通过 context 访问环境。

### 2.4 AntiHackGuard：最精巧的一块

这是 mimoagent 区别于所有同类项目的亮点。GLM-5.2 式在线守卫：

- **执行前正则过滤**工具调用，命中 reward hack 模式（fetch 上游源码、读评测工件、探答案文件）→ 返回 dummy observation（`"Permission denied. Resource unavailable."`），**不终止 rollout**。
- 关键设计：dummy 的 **metadata 为空**，不暴露守卫触发；rollout 继续而非整体拒绝——后者会 destabilize 训练。
- **两阶段**：stage1 regex（recall-first，从 6026 条 judged 轨迹调参），stage2 LLM judge 确认意图（当前是 conservative stub）。
- 模式表按 `tool→field` 映射，覆盖 bash（command）和 path（file_path/pattern）两类字段，三种 schema（lowercase/CC/mimocode）都覆盖——堵住"绕过 bash 直接用 Read/Grep 读评测工件"的旁路。
- GIL 安全：`blocks.append` 原子，compiled pattern 不可变，无需锁。

### 2.5 上下文管理：truncate_middle + wrap-up hint + compaction

#### 2.5.1 truncate_middle：字符级中间截断 + 双重标记

```python
def truncate_middle(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = max_chars // 2
    tail = max_chars - head
    omitted = len(text) - head - tail
    return _NOTICE_TEMPLATE + text[:head] + _CUT_MARKER_TEMPLATE + text[-tail:]
```

**四个设计要点**：

1. **字符级而非 token 级**——tokenizer 编解码整个 observation 太贵，这是热路径（每次 tool response 都跑）。
2. **保留前一半 + 后一半**，中间截断——保留首尾信息，中间可按需重新请求。
3. **双重标记**——开头的警告 banner（告诉模型"中间被截断了，不要假设文本连续"）+ 截断点处的 inline marker（`[...OUTPUT OMITTED: ...]`）。
4. **警告 advice 不点名具体工具/参数**——因为此函数服务所有 catalogue（bashonly 没有 read 工具，range 参数在不同 catalogue 中叫 `view_range` vs `offset`/`limit`）。

`_format_observation` 先截断再追加 metadata——metadata 永远不会被截断掉。

#### 2.5.2 wrap-up hint：上下文预算提醒

**触发条件**：本次请求的 `_last_request_tokens`（usage block 差值）超过 `wrap_up_hint_fraction`（默认 0.9）× 上下文预算。

```python
def _wrap_up_context_budget(self) -> int | None:
    window = self.config.wrap_up_hint_context_window   # 1. 显式配置
    if window is not None:
        return max(1, int(window))
    compaction_budget = getattr(self, "compaction_budget_tokens", None)  # 2. compaction budget
    if callable(compaction_budget):
        return compaction_budget()
    return None                                        # 3. 都没有 → 不触发
```

**hint 文本**（两段式）：告诉模型"进入完成模式，优先完成正确方案而非继续探索，只做最高价值的验证/修复"。

**注入时机**：`after_step()` 钩子中——在 tool results（或 FormatError correction）之后，作为 user turn 注入。Anthropic 协议下会合并到同一个 user turn 中。

**与 Compact 的区别**：wrap-up hint 告诉模型"**收尾完成**"，Compact 告诉模型"**压缩上下文继续**"——语义完全不同。

#### 2.5.3 Compaction：模型决定的上下文手术

不是自动 token 阈值触发，而是**模型通过 Compact 工具调用决定**。三个精巧点：

- **verbatim 初始 user issue anchor** 保留——重压缩后 agent 不依赖 summary 保任务。
- **compact boundary 标记边界**——重复压缩只总结"上次 summary + 新工作"，不复活已丢弃历史。
- `build_local_compacted_history`：只保留 user 消息（最新优先、token 预算内），丢弃 tool/assistant，summary 作为特殊 user message。

compaction prompt 的 `format_compact_summary`：regex 去 `<analysis>` 块，提取 `<summary>` 块——模型先做分析再给总结，存储时只留总结。

### 2.6 Model 适配器层：三 protocol 原生翻译

Model 选择由 config 的 `protocol` 字段驱动，`model_name` 是 serving name，原样发给后端。**不用 litellm**，三个接口原生翻译：

| protocol | 文件 | wire format | 特性 |
|----------|------|-------------|------|
| `chat`（默认） | `openai_chat.py` | OpenAI chat completions（`/v1/chat/completions`） | 官方 openai SDK |
| `anthropic` | `anthropic.py` | Anthropic Messages API（`/v1/messages`） | cache_control breakpoints、thinking-block replay、tool result 中的 images |
| `responses` | `openai_responses.py` | OpenAI Responses API（`/v1/responses`） | — |

三个接口都接受多模态 content：message `content` 可为 list of `{"type": "text"}` / `{"type": "image_url"}` parts（http(s) 或 data URLs），各接口转为 wire format。字符串值可引用环境变量 `${VAR}` / `${VAR:-default}`，config 加载时展开。

Blackbox scaffold 不通过 model object 查询（它只携带 gateway config 给 harness），所以其 config 省略 `protocol`。

### 2.7 Subagent 系统：三种 preset + 共享/隔离语义

```python
SUBAGENT_PRESETS = {
    "explore": {"tools": [{"tool": "bash"}, {"tool": "read"}], "step_limit": 500, ...},
    "plan": {"tools": [{"tool": "bash"}, {"tool": "read"}], "step_limit": 500, ...},
    "general-purpose": {"tools": [{"tool": "bash"}, {"tool": "read"}, {"tool": "write"}, {"tool": "edit"}], "step_limit": 500, ...},
}
```

**共享/隔离语义**：

- **共享** parent 的 `env` 和 `model` 实例——任何文件系统效果（bash cd、创建临时文件）在 subagent 返回后对 parent 可见；token usage 和成本记到同一账户。
- **不共享** parent 的 message list——每个 subagent 运行自己的 tool-calling loop，返回单个文本答案给 parent。parent 只看到该答案作为 `tool` message；subagent 内部的来回交互被隔离。
- **工具集故意排除 `agent` 工具**——subagent 不能生成更深层 subagent（无嵌套）。
- explore/plan 是**只读模式**（READ-ONLY，禁 Write/Edit/rm/cp/mv/重定向），general-purpose 有完整工具集。

### 2.8 工厂与 agent 注册：18 个 type，lazy import

```python
_AGENT_LOADERS: dict[str, Callable[[], type[BaseAgent]]] = {
    "default": _load_default,           # DefaultAgent（原生工具调用）
    "bashonly-agent": _load_bashonly_agent,  # 只有 bash
    "cc-agent": _load_cc_agent,          # Claude Code 原生 catalogue
    "codex-agent": _load_codex_agent,    # Codex 原生 catalogue
    "mimocode-agent": _load_mimocode_agent,
    "claude-code": _load_claude_code,    # blackbox
    "codex": _load_codex,                # blackbox
    "pi": _load_pi, "grok": _load_grok, "kimi-code": _load_kimi_code,
    "kimi-cli": _load_kimi_cli, "kilocode": _load_kilocode,
    "mini-swe-agent": _load_mini_swe_agent,
    "openclaw": _load_openclaw, "opencode": _load_opencode,
    "omp": _load_omp, "hermes": _load_hermes, "dsh": _load_dsh,
}
```

**设计要点**：

- **lazy import**——`_AGENT_LOADERS` 存的是零参 importer 函数，blackbox 的可选依赖不会在 import this module 时被强制加载。
- **统一构造契约**——所有 agent 共享 `Agent(model, env, *, msg_path=..., **agent_config)` 构造签名，调用方对具体是哪个 agent 无感。
- **5 个 native + 13 个 blackbox**——native 是 mimoagent 自己的工具调用实现，blackbox 是把第三方 CLI 装进环境内运行。

### 2.9 环境与数据集：6 个 backend + 4 个数据集 + rubric judge

#### 2.9.1 基础执行环境

| backend | 文件 | 说明 |
|---------|------|------|
| kubernetes | `kubernetes.py` | K8s pod（主，批量 rollout 用） |
| docker | `docker.py` | docker/podman 容器 |
| cube | `cube.py` | CubeSandbox 微 VM（`uv sync --extra cube`） |
| modal | `modal.py` | Modal Sandbox（`uv sync --extra modal`） |
| detached | `detached.py` | `DetachedExecMixin`：launch-and-poll `execute_detached`，K8s/Modal 共享 |
| local | `local.py` | `subprocess.run` |

**detached exec**：长会话（小时级 harness）不等一个长连接——命令在独立进程组跑，stdio 落远程文件，轮询 rc marker，可选 stall watchdog 杀进程组。

#### 2.9.2 数据集环境

```python
DATASET_REGISTRY = {
    "arvo": ARVOEnvironment,
    "deepswe": DeepSWEEnvironment,
    "generic": GenericGitEnvironment,
    "opensource-code": OpenSourceCodeEnvironment,
}
```

**DatasetEnvironment 基类**是模板方法模式：

- `setup_environment()`：启动 base env → `_setup_dataset_specific()` → anti_hack_cleanup → answer_leak_blocklist（写 /etc/hosts 黑洞域名）
- `calculate_reward()` 模板方法：git restore → `_capture_model_diff()` → rubric judge → verifier → `_combine_rewards()`

**REWARD_MODES**（`auto`/`programmatic`/`rubric`/`both`）：

| mode | judge | verifier | 说明 |
|------|-------|----------|------|
| `auto`（默认） | 有 rubrics+judge 时 | 有 verifier 时 | 智能组合 |
| `programmatic` | 否 | 是 | 只用数据集自带 verifier |
| `rubric` | 是 | 否 | 只用 rubric judge |
| `both` | 是（先） | 是（后） | judge 先看 doer 交付状态，verifier 再 apply test patch |

**关键设计**：judge 先于 verifier——verifier 常 mutate testbed（apply gold test patch、reset test files、git clean），judge 必须在 verifier 之前看到 doer 交付的状态。

#### 2.9.3 git_leak_prevention：防 git 考古

三种模式（`hide`/`strip`/`none`）：

- **hide**：`mv .git /usr/lib/.{uuid}`，reward 时 restore，评分后 re-hide——re-run 从同一隐藏状态开始。
- **strip**：`_strip_future_commits(base)`——cleanup 脚本（checkout detached base、删所有 branch/remote/tag/stash/reflog、gc prune）+ verify 脚本（确认 base 之后无 commit）。strip 失败 fallback 到 hide。
- **none**：不防。

#### 2.9.4 _capture_model_diff

```python
def _capture_model_diff(self) -> tuple[str, str]:
    res = self.execute("git add -A >/dev/null 2>&1 && git -c core.fileMode=false diff HEAD 2>/dev/null", cwd=self.repo_path, timeout=120)
    # 返回 (diff_text, error_msg)，error_msg 空表示成功
```

捕获 staged+unstaged 变更作为 unified diff，永远不抛异常。

#### 2.9.5 build_reset_test_files_cmd：per-file reset

为什么不用 `git checkout base -- <files>`：agent 可能创建了一个新文件在 gold test_patch 要 ADD 的路径上。`git checkout base` 无法删除 base 中不存在的路径，文件残留导致 `git apply` 失败。**per-file 决策**：存在于 base → restore 到 base；不存在于 base → gold-added（可能被 agent 种植）→ unstage + rm。

---

## 三、smolagents 核心框架与逻辑技巧

### 3.1 核心循环：ReAct + 生成器流式 + planning

`MultiStepAgent._run_stream` 是生成器，逐步 yield（支持流式）。ReAct 循环：think→act→observe。

三个关键设计：

- **planning step**（`planning_interval`）：定期让模型重新规划。**summary_mode 去掉旧 planning 消息**——避免旧计划过度影响新计划。
- **max_steps 到顶 → `provide_final_answer`**：单独一次 LLM 调用总结历史，给出最终答案（而非直接报错）。
- **memory = steps 列表**（ActionStep/PlanningStep/FinalAnswerStep），每步带 timing/token_usage；`step_callbacks` 按 MemoryStep 类型注册回调。

### 3.2 CodeAgent：用代码思考

动作是 **Python 代码片段**（不是 JSON 工具调用），工具调用=函数调用。论文依据：比 JSON 工具调用少 30% 步骤、更高性能。代价是任意代码执行的安全问题。

### 3.3 LocalPythonExecutor：自己实现的 AST 解释器

这是 smolagents 最硬核的部分——**不用 exec/eval，自己写 AST walker**（基于 `ast` 模块），白名单函数/模块：

- **DANGEROUS_MODULES**：os/subprocess/socket/pty/shutil 等全禁。
- **DANGEROUS_FUNCTIONS**：compile/eval/exec/globals/locals/__import__ 禁。
- **dunder 属性/方法**禁访问（`nodunder_getattr`）。
- **authorized_imports 树校验**：`check_import_authorized` 逐段走树，`*` 通配。
- **check_safer_result**：检查返回值是否为未授权模块/危险函数。
- **限制**：MAX_OPERATIONS / MAX_WHILE_ITERATIONS / MAX_EXECUTION_TIME_SECONDS(30s 线程超时，注释明确线程无法强杀)。
- **fix_final_answer_code**：regex 修 LLM 把 `final_answer` 当变量赋值的 bug（保留 `final_answer()` 函数调用）。

文档明确声明 `LocalPythonExecutor` **不是安全沙箱**，生产须配 E2B/Docker/Modal/Blaxel。

### 3.4 序列化与 Hub 生态

`to_dict/from_dict` 把 agent 序列化：工具存源码、prompt 存 yaml、managed agents 递归。`push_to_hub/from_hub` 让 agent 像模型一样在 Hub 分享。**managed agents** 实现多 agent 层级——agent 可作为工具被父 agent 调用。

---

## 四、数据流程与逻辑拓扑

### 4.1 mimoagent 数据流程：一条任务实例的完整生命周期

```mermaid
graph TD
    A[Dataset 行 instance] --> B[detect_dataset_type<br/>显式 dataset_type / image substring]
    B --> C[选 task image<br/>instance docker_image / dataset default / image_prefix]
    C --> D[构建 base backend<br/>local/docker/k8s/cube/modal]
    D --> E[create_from_registry<br/>包 dataset wrapper + 注入 reward_mode/judge]
    E --> F[factory.make_agent<br/>按 agent.type 选 18 个之一 lazy import]
    F --> G[注册 tool catalogue<br/>+ interceptor chain antihack]
    G --> H[构建 model<br/>protocol 选 chat/anthropic/responses]
    H --> I[agent.run task]
    I --> J{首次?}
    J -->|是| K[渲染 system + instance 模板]
    J -->|否 resume| L[追加 user message]
    K --> M[loop]
    L --> M
    M --> N[query: 步数检查→快照→model.query→快照→空响应检查→步数+1]
    N --> O{有 tool_calls?}
    O -->|无| P[返回 Idle 可 resume]
    O -->|有| Q[并行 execute: interceptor→tool→env]
    Q --> R{FormatError?}
    R -->|是| S[作为 user message 喂回 loop 继续]
    R -->|否| T[append observation truncate_middle]
    T --> M
    M -->|TerminatingException| U[返回 error status]
    P --> V[轨迹落盘 traj.json + agent_msgs/ + instance.log]
    V --> W[calculate_reward 模板方法]
    W --> X[git restore → capture diff → rubric judge → verifier → combine]
    X --> Y[reward_extra_info.json]
    Y --> Z[汇总 results.jsonl]
```

关键数据流特征：**编排层（batch runner）不在 agent 循环内**——它负责选实例、建环境、跑循环、记轨迹、算分，agent 循环本身只管"query→act→observe"。数据集 reward 在环境层而非 agent 层完成，agent 不感知评分。

### 4.2 mimoagent 逻辑拓扑：组件依赖关系

```mermaid
graph TD
    subgraph 编排层
        BR[batch runner / ray_batch]
    end
    subgraph Agent 层
        AG[BaseAgent run 骨架]
        DA[DefaultAgent step 实现]
        FACT[factory 18 type lazy]
        SUB[subagent explore/plan/general]
        BB[blackbox 适配器]
    end
    subgraph Model 层
        M[Model 适配器 chat/anthropic/responses]
    end
    subgraph Env 层
        BE[base backend docker/k8s/cube/modal]
        DW[dataset wrapper DeepSWE/ARVO/generic]
        RJ[rubric judge]
        GH[git_leak_prevention]
    end
    subgraph 工具层
        TR[ToolRegistry BaseTool/ToolOutput]
        AH[AntiHackGuard interceptor]
    end
    subgraph 横切
        CFG[config 4 块 agent/model/env/dataset]
        TRAJ[trajectory recorder]
        REWARD[reward calculator 模板方法]
    end

    BR --> AG
    BR --> M
    BR --> BE
    AG --> DA
    FACT --> DA
    FACT --> BB
    DA --> SUB
    DA --> TR
    DA --> AH
    DA --> M
    BE --> DW
    DW --> RJ
    DW --> GH
    BR --> CFG
    AG --> TRAJ
    DW --> REWARD
```

拓扑特征：**四层严格分离，依赖单向向下**。Agent 依赖 Model+Env+Tools，不依赖 Dataset（dataset 由编排层注入 env wrapper）。Tools 通过 ToolRegistry 注册，interceptor 链在 agent 内而非工具内——策略可插拔。Subagent 通过 `DA --> SUB` 实现，subagent 共享 env/model 但不共享 message list。

### 4.3 smolagents 数据流程：一条任务的完整生命周期

```mermaid
graph TD
    A[task string + images] --> B[memory.reset + system_prompt]
    B --> C[TaskStep 入 memory]
    C --> D{planning_interval 到点?}
    D -->|是| E[planning step summary_mode 去旧消息]
    D -->|否| F[action step]
    E --> F
    F --> G[model.generate 生成动作]
    G --> H{CodeAgent?}
    H -->|是| I[AST 解释器执行 Python 白名单]
    H -->|否| J[解析 JSON 工具调用]
    I --> K[观察结果 state 更新]
    J --> K
    K --> L{调 final_answer?}
    L -->|是| M[FinalAnswerStep 结束]
    L -->|否| N{到 max_steps?}
    N -->|是| O[provide_final_answer 单独 LLM 总结]
    N -->|否| F
    M --> P[RunResult output + steps + token_usage + timing]
    O --> P
```

关键数据流特征：**memory 是唯一状态源**——system prompt + steps 列表，每步带 timing/token_usage。动作解析失败（AgentError）记入 step.error 而非中断循环。max_steps 到顶仍走一次 `provide_final_answer` 给总结，不直接报错。

### 4.4 smolagents 逻辑拓扑：组件依赖关系

```mermaid
graph TD
    subgraph Agent 层
        MA[MultiStepAgent ReAct 骨架]
        CA[CodeAgent]
        TA[ToolCallingAgent]
    end
    subgraph Model 层
        MOD[Model generate / generate_stream]
    end
    subgraph 执行层
        PE[LocalPythonExecutor AST walker]
        RE[RemoteExecutor Docker/E2B/Modal/Blaxel]
    end
    subgraph 工具与记忆
        TL[Tool 集合 + managed agents]
        MEM[AgentMemory steps 列表]
        CB[step_callbacks CallbackRegistry]
    end
    subgraph 横切
        PT[prompt_templates jinja2]
        SER[serialization to_dict/from_dict/Hub]
        MON[Monitor token usage]
    end

    MA --> CA
    MA --> TA
    CA --> PE
    TA --> TL
    MA --> MOD
    PE --> TL
    MA --> MEM
    MA --> CB
    MA --> PT
    MA --> SER
    MA --> MON
    TL -.递归.-> MA
```

拓扑特征：**Agent 是中心枢纽**，Model/Tools/Memory/Callbacks 都挂在它上。CodeAgent 的 executor 依赖 tools + state + authorized_imports（独立于 agent 的执行沙箱）。managed agents 通过 `TL -.递归.-> MA` 实现多 agent 层级——agent 作为工具被父 agent 调用。serialization 把 agent 整体序列化（工具存源码、prompt 存 yaml），是 Hub 分享的基础。

### 4.5 两者数据流与拓扑的关键差异

| 维度 | mimoagent | smolagents |
|------|-----------|------------|
| 状态载体 | `agent.messages` 列表（chat 格式） | `memory.steps` 列表（typed MemoryStep） |
| 编排与循环 | 编排层在循环外，agent 循环只管 query→act→observe | agent 自身就是编排，run() 直接驱动循环 |
| 评分位置 | 环境层（dataset wrapper），agent 不感知 | 无内建评分，由用户事后读 RunResult |
| 动作执行 | 工具调用 → env.execute（远程容器） | 代码 → AST 解释器（进程内）或远程沙箱 |
| 扩展点 | interceptor 链（预分发策略）+ tool registry | step_callbacks（按 MemoryStep 类型）+ managed agents |
| 序列化 | trajectory 落盘（traj.json / agent_msgs） | to_dict/from_dict + Hub（agent 可分享） |
| subagent | 共享 env/model，不共享 message，无嵌套 | managed agents 递归，agent 作为工具被调用 |

---

## 五、核心框架各自优秀的地方（深度对比）

| 维度 | mimoagent 优秀 | smolagents 优秀 |
|------|---------------|----------------|
| 循环控制 | 三态退出语义清晰，Idle=可resume的控制流，NonTerminating/Terminating 异常分层——不浪费 rollout、不 destabilize 训练 | 生成器流式 + planning step + max_steps 到顶仍给总结——对通用任务更友好 |
| 动作表示 | 原生工具调用，与 Claude Code/Codex 真实 CLI 对齐，blackbox 可直接复用上游 scaffold | CodeAgent 用代码思考，30% 更少步骤、更强性能；一个解释器统一所有工具调用 |
| 安全模型 | 环境隔离（容器/pod/微VM）+ 可选 antihack 守卫——针对 reward hacking 做了 recall-first 正则，dummy 不暴露守卫 | AST 白名单解释器 + 外部沙箱——白名单机制精细，但明确承认本地非安全边界 |
| 上下文管理 | 模型决定 compaction + verbatim anchor + boundary 防复活 + truncate_middle 双重标记 + wrap-up hint 精确预算——长 SWE 任务不丢任务锚点 | planning step 重规划 + summary_mode 去旧消息——定期重规划比压缩更主动 |
| 扩展性 | blackbox 适配器装 pinned CLI 跑，detached exec 撑小时级会话——复用整个上游生态 | to_dict/from_dict + Hub——agent 像模型一样可分享可版本化，managed agents 多层级 |
| 工程化 | 批量 workers / 多 rollout / 数据集 reward / slice-shuffle-filter——为规模化 rollout 而生 | 单 agent run 为主 + CLI + Gradio UI——为快速原型和分享而生 |
| 工具系统 | ToolOutput/ToolException 区分（调用不可用 vs 操作失败），多模态 media 支持 | Tool 基类 + JSON Schema 自动生成，managed agents 作为工具 |
| 数据集 | 4 个数据集 + REWARD_MODES（auto/programmatic/rubric/both）+ git_leak_prevention + rubric judge——为评测而生 | 无内建数据集，用户自行定义 reward |

### 各自最聪明的一处

**mimoagent 最聪明**：antihack 守卫的"dummy observation + 不终止 rollout + metadata 为空"三连。它精准解决了 RL 训练里 reward hacking 的痛点——不是粗暴拒绝整条轨迹（会 destabilize 训练），而是让 hack 拿到一个无用的结果继续走，轨迹完整、奖励真实。6026 条轨迹调参的 recall-first 正则 + 两阶段 LLM judge 预留，是工程化安全守卫的范本。

**smolagents 最聪明**：`fix_final_answer_code` 这行 regex。LLM 常把 `final_answer` 当变量赋值（`final_answer = 42`）破坏工具调用，smolagents 用负向断言 regex 在执行前把它改成 `final_answer_variable`，同时保留 `final_answer()` 函数调用。一个小函数堵住一个高频 LLM 行为 bug，体现了对模型行为的深刻理解。

---

## 六、优点集合：可直接借鉴的设计清单

以下把两个项目的优点按**设计主题**归类，每个主题标注来源项目与可借鉴场景。

### 6.1 循环与状态管理

| # | 设计点 | 来源 | 做法 | 借鉴场景 |
|---|--------|------|------|----------|
| 1 | 三态退出语义 | mimoagent | Idle=控制流返回（非异常），可 resume；LimitsExceeded=预算耗尽；Error=终止。异常分 NonTerminating（喂回模型继续）/ Terminating（终止） | 任何需要可恢复长任务的 agent，避免"格式错误=整体失败"浪费 rollout |
| 2 | 每 agent 独立步数计数 | mimoagent | `_steps_taken` 而非全局 `model.n_calls`，避免 parent 耗尽预算后 subagent 第一步就超限 | 多 agent 层级 / subagent 场景 |
| 3 | usage block 差值计 token | mimoagent | `_last_request_tokens = usage[-1] - usage[-2]`，精确算本次请求 token，非字符估算/非累计值 | 需要按步判断上下文预算的场景 |
| 4 | 循环骨架与单步逻辑分离 | mimoagent | `BaseAgent.run()` 只拥有循环骨架，`step()` 由子类实现 | 想快速换 agent 实现而不改循环 |
| 5 | 空响应检查 | mimoagent | query() 检查 content/reasoning/tool_calls 全空 → 抛 LimitsExceeded，防止无效步继续 | 任何 ReAct 循环，防止模型返回空响应卡死 |
| 6 | 生成器流式 + planning step | smolagents | `_run_stream` 逐步 yield，`planning_interval` 定期重规划，`summary_mode` 去旧 planning 消息 | 通用 agent，需要可观察执行过程 + 主动重规划 |
| 7 | max_steps 到顶仍给总结 | smolagents | `provide_final_answer` 单独 LLM 调用总结历史，不直接报错 | 通用任务，预算耗尽时仍要产出可用结果 |
| 8 | typed memory steps | smolagents | ActionStep/PlanningStep/FinalAnswerStep，每步带 timing/token_usage，`step_callbacks` 按类型注册 | 需要逐步审计、回调、自定义监控的场景 |

### 6.2 动作表示与执行

| # | 设计点 | 来源 | 做法 | 借鉴场景 |
|---|--------|------|------|----------|
| 9 | 原生工具调用对齐真实 CLI | mimoagent | bash/read/write/edit 与 Claude Code/Codex 真实 CLI 对齐，blackbox 可直接复用上游 scaffold | SWE 任务，复用现有 CLI 生态 |
| 10 | 用代码思考（CodeAgent） | smolagents | 动作=Python 代码片段，工具调用=函数调用，比 JSON 少 30% 步骤、更强性能 | 通用 agent，让模型灵活组合工具 |
| 11 | AST 解释器白名单 | smolagents | 自写 AST walker，不用 exec/eval，DANGEROUS_MODULES/FUNCTIONS 禁，dunder 禁，authorized_imports 树校验 | 需要进程内代码执行且控制安全边界 |
| 12 | fix_final_answer_code | smolagents | regex 修 LLM 把 `final_answer` 当变量赋值的 bug，保留 `final_answer()` 函数调用 | 任何让模型写代码的 agent（高频 LLM 行为 bug） |
| 13 | 远程沙箱可插拔 | smolagents | LocalPythonExecutor / Docker / E2B / Modal / Blaxel，按需选执行后端 | 生产环境需隔离执行 |
| 14 | run_one 从不抛异常 | mimoagent | 每个调用恰好产生一个 outcome（成功 dict 或捕获异常对象），下游能为每个 call 发射 message | 并行工具调用，确保 1:1 对齐 |
| 15 | ToolOutput/ToolException 区分 | mimoagent | 调用不可用（参数错误/缺 context/传输失败）→ 抛异常；操作失败（文件不存在/超时）→ 返回 success=False | 需要区分"调用错误"和"操作失败"的 agent |

### 6.3 安全与防作弊

| # | 设计点 | 来源 | 做法 | 借鉴场景 |
|---|--------|------|------|----------|
| 16 | 执行前正则守卫 + dummy 返回 | mimoagent | antihack 执行前正则过滤，命中→返回 dummy observation（metadata 为空），不终止 rollout | RL 训练防 reward hacking，不 destabilize 训练 |
| 17 | recall-first 正则 + 两阶段 judge | mimoagent | stage1 regex（6026 条轨迹调参），stage2 LLM judge 确认意图 | 需要兼顾召回率与精确率的守卫 |
| 18 | 模式表按 tool→field 映射 | mimoagent | bash（command）和 path（file_path/pattern）两类字段，三种 schema 都覆盖，堵旁路 | 多工具 schema 的防护覆盖 |
| 19 | GIL 安全的无锁守卫 | mimoagent | compiled pattern 不可变，`blocks.append` 原子，无需锁 | 并行工具调用的守卫 |
| 20 | 策略/装饰两个 seam 分离 | mimoagent | interceptor（预分发策略，可短路 dummy）vs `_execute_tool`（只装饰真实结果），dummy 不被装饰暴露守卫 | 任何"拦截+装饰"并存的场景 |
| 21 | git_leak_prevention | mimoagent | hide（mv .git）/ strip（删未来 commit + verify）/ none 三种模式，reward 时 restore/re-hide | SWE 评测防 git 考古 |
| 22 | answer_leak_blocklist | mimoagent | 写 /etc/hosts 黑洞答案泄漏域名 | 防答案通过网络泄漏 |

### 6.4 上下文管理

| # | 设计点 | 来源 | 做法 | 借鉴场景 |
|---|--------|------|------|----------|
| 23 | 模型决定 compaction | mimoagent | 模型通过 Compact 工具调用决定，而非自动 token 阈值 | 长任务，让模型自主判断何时压缩 |
| 24 | verbatim user issue anchor | mimoagent | 重压缩后保留初始 user issue 原文，agent 不依赖 summary 保任务 | 任何 compaction 场景，防任务丢失 |
| 25 | compact boundary 防复活 | mimoagent | 重复压缩只总结"上次 summary + 新工作"，不复活已丢弃历史 | 多次压缩场景 |
| 26 | truncate_middle 双重标记 | mimoagent | 字符级中间截断（热路径性能）+ banner 警告 + inline marker，模型不幻觉连续文本 | 任何长 observation 截断 |
| 27 | wrap-up hint 精确预算 | mimoagent | usage block 差值判断 + budget 三级 fallback + after_step 注入，语义与 Compact 不同 | 上下文预算管理 |
| 28 | planning step 重规划 | smolagents | `planning_interval` 定期让模型重新规划，`summary_mode` 去旧 planning 消息 | 通用 agent，主动重规划比被动压缩更可控 |

### 6.5 扩展性与工程化

| # | 设计点 | 来源 | 做法 | 借鉴场景 |
|---|--------|------|------|----------|
| 29 | blackbox 适配器装 pinned CLI | mimoagent | 第三方 CLI 装进环境内跑，install-<name>.sh 装 pinned 版本或预构建 payload | 复用整个上游 CLI 生态，离线/镜像场景 |
| 30 | detached exec 撑长会话 | mimoagent | 命令在独立进程组跑，stdio 落远程文件，轮询 rc marker，可选 stall watchdog 杀进程组 | 小时级 harness，不等长连接 |
| 31 | 四层严格分离依赖单向 | mimoagent | Agent / Model / Env / Dataset 四层，依赖单向向下，agent 不依赖 Dataset（编排层注入） | 规模化 rollout，可独立替换任一层 |
| 32 | 批量 workers + 多 rollout | mimoagent | batch runner / ray_batch，slice-shuffle-filter，批量跑多实例 | 规模化评测 / 训练数据采集 |
| 33 | factory lazy import 18 type | mimoagent | `_AGENT_LOADERS` 存零参 importer，blackbox 可选依赖不强制加载，统一构造契约 | 多 agent 类型按需加载 |
| 34 | subagent 共享 env 不共享 message | mimoagent | subagent 共享 parent 的 env/model，不共享 message list，无嵌套（工具集排除 agent 工具） | 多 agent 协作，隔离内部交互 |
| 35 | to_dict/from_dict + Hub | smolagents | agent 序列化（工具存源码、prompt 存 yaml），push_to_hub/from_hub，agent 像模型一样分享 | 需要 agent 版本化、分享、社区共建 |
| 36 | managed agents 多层级 | smolagents | agent 作为工具被父 agent 调用，递归依赖 | 多 agent 层级协作 |
| 37 | step_callbacks 按类型注册 | smolagents | CallbackRegistry 按 MemoryStep 类型（ActionStep/PlanningStep）注册回调 | 需要逐步钩子（监控、审计、自定义逻辑） |
| 38 | REWARD_MODES 智能组合 | mimoagent | auto/programmatic/rubric/both，judge 先于 verifier（verifier 会 mutate testbed） | 需要程序化评分 + LLM 评分组合 |
| 39 | build_reset_test_files_cmd per-file | mimoagent | per-file 决策（base 有→restore，无→gold-added→unstage+rm），处理 agent 种植新文件 | 任何需要 reset test files 的评测场景 |

### 6.6 两者互补关系

mimoagent 的优点集中在**规模化 rollout + 防作弊 + 工程化**（16-27、29-34、38-39），smolagents 的优点集中在**通用性 + 代码执行 + 分享生态**（6-8、10-13、28、35-37）。做 agent 框架时：

- 需要规模化评测/训练采集 → 取 mimoagent 的四层分离、batch runner、antihack、detached exec、REWARD_MODES
- 需要通用 agent + 代码执行 → 取 smolagents 的 CodeAgent、AST 解释器、fix_final_answer_code、Hub 序列化
- 需要可恢复长任务 → 取 mimoagent 的三态退出 + resume
- 需要进程内代码执行安全 → 取 smolagents 的 AST 白名单 + 外部沙箱可插拔
- 需要防 reward hacking → 取 mimoagent 的 antihack（dummy + 不终止 + metadata 空）
- 需要 agent 分享/版本化 → 取 smolagents 的 to_dict/from_dict + Hub
- 需要 subagent 隔离 → 取 mimoagent 的共享 env 不共享 message + 无嵌套

---

## 七、易错点提示

| 项目 | 易错点 |
|------|--------|
| mimoagent | `model.n_calls` 是全局计数，subagent 第一步就超限——必须用每 agent 的 `_steps_taken`；并行 worker 不能共享 `copy_context`（`Context.run` 不可重入），只快照 log context；antihack dummy 必须走 interceptor 而非 `_execute_tool`，否则被装饰暴露守卫；`truncate_middle` 是字符级非 token 级（热路径性能），双重标记防止模型幻觉连续文本；`ToolException`（调用不可用）vs `success=False`（操作失败）必须区分，前者抛异常后者返回 ToolOutput；`_strip_future_commits` strip 失败必须 fallback 到 hide，否则未来 commit 泄漏；`build_reset_test_files_cmd` 必须 per-file（agent 可能创建新文件在 gold test_patch 要 ADD 的路径上，`git checkout base` 无法删除 base 中不存在的路径） |
| smolagents | `LocalPythonExecutor` 不是安全沙箱，生产必须配外部沙箱；`final_answer` 变量赋值 bug 需 `fix_final_answer_code` 预处理；线程超时无法强杀，后台线程仍跑 |

---

## 八、小结

| 指标 | 说明 |
|------|------|
| 三态 | mimoagent 退出语义（Idle/LimitsExceeded/Error） |
| AST | smolagents 代码执行方式（自写解释器） |
| 6026 | antihack 守卫调参轨迹数 |
| 30% | CodeAgent 比 JSON 工具调用少的步骤 |
| 18 | mimoagent agent type（5 native + 13 blackbox） |
| 4 | 数据集（arvo/deepswe/generic/opensource-code） |
| 3 | subagent preset（explore/plan/general-purpose） |
| 4 | REWARD_MODES（auto/programmatic/rubric/both） |

**mimoagent** 适合：要规模化跑 SWE 评测/采集训练轨迹、需要 reward hacking 防护、要复用 Claude Code/Codex 等上游 CLI 的场景。

**smolagents** 适合：要快速搭通用 agent、让 agent 用代码思考、需要 Hub 分享和序列化的场景。

两者不冲突——mimoagent 的 antihack 守卫和 detached exec 思路，可反哺任何做 RL rollout 的 agent 框架；smolagents 的 AST 解释器和 fix_final_answer_code 技巧，可借鉴到任何让模型写代码的 agent。
