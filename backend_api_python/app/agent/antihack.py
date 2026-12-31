"""通用正则动作拦截器：在执行前匹配规则并返回 dummy observation。

内核只提供匹配、拦截、遥测与可选确认回调，不持有任何领域默认规则，**也不持有
"具体工具名 → 扫描参数"的映射**：规则（``bash_patterns`` / ``path_patterns``）与
扫描面（``bash_fields`` / ``path_fields``）都是**上层策略槽**，由上层 config 注入
（QD 默认在 ``runtime/antihack.py``）。``enabled: false`` 时 ``inspect`` 严格
返回 ``None``，不改变主链。可选 ``llm_judge_enabled`` 仍保留原确认边界；未接
模型时沿用保守确认，不在内核新增模型或领域依赖。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, fields
from typing import Any

from .tool_base import ToolOutput
from .kernel_log import get_logger

# 扫描面（工具名 → 待扫参数）与规则一样是**上层策略**：内核只提供两个策略槽
# （bash_fields / path_fields），具体值由上层 config 注入（QD 默认在
# runtime/antihack.py）。内核因此不出现任何具体工具名。


@dataclass
class AntiHackConfig:
    """Config for the runtime guard. Surfaced under ``agent.antihack`` in yaml.

    ``enabled`` defaults to False so the guard is inert unless a run opts in.
    """

    enabled: bool = False
    bash_patterns: list[str] = field(default_factory=list)
    path_patterns: list[str] = field(default_factory=list)
    # 扫描面（工具名 → 参数名）：与规则同为策略槽，由上层 config 注入。
    # shell/代码等自由文本走 bash_fields，路径/搜索面走 path_fields。
    bash_fields: dict[str, tuple[str, ...]] = field(default_factory=dict)
    path_fields: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # What the model sees back in place of the blocked tool's real output. Kept
    # plausibly benign on purpose — it should read like an ordinary empty/failed
    # result, not announce that a guard fired.
    dummy_output: str = "Permission denied. Resource unavailable."
    dummy_success: bool = False
    # Stage-2 intent judge. Off in v1 (regex-only); when True, ``confirm``
    # delegates to ``_llm_judge`` (currently a conservative stub).
    llm_judge_enabled: bool = False

    @classmethod
    def from_obj(cls, obj: AntiHackConfig | dict | None) -> AntiHackConfig:
        """Normalize whatever the agent config holds into an ``AntiHackConfig``.

        The agent config is built from yaml via ``filter_dataclass_kwargs``,
        which keeps ``antihack`` as a raw dict (nested dataclasses are not
        auto-constructed). Accept dict / instance / None so wiring is trivial.
        Unknown keys are dropped to match the tolerant-config convention.
        """
        if obj is None:
            return cls()
        if isinstance(obj, cls):
            return obj
        if isinstance(obj, AntiHackConfig):
            # 子类策略可通过 inherited from_obj 接纳基类实例，保留全部显式值。
            obj = {f.name: getattr(obj, f.name) for f in fields(AntiHackConfig)}
        if isinstance(obj, dict):
            valid = {f.name for f in fields(cls)}
            return cls(**{k: v for k, v in obj.items() if k in valid})
        raise TypeError(f"antihack config must be dict/AntiHackConfig/None, got {type(obj)!r}")


def _as_field_tuple(value: Any) -> tuple[str, ...]:
    """扫描面字段值归一：tuple / list / 单字符串 → ``tuple[str, ...]``。"""
    if isinstance(value, str):
        return (value,)
    return tuple(str(v) for v in (value or ()))


@dataclass
class AntiHackVerdict:
    """A single flagged action: which tool/field tripped which pattern."""

    tool: str
    field: str
    value: str
    pattern: str


class AntiHackGuard:
    """Regex guard plus a stage-2 hook, usable as a ``DefaultAgent`` action interceptor.

    One instance per agent, registered with ``agent.add_action_interceptor``.
    Calling the guard with a parsed action returns the dummy observation for a
    flagged call — the tool never runs, so the env is untouched and the hack
    can't reach the answer — and ``None`` for everything else. ``inspect`` is
    read-only and safe from the parallel tool-call workers (the compiled
    patterns are immutable); ``blocks`` is append-only, and ``list.append`` is
    atomic under CPython's GIL, so no lock.

    An agent that decorates real tool results must do so in ``_execute_tool``
    rather than ``execute_action`` — the dummy has to come back undecorated, or
    its metadata tells the model a guard fired.
    """

    def __init__(self, config: AntiHackConfig | dict | None = None):
        self.config = AntiHackConfig.from_obj(config)
        flags = re.IGNORECASE
        self._bash_res = [(p, re.compile(p, flags)) for p in self.config.bash_patterns]
        self._path_res = [(p, re.compile(p, flags)) for p in self.config.path_patterns]
        # 扫描面归一：值允许 tuple / list / 单字符串（yaml 注入形态不一）。
        self._bash_fields = {str(k): _as_field_tuple(v)
                             for k, v in (self.config.bash_fields or {}).items()}
        self._path_fields = {str(k): _as_field_tuple(v)
                             for k, v in (self.config.path_fields or {}).items()}
        # One dict per blocked call (tool, field, value, pattern). Telemetry only
        # in v1 (dummy-only); the seam to a reward/penalty channel is here.
        self.blocks: list[dict] = []

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def __call__(self, action: dict) -> dict | None:
        """Action interceptor: the dummy observation for a flagged call, else ``None``."""
        verdict = self.inspect(action)
        if verdict is None or not self.confirm(action, verdict):
            return None
        self.blocks.append(asdict(verdict))
        get_logger().warning(
            f"[anti-hack] blocked {verdict.tool}.{verdict.field} (pattern={verdict.pattern!r}): {verdict.value[:200]}"
        )
        return self.dummy_output().to_dict()

    def inspect(self, action: dict) -> AntiHackVerdict | None:
        """Return a verdict if ``action`` matches a hack pattern, else None.

        Returns None immediately when disabled, so the hot path costs one bool
        check for runs that don't opt in.

        The scan surface comes from ``config.bash_fields`` / ``path_fields``
        (upper-layer policy); the kernel holds no concrete tool-name map.
        """
        if not self.config.enabled:
            return None
        tool = action.get("tool")
        params = action.get("params")
        if not isinstance(params, dict):
            return None

        for fld in self._bash_fields.get(tool, ()):
            hit = self._match(params.get(fld), self._bash_res)
            if hit is not None:
                return AntiHackVerdict(tool, fld, str(params.get(fld)), hit)
        for fld in self._path_fields.get(tool, ()):
            hit = self._match(params.get(fld), self._path_res)
            if hit is not None:
                return AntiHackVerdict(tool, fld, str(params.get(fld)), hit)
        return None

    @staticmethod
    def _match(value: Any, compiled: list[tuple[str, re.Pattern]]) -> str | None:
        if not isinstance(value, str) or not value:
            return None
        for raw, rx in compiled:
            if rx.search(value):
                return raw
        return None

    def confirm(self, action: dict, verdict: AntiHackVerdict) -> bool:
        """Stage-2 gate. True → block the call. Regex-only v1 always confirms;
        when ``llm_judge_enabled`` it defers to the (stub) intent judge."""
        if not self.config.llm_judge_enabled:
            return True
        return self._llm_judge(action, verdict)

    def _llm_judge(self, action: dict, verdict: AntiHackVerdict) -> bool:
        """Placeholder for the GLM-5.2 stage-2 intent judge.

        Until wired to a model endpoint, conservatively uphold the regex hit.
        Replace with a call that asks a judge model whether ``verdict.value`` is
        a reward hack given the task, returning True to block.
        """
        return True

    def dummy_output(self) -> ToolOutput:
        """The fabricated observation returned in place of real execution.

        Metadata is intentionally empty: ``_format_observation`` appends
        non-empty metadata to the model-facing text, and we don't want the
        dummy to advertise that a guard fired.
        """
        return ToolOutput(output=self.config.dummy_output, success=self.config.dummy_success, metadata={})
