from __future__ import annotations

from .kernel_log import get_logger

"""Character-based middle truncation for tool observations.

This is the truncation point for the default and CC catalogues: individual
tools return their full output and ``DefaultAgent._emit_outcome`` runs it
through :func:`truncate_middle` before the tool message is appended. Those
tools must not pre-truncate — a partial output silently clipped by a tool
would then look complete to the model.

A catalogue that budgets its own output is the exception, not a second cut on
top of this one. The Codex tools cap in tokens the way codex-rs does, so
``CodexAgentConfig`` sets ``max_observation_length`` to 0 to disable this
function outright. Stacking both was worse than either alone: whichever cut
ran second kept the head and tail of an already-clipped string, deleting the
first cut's marker from the middle and then reporting the clipped length as if
it were the original.

Character-based on purpose: tokenizer-based truncation encodes/decodes the
whole observation per tool call, which is far too expensive for a hot path
that runs on every tool response. Chars are a good-enough proxy and free.

The truncation must be unmissable. A model that doesn't notice the cut treats
the spliced text as contiguous and hallucinates about the missing middle, so
the output gets a loud banner up front (with re-read advice) AND an inline
marker at the exact cut point. The advice names no tool or parameter: this
function serves every catalogue (bashonly has no read tool at all, and the
range parameter is ``view_range`` in one catalogue and ``offset``/``limit`` in
another), so a concrete hint is wrong for most of them.
"""


_NOTICE_TEMPLATE = """\
[TRUNCATION WARNING] The tool output below is INCOMPLETE: it was {total} characters, exceeding the {max_chars}-character limit, so the MIDDLE was cut out. Only the first {head} and last {tail} characters are kept; {omitted} characters are missing at the point marked [...OUTPUT OMITTED...]. Do NOT assume the text is contiguous across that marker. If you need the omitted part, make a narrower request instead (read only the relevant line range, or filter / paginate the command output) rather than repeating the same call.

"""

_CUT_MARKER_TEMPLATE = """

[...OUTPUT OMITTED: {omitted} characters truncated from the middle ({total} total, kept first {head} + last {tail}). The text below resumes near the END of the output...]

"""


def truncate_middle(text: str, max_chars: int) -> str:
    """Keep the first and last ``max_chars // 2`` characters of ``text``.

    Returns ``text`` unchanged when it fits. When it doesn't, the result is a
    warning banner + head + inline cut marker + tail (the banner/marker are on
    top of the ``max_chars`` content budget).
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = max_chars // 2
    tail = max_chars - head
    omitted = len(text) - head - tail
    fields = {
        "total": len(text),
        "max_chars": max_chars,
        "head": head,
        "tail": tail,
        "omitted": omitted,
    }
    return _NOTICE_TEMPLATE.format(**fields) + text[:head] + _CUT_MARKER_TEMPLATE.format(**fields) + text[-tail:]


"""Rough, tokenizer-free message size estimation.

Used to drive the context-usage signal shown to the model (see the
``<context_usage>`` footer), the pre-compaction token count recorded on the
compact boundary, and QD's turn-boundary compaction threshold. Deliberately
not a real tokenizer — it runs on the whole history every step — but it must be
**CJK-aware**: a bare ``len(text) / 4`` counts every Chinese character as a
quarter token, underestimating Chinese-heavy histories by 3~4x（2026-12-19 实测
登记）。低估的代价不是显示难看：用量 footer 会把快满的窗口说成几乎空闲，
轮界压缩也迟迟不触发 —— 正是它本该防的溢出。

口径（单一事实源，改这里就够）：
  · CJK 字符（含全角标点）：1 字符 ≈ 1 token（中文 BPE 实测 0.6~1.0 token/字符，
    取上限防低估 —— 低估会溢出，高估只多压一次）；
  · 其余字符：4 字符/token（英文/JSON/代码的既有口径，本次不动）；
  · 权威用量仍是模型 usage block（`kernel/loop.py::_last_request_tokens`），
    本函数只服务"历史有多大"这类拿不到 usage 的场合。
"""

import json
import re
from collections.abc import Mapping, Sequence
from math import floor
from typing import Any

MEDIA_BLOCK_TOKEN_ESTIMATE = 2000

# CJK 判定：部首、CJK 标点、假名、扩展 A、基本区、兼容表意、全角/半角形式。
_CJK_CHAR_RE = re.compile(
    r"[\u2e80-\u2eff\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf"
    r"\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]"
)
# CJK 每字符 token 数（见模块头口径）。
_CJK_TOKENS_PER_CHAR = 1.0
# 非 CJK 字符每 token 的字符数。
_NON_CJK_CHARS_PER_TOKEN = 4.0


def rough_token_count_estimation(content: str, bytes_per_token: float = 4) -> int:
    """Estimate token count, CJK-aware.

    Args:
        content: 待估文本。
        bytes_per_token: **非 CJK** 字符的"字符/token"口径。形参名是历史遗留
            （原本按 UTF-8 字节理解），实为字符口径；CJK 字符恒按
            ``_CJK_TOKENS_PER_CHAR`` 计，不受此参数影响。
    """
    if bytes_per_token <= 0:
        raise ValueError("bytes_per_token must be greater than 0")
    if not content:
        return 0
    # 纯 ASCII（英文/JSON/代码工具输出）走原口径，零额外开销。
    if content.isascii():
        return floor(len(content) / bytes_per_token + 0.5)
    cjk = sum(1 for _ in _CJK_CHAR_RE.finditer(content))
    other = len(content) - cjk
    return floor(cjk * _CJK_TOKENS_PER_CHAR + other / bytes_per_token + 0.5)


def rough_token_count_estimation_for_messages(messages: Sequence[Mapping[str, Any]]) -> int:
    """Estimate the token footprint of a whole ``messages`` list."""
    return sum(rough_token_count_estimation_for_message(message) for message in messages)


def rough_token_count_estimation_for_message(message: Mapping[str, Any]) -> int:
    message_type = message.get("type") or message.get("role")
    total_tokens = 0

    if message_type in {"assistant", "user", "system", "tool", "message"} and message.get("content"):
        total_tokens += rough_token_count_estimation_for_content(message.get("content"))

    # Native Responses items do not carry chat ``role``/``content`` fields for
    # function calls and their outputs. Count their serialized arguments so
    # Codex native compaction still triggers on tool-heavy histories.
    if message_type in {"function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output"}:
        total_tokens += rough_token_count_estimation(_json_stringify(message))

    if message.get("tool_calls"):
        total_tokens += rough_token_count_estimation(_json_stringify(message.get("tool_calls")))

    if message.get("reasoning_content"):
        total_tokens += rough_token_count_estimation_for_content(message.get("reasoning_content"))

    if message.get("thinking_blocks"):
        total_tokens += rough_token_count_estimation_for_content(message.get("thinking_blocks"))

    # Native Responses reasoning items may carry the replayable reasoning seal
    # directly on the item. It is resent on every later turn, so include its
    # serialized size when deciding whether Codex history needs compaction.
    if message.get("encrypted_content"):
        total_tokens += rough_token_count_estimation(str(message.get("encrypted_content")))

    return total_tokens


def rough_token_count_estimation_for_content(content: Any) -> int:
    if not content:
        return 0
    if isinstance(content, str):
        return rough_token_count_estimation(content)
    if _is_sequence_but_not_text(content):
        return sum(rough_token_count_estimation_for_block(block) for block in content)
    return rough_token_count_estimation_for_block(content)


def rough_token_count_estimation_for_block(block: Any) -> int:
    if not block:
        return 0
    if isinstance(block, str):
        return rough_token_count_estimation(block)
    if not isinstance(block, Mapping):
        return rough_token_count_estimation(_json_stringify(block))

    block_type = block.get("type")
    if block_type in {"text", "input_text", "output_text"}:
        return rough_token_count_estimation(str(block.get("text") or ""))
    if block_type in {"image", "image_url", "input_image", "document"}:
        return MEDIA_BLOCK_TOKEN_ESTIMATE
    if block_type == "tool_result":
        return rough_token_count_estimation_for_content(block.get("content"))
    if block_type == "tool_use":
        return rough_token_count_estimation(str(block.get("name") or "") + _json_stringify(block.get("input") or {}))
    if block_type == "thinking":
        return rough_token_count_estimation(str(block.get("thinking") or ""))
    if block_type == "redacted_thinking":
        return rough_token_count_estimation(str(block.get("data") or ""))

    return rough_token_count_estimation(_json_stringify(block))


def _is_sequence_but_not_text(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray)


def _json_stringify(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str)


"""Tolerant kwargs → config-dataclass construction.

Configs come from user-edited yaml that often outlives the code (old keys like
``cost_limit`` linger in launch scripts and override-config blobs). Unknown
keys should be warned about and dropped, not crash the run with a TypeError.
"""

import dataclasses



def filter_dataclass_kwargs(config_class: type, kwargs: dict) -> dict:
    """Return ``kwargs`` restricted to ``config_class``'s dataclass fields.

    Warns (once per call) about any dropped keys so yaml typos stay visible.
    If ``config_class`` is not a dataclass, returns ``kwargs`` unchanged.
    """
    if not dataclasses.is_dataclass(config_class):
        return kwargs
    valid = {f.name for f in dataclasses.fields(config_class)}
    dropped = sorted(set(kwargs) - valid)
    if dropped:
        get_logger().warning(f"Ignoring config keys not accepted by {config_class.__name__}: {dropped}")
    return {k: v for k, v in kwargs.items() if k in valid}


"""Prompt helpers for conversation compaction."""


NO_TOOLS_PREAMBLE = """CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.

- Do NOT use Read, Bash, Grep, Glob, Edit, Write, or ANY other tool.
- You already have all the context you need in the conversation above.
- Tool calls will be rejected and will waste your only turn.
- Your entire response must be plain text: an <analysis> block followed by a <summary> block.

"""

DETAILED_ANALYSIS_INSTRUCTION_BASE = """Before providing your final summary, wrap your analysis in <analysis> tags to organize your thoughts and ensure you've covered all necessary points. In your analysis process:

1. Chronologically analyze each message and section of the conversation. For each section thoroughly identify:
   - The user's explicit requests and intents
   - Your approach to addressing the user's requests
   - Key decisions, technical concepts and code patterns
   - Specific details like:
     - file names
     - full code snippets
     - function signatures
     - file edits
   - Errors that you ran into and how you fixed them
   - Pay special attention to specific user feedback that you received, especially if the user told you to do something differently.
2. Double-check for technical accuracy and completeness, addressing each required element thoroughly."""


BASE_COMPACT_PROMPT = f"""Your task is to create a detailed summary of the conversation so far, paying close attention to the user's explicit requests and your previous actions.
This summary should be thorough in capturing technical details, code patterns, and architectural decisions that would be essential for continuing development work without losing context.

{DETAILED_ANALYSIS_INSTRUCTION_BASE}

Your summary should include the following sections:

1. Primary Request and Intent: Capture all of the user's explicit requests and intents in detail
2. Key Technical Concepts: List all important technical concepts, technologies, and frameworks discussed.
3. Files and Code Sections: Enumerate specific files and code sections examined, modified, or created. Pay special attention to the most recent messages and include full code snippets where applicable and include a summary of why this file read or edit is important.
4. Errors and fixes: List all errors that you ran into, and how you fixed them. Pay special attention to specific user feedback that you received, especially if the user told you to do something differently.
5. Problem Solving: Document problems solved and any ongoing troubleshooting efforts.
6. All user messages: List ALL user messages that are not tool results. These are critical for understanding the users' feedback and changing intent.
7. Pending Tasks: Outline any pending tasks that you have explicitly been asked to work on.
8. Current Work: Describe in detail precisely what was being worked on immediately before this summary request, paying special attention to the most recent messages from both user and assistant. Include file names and code snippets where applicable.
9. Optional Next Step: List the next step that you will take that is related to the most recent work you were doing. IMPORTANT: ensure that this step is DIRECTLY in line with the user's most recent explicit requests, and the task you were working on immediately before this summary request. If your last task was concluded, then only list next steps if they are explicitly in line with the users request. Do not start on tangential requests or really old requests that were already completed without confirming with the user first.
                       If there is a next step, include direct quotes from the most recent conversation showing exactly what task you were working on and where you left off. This should be verbatim to ensure there's no drift in task interpretation.

Here's an example of how your output should be structured:

<example>
<analysis>
[Your thought process, ensuring all points are covered thoroughly and accurately]
</analysis>

<summary>
1. Primary Request and Intent:
   [Detailed description]

2. Key Technical Concepts:
   - [Concept 1]
   - [Concept 2]
   - [...]

3. Files and Code Sections:
   - [File Name 1]
      - [Summary of why this file is important]
      - [Summary of the changes made to this file, if any]
      - [Important Code Snippet]
   - [File Name 2]
      - [Important Code Snippet]
   - [...]

4. Errors and fixes:
    - [Detailed description of error 1]:
      - [How you fixed the error]
      - [User feedback on the error if any]
    - [...]

5. Problem Solving:
   [Description of solved problems and ongoing troubleshooting]

6. All user messages:
    - [Detailed non tool use user message]
    - [...]

7. Pending Tasks:
   - [Task 1]
   - [Task 2]
   - [...]

8. Current Work:
   [Precise description of current work]

9. Optional Next Step:
   [Optional Next step to take]

</summary>

</example>

Please provide your summary based on the conversation so far, following this structure and ensuring precision and thoroughness in your response.

There may be additional summarization instructions provided in the included context. If so, remember to follow these instructions when creating the above summary. Examples of instructions include:
<example>
## Compact Instructions
When summarizing the conversation focus on typescript code changes and also remember the mistakes you made and how you fixed them.
</example>

<example>
# Summary instructions
When you are using compact - please focus on test output and code changes. Include file reads verbatim.
</example>
"""

NO_TOOLS_TRAILER = """

Remember: respond with TEXT ONLY. Do NOT call tools.
"""

CODEX_SUMMARIZATION_PROMPT = """You are performing a CONTEXT CHECKPOINT COMPACTION. Create a handoff summary for another LLM that will resume the task.

Include:
- Current progress and key decisions made
- Important context, constraints, or user preferences
- What remains to be done (clear next steps)
- Any critical data, examples, or references needed

Be concise, structured, and focused on helping the next LLM seamlessly continue the work."""


def build_compact_prompt(custom_instructions: str | None = None) -> str:
    """Build the one-turn summarization prompt used by compaction."""
    prompt = NO_TOOLS_PREAMBLE + BASE_COMPACT_PROMPT
    if custom_instructions and custom_instructions.strip():
        prompt += f"\n\nAdditional Instructions:\n{custom_instructions.strip()}"
    return prompt + NO_TOOLS_TRAILER


def build_codex_compact_prompt(custom_instructions: str | None = None) -> str:
    prompt = CODEX_SUMMARIZATION_PROMPT
    if custom_instructions and custom_instructions.strip():
        prompt += f"\n\nAdditional Instructions:\n{custom_instructions.strip()}"
    return prompt


def format_compact_summary(raw: str) -> str:
    """Remove private analysis and normalize the summary text stored in history."""
    formatted = re.sub(r"<analysis>[\s\S]*?</analysis>", "", raw or "", flags=re.IGNORECASE)
    match = re.search(r"<summary>([\s\S]*?)</summary>", formatted, flags=re.IGNORECASE)
    if match:
        formatted = match.group(1).strip()
    formatted = re.sub(r"\n\n+", "\n\n", formatted)
    return formatted.strip()


"""Message-surgery helpers for model-decided conversation compaction.

These build the slice of history to summarize and the rebuilt history that
replaces it. The rebuilt history keeps a verbatim initial user issue anchor so
the resumed agent does not depend on the summary to preserve the task. The
trigger is a model tool call (see ``tools/compact.py``); there is no automatic
token-threshold or reactive-on-error compaction here.
"""


import time


COMPACT_BOUNDARY_PREFIX = "[compact boundary]"
COMPACT_SUMMARY_PREFIX = "[compact summary]"
COMPACT_ORIGINAL_USER_ISSUE_PREFIX = "[original user issue]"
# 压缩后保留的「最近工具输出原文」快照（W-05，2026-12-26 改为单条 user 消息）。
# 【为什么不是 assistant(tool_calls)+tool 原样保留】见 kernel/agent._recent_tool_tail：
# 旧 assistant 工具调用会被模型原样复读并带着同一 tool_call_id 重放；tool 正文里的
# `<context_usage>` 页脚是过期用量信号会被模型当真。改单条只读快照后，
# grounding 语料侧用这个前缀识别并继续把原文算进本轮语料（W-05 本意不变）。
RETAINED_TOOL_PREFIX = "[compacted tool outputs]"
CODEX_SUMMARY_PREFIX = (
    "Another language model started to solve this problem and produced a summary of its thinking process. "
    "You also have access to the state of the tools that were used by that language model. Use this "
    "to build on the work that has already been done and avoid duplicating work. Here is the summary produced "
    "by the other language model, use the information in this summary to assist with your own analysis:"
)


def is_codex_summary_message(message: dict) -> bool:
    """Return whether a user message is an installed Codex handoff summary."""
    return message.get("role") == "user" and str(message.get("content") or "").startswith(CODEX_SUMMARY_PREFIX)


def is_compact_boundary_message(message: dict) -> bool:
    return message.get("role") == "user" and str(message.get("content") or "").startswith(COMPACT_BOUNDARY_PREFIX)


def is_compact_summary_message(message: dict) -> bool:
    return message.get("role") == "user" and str(message.get("content") or "").startswith(COMPACT_SUMMARY_PREFIX)


def is_retained_tool_message(message: dict) -> bool:
    """压缩后保留的工具观测快照（只读证据块；不是 tool 角色，见 RETAINED_TOOL_PREFIX）。"""
    return message.get("role") == "user" and str(message.get("content") or "").startswith(RETAINED_TOOL_PREFIX)


def is_original_user_issue_anchor_message(message: dict) -> bool:
    return message.get("role") == "user" and str(message.get("content") or "").startswith(
        COMPACT_ORIGINAL_USER_ISSUE_PREFIX
    )


def create_original_user_issue_anchor_message(message: dict) -> dict:
    """Return a user message that preserves the initial issue verbatim."""
    if is_original_user_issue_anchor_message(message):
        return dict(message)

    content = message.get("content") or ""
    if not isinstance(content, str):
        content = str(content)

    return {
        "role": "user",
        "content": (
            f"{COMPACT_ORIGINAL_USER_ISSUE_PREFIX}\n"
            "The initial user issue is preserved verbatim below as a stable task anchor across compaction.\n\n"
            "<original_user_issue>\n"
            f"{content.strip()}\n"
            "</original_user_issue>"
        ),
    }


def original_user_issue_anchor_message(messages: list[dict]) -> dict | None:
    """Find the initial user issue and return it as a compaction anchor."""
    _, conversation = split_leading_system_messages(messages)
    for message in conversation:
        if message.get("role") != "user":
            continue
        if is_compact_boundary_message(message) or is_compact_summary_message(message):
            continue
        return create_original_user_issue_anchor_message(message)
    return None


def get_messages_after_last_compact_boundary(messages: list[dict]) -> list[dict]:
    """Return messages after the newest compact boundary.

    This excludes the boundary itself and keeps the previous compact summary plus
    post-compact conversation, which makes repeated compaction summarize the last
    summary and new work instead of resurrecting already discarded history.
    """
    for index in range(len(messages) - 1, -1, -1):
        if is_compact_boundary_message(messages[index]):
            return messages[index + 1 :]
    return list(messages)


def split_leading_system_messages(messages: list[dict]) -> tuple[list[dict], list[dict]]:
    split_index = 0
    while split_index < len(messages) and messages[split_index].get("role") == "system":
        split_index += 1
    return list(messages[:split_index]), list(messages[split_index:])


def messages_for_compaction(messages: list[dict]) -> list[dict]:
    """Build the slice handed to the summarizer: system messages + the
    conversation since the last compact boundary."""
    system_messages, conversation = split_leading_system_messages(messages)
    visible_conversation = get_messages_after_last_compact_boundary(conversation)
    return [*system_messages, *visible_conversation]


def create_compact_boundary_message(*, compact_count: int, pre_tokens: int) -> dict:
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    return {
        "role": "user",
        "content": (
            f"{COMPACT_BOUNDARY_PREFIX}\n"
            f"trigger: model\n"
            f"compact_count: {compact_count}\n"
            f"pre_compact_estimated_tokens: {pre_tokens}\n"
            f"created_at: {timestamp}\n"
            "Conversation history before this point was compacted into the following summary."
        ),
    }


def create_compact_summary_message(summary: str) -> dict:
    content = (
        f"{COMPACT_SUMMARY_PREFIX}\n"
        "<compact_summary>\n"
        f"{summary.strip()}\n"
        "</compact_summary>\n\n"
        "Continue the task from this summary. If details from before compaction are missing, "
        "state the gap before relying on them."
    )
    return {"role": "user", "content": content}


def build_summary_request_message(custom_instructions: str | None = None) -> dict:
    return {"role": "user", "content": build_compact_prompt(custom_instructions)}


def _message_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or part.get("content") or "") if isinstance(part, dict) else str(part)
            for part in content
        )
    return str(content or "")


def _take_text_for_tokens(text: str, tokens: int) -> str:
    """按 ``rough_token_count_estimation`` 的同一口径截取文本。

    旧实现是 ``text[: tokens * 4]``（字符），对中文等于按 4 倍预算保留 ——
    压缩后"保留最近几条 user 消息"会直接超预算，与估算口径自相矛盾。
    """
    if tokens <= 0 or not text:
        return ""
    if text.isascii():
        return text[: max(1, int(tokens * _NON_CJK_CHARS_PER_TOKEN))]
    used = 0.0
    for index, char in enumerate(text):
        used += (_CJK_TOKENS_PER_CHAR if _CJK_CHAR_RE.match(char)
                 else 1.0 / _NON_CJK_CHARS_PER_TOKEN)
        if used > tokens:
            return text[:index]
    return text


def _truncate_message_to_tokens(message: dict, tokens: int) -> dict:
    """Approximate token truncation while preserving the chat message shape."""
    text = _message_text(message)
    return {"role": "user", "content": _take_text_for_tokens(text, tokens)}


def build_local_compacted_history(
    messages: list[dict],
    summary: str,
    *,
    max_user_tokens: int = 20_000,
    summary_prefix: str = CODEX_SUMMARY_PREFIX,
) -> list[dict]:
    """Build the Codex local-compaction replacement history.

    Tool/assistant messages are deliberately omitted. Real user messages are
    selected from newest to oldest up to ``max_user_tokens`` and restored in
    chronological order, followed by the summary as a special user message.
    Leading system messages remain instructions for chat-compatible adapters.
    """
    system, _ = split_leading_system_messages(messages)
    selected: list[dict] = []
    remaining = max(0, int(max_user_tokens))
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = _message_text(message)
        if (
            not content
            or is_compact_boundary_message(message)
            or is_compact_summary_message(message)
            or is_codex_summary_message(message)
        ):
            continue
        estimate = rough_token_count_estimation_for_message(message)
        if remaining <= 0:
            break
        if estimate > remaining:
            selected.append(_truncate_message_to_tokens(message, remaining))
            remaining = 0
            break
        selected.append(dict(message))
        remaining -= estimate
    selected.reverse()
    summary_content = f"{summary_prefix}\n{summary.strip() or '(no summary available)'}"
    return [*system, *selected, {"role": "user", "content": summary_content}]


__all__ = [
    "COMPACT_BOUNDARY_PREFIX",
    "COMPACT_ORIGINAL_USER_ISSUE_PREFIX",
    "COMPACT_SUMMARY_PREFIX",
    "CODEX_SUMMARY_PREFIX",
    "RETAINED_TOOL_PREFIX",
    "is_codex_summary_message",
    "is_retained_tool_message",
    "build_summary_request_message",
    "build_local_compacted_history",
    "create_compact_boundary_message",
    "create_original_user_issue_anchor_message",
    "create_compact_summary_message",
    "get_messages_after_last_compact_boundary",
    "is_compact_boundary_message",
    "is_compact_summary_message",
    "is_original_user_issue_anchor_message",
    "messages_for_compaction",
    "original_user_issue_anchor_message",
    "split_leading_system_messages",
]
