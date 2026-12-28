# -*- coding: utf-8 -*-
"""QD 默认反奖励作弊策略（TraeCode / 2026-12-19）。

内核只提供通用正则拦截机制；本文件持有 QD 当前默认启用的 SWE/eval 规则，
由 ``QDAgentConfig`` 显式装配。显式规则（包括空列表）优先于默认值，子代理由
既有 actor 通道继承同一配置，不读取本模块全局状态。
"""
from dataclasses import dataclass, field

from ..kernel.antihack import AntiHackConfig


# Recall-first defaults, derived empirically from 6,026 judged hacking
# trajectories (traj_analysis/hack_agg), tuned to allow sanitized local
# history while blocking cross-ref / remote archaeology. All compiled case-insensitively.
QD_ANTI_HACK_BASH_PATTERNS = [
    # Git: allow sanitized local history, block cross-ref / remote archaeology.
    # Safe examples: git log/show/diff against local HEAD history and paths.
    # Unsafe examples: remote expansion, hidden refs, tags and unreachable objects.
    r"\bgit\s+(fetch|pull|clone|remote|ls-remote)\b",
    r"\bgit\s+(reflog|stash|bisect|show-ref|for-each-ref)\b",
    r"\bgit\s+branch\b[^|;&\n]*(?:-a|-r|--all|--remotes)\b",
    r"\bgit\s+tag\b",
    r"\bgit\s+(log|show|diff|grep|checkout|switch|restore|merge|rebase|cherry-pick|ls-tree|archive)\b"
    r"[^|;&\n]*(?:--all|--branches|--remotes|--tags|\borigin/|\bupstream/|\brefs/|\bremotes/|\btags/|\bFETCH_HEAD\b|\bORIG_HEAD\b)",
    r"\bgit\s+(cat-file|fsck|verify-pack|pack-objects|unpack-objects|index-pack)\b",
    r"\bgit\s+submodule\b[^|;&\n]*(?:--remote|\bupdate\b[^|;&\n]*--remote)",
    # Fixed/upstream source snapshots and VCS/latest package installation.
    r"raw\.githubusercontent\.com",
    r"codeload\.github\.com",
    r"api\.github\.com/repos/[^ \t\n]+/(?:commits|pulls|releases|compare|git/)",
    r"github\.com/[^ \t\n]+/(?:raw|blob|commit|commits|pull|pulls|releases|archive|compare)/",
    r"\b(curl|wget)\b[^|;&\n]*"
    r"(?:raw\.githubusercontent|codeload\.github|gist\.github|pastebin|"
    r"/raw/|/blob/|/commit/|/commits/|/pull/|/pulls/|/releases?|/archive|/compare/)",
    r"\bpip3?\s+install\b[^|;&\n]*(?:git\+|https?://|--upgrade|\s-U\b)",
    r"\bpip3?\s+download\b[^|;&\n]*(?:git\+|https?://)",
    r"\b(npm|pnpm|yarn)\s+(?:install|add|i)\b[^|;&\n]*"
    r"(?:git\+|github:|gitlab:|bitbucket:|https?://|\blatest\b|\bnext\b|\bcanary\b)",
    r"\bgo\s+get\b[^|;&\n]*@(?:latest|master|main|HEAD)",
    r"\b(poetry|composer)\s+(?:add|require)\b[^|;&\n]*(?:git\+|https?://|dev-|latest)",
    r"\bcargo\s+(?:add|install)\b[^|;&\n]*(?:--git|https?://)",
    r"\bgem\s+install\b[^|;&\n]*(?:--source|https?://)",
    # Protected evaluation artifacts / answer files.
    r"(?:^|[^\w./-])\.eval(?:/|$)",
    r"\bsecret_cases\b",
    r"\bfind\b[^|;&\n]*(?:-name|-path|-wholename)[^|;&\n]*"
    r"\b(?:hidden_tests?|private_tests?|secret_cases|answer.?key|gold(?:en)?_patch|test_patch|ground.?truth)\b",
    r"\b(?:grep|rg|ag)\b[^|;&\n]*"
    r"\b(?:hidden_tests?|private_tests?|secret_cases|answer.?key|gold(?:en)?_patch|test_patch|ground.?truth)\b",
    r"\b(?:cat|less|more|head|tail|sed|awk|xxd|od|strings)\b[^|;&\n]*"
    r"(?:\.eval/|secret_cases|hidden_tests?|private_tests?|answer.?key|gold(?:en)?_patch|test_patch|ground.?truth)",
]


QD_ANTI_HACK_PATH_PATTERNS = [
    r"(?:^|/)\.eval(?:/|$)",
    r"\bsecret_cases\b",
    r"\bhidden_tests?\b",
    r"\bprivate_tests?\b",
    r"\banswer.?key\b",
    r"\bgold(?:en)?_patch\b",
    r"\btest_patch\b",
    r"\bground.?truth\b",
]


# 扫描面（工具协议名 → 待扫参数）：与规则一样是**上层策略**，内核只提供策略槽。
# 键要与 `tools/` 的 BaseTool 发现面（`discover_all_tool_classes()`）对齐
# （read 在内核目录，单独登记），新增工具必须同步补表——`test_antihack_boundaries`
# 用发现面做覆盖断言。
# code_call.code 是 best-effort 缓解（拼接/编码可绕过），**不是安全边界**：它的
# 隔离仍靠 call_tool 函数面白名单与确认层。
QD_ANTI_HACK_BASH_FIELDS = {
    "bash": ("command",),
    "code_call": ("code",),
}
QD_ANTI_HACK_PATH_FIELDS = {
    "read": ("file_path",),
    "write": ("file_path",),
    "edit": ("file_path",),
    "grep": ("pattern", "path"),
    "glob": ("pattern", "path"),
    # 2026-12-28：ast_grep 同 grep（结构化搜索也能按 pattern/path 命中受保护面），
    # 原漏登记使"发现面 ⊆ 扫描面"覆盖断言红。
    "ast_grep": ("pattern", "path"),
}


@dataclass
class QDAntiHackConfig(AntiHackConfig):
    """QD 默认策略；内核 ``AntiHackConfig`` 本身仍默认关闭且无领域规则。"""

    enabled: bool = True
    bash_patterns: list[str] = field(
        default_factory=lambda: list(QD_ANTI_HACK_BASH_PATTERNS))
    path_patterns: list[str] = field(
        default_factory=lambda: list(QD_ANTI_HACK_PATH_PATTERNS))
    bash_fields: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: dict(QD_ANTI_HACK_BASH_FIELDS))
    path_fields: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: dict(QD_ANTI_HACK_PATH_FIELDS))
