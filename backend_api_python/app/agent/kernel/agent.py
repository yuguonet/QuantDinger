"""Native MiMo-Code non-Codex agent.

The core loop exposes MiMo's lowercase Bash/Read/Write/Edit/Grep/Glob/Task
catalogue with agent-local cwd/task state. ``actor.run`` and ``compact`` are
optional non-core controls; checkpoint/memory product features are outside
this RL agent.

Selected via ``agent.type: mimocode-agent`` in YAML.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .protocols import Environment, Model
from .antihack import AntiHackConfig, AntiHackGuard
from .errors import FormatError, TerminatingException
from .step import DefaultAgent, DefaultAgentConfig, _collect_tool_calls
from .context import (
    RETAINED_TOOL_PREFIX,
    build_summary_request_message,
    create_compact_boundary_message,
    create_compact_summary_message,
    format_compact_summary,
    is_compact_boundary_message,
    messages_for_compaction,
    original_user_issue_anchor_message,
    split_leading_system_messages,
)
from .tools import MIMOCODE_CORE_TOOL_NAMES, MimocodeToolRegistry
from .caps.state import new_tool_state
from .context import rough_token_count_estimation_for_messages


_CONTEXT_USAGE_BLOCK_RE = re.compile(r"\n*<context_usage>.*?</context_usage>\s*", re.S)


def _tool_names_by_call_id(messages: list) -> dict:
    """tool_call_id → 工具名（从 assistant.tool_calls 预扫；tool 消息自身不带工具名）。"""
    out: dict = {}
    for m in messages:
        if str(m.get("role") or "") != "assistant":
            continue
        for tc in (m.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = str(fn.get("name") or tc.get("name") or "")
            tid = str(tc.get("id") or "")
            if tid and name:
                out[tid] = name
    return out


def _recent_tool_tail(messages: list, keep: int, max_chars: int = 8000) -> list:
    """压缩后保留的「最近工具观测」快照（W-05，2026-12-26；同日改为**单条 user 只读块**）。

    保留的是最近 N 条工具输出**原文**（最新优先取、总量 ≤ max_chars），
    不再保留 assistant(tool_calls)+tool 的原样消息组。

    【为什么改（2026-12-26 13:18 实测 run）】
      · 原样保留的旧 assistant 工具调用会被模型**复读**并带同一 tool_call_id 重放
        （step 8 重放了 step 5/6/7 的 activate_tools/run_skill/compact，白跑一次 run_skill）；
      · tool 正文末尾的 `<context_usage>~36000/36044 (98%) Call compact…</context_usage>`
        是**当时的**用量快照，压缩后早已过期（实际 13.5k/36k=37%）——模型照它继续调
        compact ⇒ 与 no_progress 断路器（同参第 3 次起短路不执行）叠成死循环。
    所以：不保留 assistant tool_calls（模型无从复读/无从取 id）；页脚 `<context_usage>`
    一律剥掉（瞬时信号不得沉淀进历史）；`compact` 自身那轮跳过（压缩后无用）。
    角色用 user（不是 tool）：避免孤儿 tool 消息违反 wire 契约；grounding 语料侧以
    `RETAINED_TOOL_PREFIX` 识别这条快照并继续把原文计入本轮语料（W-05 本意不变）。
    `keep<=0` 或 `QD_COMPACT_KEEP_TOOL=0` ⇒ 返回 []，行为回到旧版（全丢）。
    """
    if keep <= 0 or not messages:
        return []
    names = _tool_names_by_call_id(messages)
    blocks: list = []          # [(工具名, 文本)]，收集时新→旧
    i = len(messages) - 1
    while i >= 0 and len(blocks) < keep:
        m = messages[i]
        role = str(m.get("role") or "")
        if role == "tool":
            i -= 1
            name = names.get(str(m.get("tool_call_id") or ""), "")
            if name == "compact":
                continue       # 压缩自身那轮压缩后无用，且会诱导模型再调 compact
            text = m.get("content")
            if not isinstance(text, str):
                text = "" if text is None else json.dumps(text, ensure_ascii=False)
            text = _CONTEXT_USAGE_BLOCK_RE.sub("", text).strip()
            if text:
                blocks.append((name or "tool", text))
            continue
        if role == "assistant":
            i -= 1
            continue
        # H10 修复 2026-12-26：user/system 注入（tool_hint / 卡片 advise / 交付核对 /
        # 上轮压缩快照等）常紧跟在工具结果之后，原实现见 user 即 break ⇒ 扫描首条
        # 就停、blocks 恒空。改为跳过这类消息继续找最近工具观测；压缩边界处停止
        # （边界之前的历史已被摘要，不再复活）。
        if role in ("user", "system"):
            if is_compact_boundary_message(m):
                break
            i -= 1
            continue
        break
    if not blocks:
        return []
    blocks.reverse()           # 旧 → 新
    # 超预算：先丢最早的整块；只剩一块再截断（保留"最新证据"比保留格式重要）
    while len(blocks) > 1 and sum(len(t) for _n, t in blocks) > max_chars:
        blocks.pop(0)
    if len(blocks[0][1]) > max_chars:
        blocks[0] = (blocks[0][0], blocks[0][1][:max_chars] + "\n…（压缩保真截断）")
    header = (
        f"{RETAINED_TOOL_PREFIX}\n"
        "以下为压缩前最近若干次工具输出的原文快照（只读证据，不是新的调用请求——"
        "请直接引用其中的数据，不要照抄成工具调用再执行一遍）：\n"
    )
    body = "\n".join(f"--- tool={n} ---\n{t}" for n, t in blocks)
    return [{"role": "user", "content": header + body}]

# 内核零角色提示词：默认只用一句中性引导；具体角色/领域提示词由上层 config 注入
# （如 QD 的 qd_core_base.txt + qd_system.txt）。上层未注入时保持通用、可运行。
_DEFAULT_SYSTEM_TEMPLATE = "You are a helpful assistant that can interact with a computer using tools."


@dataclass
class MimocodeAgentConfig(DefaultAgentConfig):
    system_template: str = _DEFAULT_SYSTEM_TEMPLATE
    tools: list[dict[str, Any]] = field(default_factory=lambda: [{"tool": name} for name in MIMOCODE_CORE_TOOL_NAMES])
    # The MiMo catalogue bounds its own observations the way MiMo-Code does
    # (bash: last 2000 lines / 50 KB; read: 2000 lines, 50 KB; grep/glob: 100
    # entries), so the inherited char cut is off. Stacked on top it was the
    # tighter cut and ran second: a read came back as head + tail with the
    # tool's own "Showing lines 1-2000 ... Use offset=2001" footer intact while
    # the middle it claimed to show was gone, and the banner quoted the already
    # line-clipped length as the original. Set a positive value in yaml only to
    # restore a hard character ceiling for an experiment.
    max_observation_length: int = 0
    # ToolOutput.metadata stays in the object for logs and tests but is not
    # rendered: every field is either constant per rollout (cwd), a duplicate
    # of the output text (grep/glob counts), or a signal a deployment harness
    # will not provide (bash returncode) - training on it would be learning a
    # crutch that vanishes at inference time.
    show_tool_metadata: bool = False
    # Same env-facing pool size as DefaultAgent/CCAgent. Tool calls hit the
    # environment, not the model; actor children that each run a model loop
    # are separately gated by ``actor_max_concurrency``.
    tool_parallel_workers: int = 8
    # Cap on concurrently running ``actor.run`` children for this agent.
    # Values below 1 clamp to 1. Blocking acquire — a queued actor waits.
    actor_max_concurrency: int = 1

    # Model-decided compaction (see mimoagent.compaction and the Compact tool).
    # The model frees context by calling Compact; these only size the usage
    # signal and the post-compaction history. No automatic threshold trigger.
    compaction_context_window: int = 1_000_000
    compaction_buffer_tokens: int = 10_000
    # Budget used as the denominator of the usage %. Defaults to
    # context_window - buffer when None.
    compaction_threshold_tokens: int | None = None
    # 压缩后保留的最近工具原文总字符预算（kernel 只提供默认；上层可按窗口派生覆盖）。
    compaction_tail_max_chars: int = 8000
    # Show the <context_usage> footer on tool results once usage crosses the
    # warn fraction, giving the model a concrete trigger for when to compact.
    show_context_usage: bool = True
    context_usage_warn_fraction: float = 0.8
    # Optional override for the summarization prompt's custom instructions.
    compaction_summary_prompt: str | None = None

    # Runtime anti-reward-hacking guard (see agents/antihack.py). Default-off: an
    # absent ``antihack:`` yaml block (or ``enabled: false``) is a strict no-op.
    antihack: Any = field(default_factory=AntiHackConfig)

    # 域工具 DI 通道（运行期字段）：``name(小写) -> BaseTool 子类``，由上层装配层
    # （如 QD 的 qd_tool_face）发现域工具后填入，经 ``_build_tool_registry`` 交给
    # ``MimocodeToolRegistry.from_config(..., extra_classes=)``。
    # ★ 不是 yaml 配置面、不序列化（不进任何 prompt/日志快照）；仅进程内装配使用。
    #   内核不认识这些名字，也不扫描上层目录——依赖方向恒为 app → kernel。
    extra_tool_classes: dict = field(default_factory=dict)


class MimocodeAgent(DefaultAgent):
    """Tool-calling agent over the MiMo-Code lowercase catalogue."""

    def __init__(
        self,
        model: Model,
        env: Environment,
        *,
        config_class: Callable = MimocodeAgentConfig,
        **kwargs,
    ):
        super().__init__(model, env, config_class=config_class, **kwargs)
        # Anti-hack guard as an action interceptor: a flagged call returns the
        # dummy from execute_action and never reaches _execute_tool.
        # 规则与扫描面均为上层策略（runtime/antihack.py 注入），内核不认工具名。
        self.antihack = AntiHackGuard(self.config.antihack)
        self.add_action_interceptor(self.antihack)
        # Model-decided compaction state. The Compact tool sets
        # ``_compact_requested`` (and optional ``_compact_instructions``); the
        # next ``query()`` performs the summarize-and-rebuild and increments
        # ``_compact_count``. Deferring to ``query()`` keeps the Compact tool
        # call paired with its tool response (see tools/cc/compact.py).
        self._compact_requested: bool = False
        self._compact_instructions: str | None = None
        self._compact_count: int = 0
        # Runtime state belongs to this agent/context, not the shared Environment.
        env_config = getattr(env, "config", None)
        self.tool_state: dict[str, Any] = new_tool_state(getattr(env_config, "cwd", "") or "")
        # Per-agent gate for actor children. ActorTool acquires this before
        # spawning a child so concurrent actor.run calls (possible once
        # tool_parallel_workers > 1) cannot stampede the inference service.
        self.actor_semaphore = threading.Semaphore(max(1, int(self.config.actor_max_concurrency)))

    def _build_tool_registry(self) -> MimocodeToolRegistry:
        # The MiMo registry is separate so its lowercase protocol can evolve
        # without changing the CC catalogue.
        # extra_tool_classes：上层注入的域工具（内核零认知），见配置字段注释。
        return MimocodeToolRegistry.from_config(
            self.config.tools, extra_classes=self.config.extra_tool_classes)

    def get_tool_context(self) -> dict[str, Any]:
        """Add MiMo's replayable per-agent state to the shared tool context."""
        return super().get_tool_context() | {"state": self.tool_state}

    def _parse_tool_call(self, call: dict) -> dict:
        """Enforce the advertised schema: a required or mistyped argument is a
        FormatError (counted in ``tool_call_errors``) instead of a silent pass."""
        action = super()._parse_tool_call(call)
        schema = self.tool_registry.get(action["tool"]).get_function_parameters()
        problem = _schema_violation(action["params"], schema)
        if problem:
            raise FormatError(f"Invalid arguments for tool '{action['tool']}': {problem}")
        return action

    # --- step: stray <tool_call> detection --------------------------------------

    def step(self) -> dict | None:
        response = self.query()
        tool_calls = _collect_tool_calls(response)

        if not tool_calls:
            stray = _extract_stray_tool_call(response.get("content") or "")
            if stray is not None:
                # Model emitted a <tool_call> block that the upstream parser
                # didn't surface as a structured tool_call (typically: SGLang
                # detector dropped an unknown tool name into normal_text and
                # the env-var forward gate didn't fire). Raise FormatError so
                # the base loop appends a user-message correction and the
                # rollout continues — same teaching signal the model gets when
                # it calls a known-but-bad-args tool.
                available = self.tool_registry.list_tools()
                self.tool_call_errors.append(True)
                raise FormatError(f"Unknown tool '{stray}'. Available tools: {available}")
            self.tool_call_errors.append(False)
            return None  # → base loop returns ("Idle", last assistant text)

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

    def _execute_tool(self, action: dict) -> dict:
        """Attach the current agent-local cwd to every real tool result.

        Only real results are wrapped: the anti-hack interceptor returns the
        dummy from ``execute_action`` before reaching here, so a blocked call
        keeps its empty metadata and can't be told apart from an ordinary failure.
        """
        result = super()._execute_tool(action)
        result.setdefault("metadata", {}).setdefault("cwd", self.tool_state.get("cwd", ""))
        return result

    # --- compaction ---------------------------------------------------------------

    def query(self) -> dict:
        if self._compact_requested:
            # Compaction was requested by a Compact tool call on the previous
            # step. Run it now — the Compact assistant+tool round is fully
            # formed in ``self.messages``, so summarizing and rebuilding here
            # leaves no orphaned tool call.
            self._do_compact()
            self._compact_requested = False
            self._compact_instructions = None
        return super().query()

    def compaction_budget_tokens(self) -> int:
        """Token budget used as the denominator for the context-usage signal."""
        if self.config.compaction_threshold_tokens is not None:
            return max(1, int(self.config.compaction_threshold_tokens))
        return max(1, self.config.compaction_context_window - self.config.compaction_buffer_tokens)

    def _do_compact(self) -> None:
        """Summarize history so far and replace it with [system…, boundary, anchor, summary].

        Best-effort: if the summarizer returns no usable summary, history is
        left untouched so the model can keep working (or retry compaction).
        """
        slice_ = messages_for_compaction(self.messages)
        instructions = self.config.compaction_summary_prompt or self._compact_instructions
        request = build_summary_request_message(instructions)
        pre_tokens = rough_token_count_estimation_for_messages(self.messages)
        try:
            # Plain-text summary turn: no tools/tool_choice, unlike a normal
            # step (see get_model_query_kwargs) so the model can't try to call
            # a tool during summarization.
            response = self.model.query([*slice_, request])
        except Exception as e:
            self.logger.warning(f"Compaction model query failed; keeping history. {e}")
            return
        summary = format_compact_summary(self._text_of(response))
        if not summary:
            self.logger.warning("Compaction produced an empty summary; keeping history.")
            return

        system_messages, _ = split_leading_system_messages(self.messages)
        anchor_msg = original_user_issue_anchor_message(self.messages)
        boundary = create_compact_boundary_message(compact_count=self._compact_count, pre_tokens=pre_tokens)
        summary_msg = create_compact_summary_message(summary)
        # W-05 压缩保真（2026-12-26）：摘要之后保留最近 N 条工具观测**原文**（单条只读
        # user 快照，见 _recent_tool_tail）。原实现把 tool 消息全丢 ⇒ 压缩后数字溯源
        # 语料为空（grounding 误拦）、<path> 锚点丢失（重复取数）；同日修正：不再原样
        # 保留 assistant(tool_calls) 组（会被模型复读重放）与页脚 <context_usage>（过期信号）。
        try:
            from ..agent_config import BudgetConfig
            keep = int(BudgetConfig.from_env().compact_keep_tool)
        except Exception:
            keep = int(os.getenv("QD_COMPACT_KEEP_TOOL", "6") or "6")
        tail_chars = int(getattr(self.config, "compaction_tail_max_chars", 8000) or 8000)
        recent = _recent_tool_tail(self.messages, keep, max_chars=tail_chars)
        # Reassigning self.messages bypasses add_message's file dump; write the
        # injected messages through it so the on-disk transcript records the cut.
        compacted_messages = [*system_messages, boundary]
        if anchor_msg is not None:
            compacted_messages.append(anchor_msg)
        compacted_messages.append(summary_msg)
        compacted_messages.extend(recent)
        self.messages = compacted_messages
        self._compact_count += 1
        if self.msg_path:
            self._append_msg_to_file(boundary)
            if anchor_msg is not None:
                self._append_msg_to_file(anchor_msg)
            self._append_msg_to_file(summary_msg)
            for _m in recent:
                self._append_msg_to_file(_m)
        self.logger.info(
            f"Compacted conversation (#{self._compact_count}): ~{pre_tokens} tokens -> summary "
            f"({len(self.messages)} messages retained)."
        )

    @staticmethod
    def _text_of(message: dict) -> str:
        """Plain-text content of a message dict (handles list-of-parts content)."""
        content = message.get("content")
        if isinstance(content, list):
            parts = []
            for piece in content:
                if isinstance(piece, dict):
                    parts.append(piece.get("text") or piece.get("content") or "")
                else:
                    parts.append(str(piece))
            return "".join(parts)
        return content or ""

    # --- observation formatting -----------------------------------------------

    def _format_observation(self, output: dict) -> str:
        return super()._format_observation(output) + self._context_usage_footer()

    def _context_usage_footer(self) -> str:
        """A <context_usage> note nudging the model to Compact, shown only once
        usage crosses the warn fraction so normal turns stay clean.

        Appended after truncation so it survives, and so the model gets a live
        pressure signal it can learn to act on during RL. Suppressed when the
        agent has no Compact tool (e.g. subagents) — the nudge would be moot."""
        if not self.config.show_context_usage or "compact" not in self.tool_registry.tools:
            return ""
        budget = self.compaction_budget_tokens()
        used = rough_token_count_estimation_for_messages(self.messages)
        if used < self.config.context_usage_warn_fraction * budget:
            return ""
        pct = round(100 * used / budget)
        return (
            f"\n\n<context_usage>~{used} / ~{budget} tokens ({pct}%). "
            f"Call compact to summarize history and free context.</context_usage>"
        )


_STRAY_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)

# JSON Schema scalar/container types -> accepted Python types. bool is excluded
# from the numeric types on purpose (it is an int subclass).
_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


def _schema_violation(params: dict, schema: dict) -> str | None:
    """First top-level ``required`` / ``type`` violation of ``params`` against ``schema``, else None."""
    for key in schema.get("required", ()):
        if key not in params:
            return f"missing required parameter '{key}'"
    for key, spec in schema.get("properties", {}).items():
        if key not in params:
            continue
        expected = _JSON_TYPES.get(spec.get("type", ""))
        value = params[key]
        if expected and (not isinstance(value, expected) or (isinstance(value, bool) and bool not in expected)):
            return f"parameter '{key}' must be of type {spec['type']}, got {type(value).__name__}"
    return None


def _extract_stray_tool_call(content: str) -> str | None:
    """Return the tool name from a stray ``<tool_call>`` block in assistant text.

    SGLang's ``mimo_detector`` re-injects unparseable / unknown-tool blocks
    back into ``normal_text`` (mimo_detector.py:175-178). The verl router's
    ``ToolCallTextFilter`` (black_box_router.py:28-83) usually strips these
    out of the streamed content, but on any path that bypasses that filter
    (non-streaming endpoint, future refactor, direct serving) the raw block
    can survive into ``message.content``. This helper detects it so the
    agent can emit a feedback turn instead of silently exiting idle.

    Returns:
        - the function name (e.g. ``"TodoWrite"``) when the block parses,
        - ``"<unparseable>"`` when a block exists but the JSON inside is
          malformed or missing a ``name`` field,
        - ``None`` when no block is present.
    """
    if "<tool_call>" not in content:
        return None
    m = _STRAY_TOOL_CALL_RE.search(content)
    if not m:
        return "<unparseable>"
    body = m.group(1).strip()
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return "<unparseable>"
    if isinstance(parsed, dict):
        name = parsed.get("name")
        if isinstance(name, str) and name:
            return name
    return "<unparseable>"
