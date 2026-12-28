# -*- coding: utf-8 -*-
"""K3 artifact/code_call 行为测试：真实子进程、真实 python_calc、无外部行情依赖。"""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent.qd_aftercare import AftercareService
from app.agent.runtime.artifacts import (
    read_artifact_text, write_artifact_bytes, write_artifact_text,
)
from app.agent.tools.artifact_tools import read_artifact
from app.agent.tools.code_call import CodeCallTool, _tail_preview


@pytest.fixture()
def artifact_env(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    monkeypatch.setenv("QD_OBS_DIR", str(root))
    monkeypatch.setenv("QD_RUN_ID", "k3_test")
    return root


def test_artifact_line_byte_windows_and_path_jail(artifact_env):
    run = artifact_env / "run_k3_test"
    write_artifact_text(run / "rows.jsonl",
                        "".join(json.dumps({"i": i}) + "\n" for i in range(5)))
    write_artifact_text(run / "long.json",
                        json.dumps({"text": "汉😀" * 100}, ensure_ascii=False))
    rows = read_artifact_text(str(run / "rows.jsonl"), offset=2, max_lines=2)
    assert [json.loads(line)["i"] for line in rows["content"].splitlines()] == [1, 2]
    assert rows["next_offset"] == 4
    first = read_artifact_text(str(run / "long.json"), max_bytes=17)
    assert first["capped"] and 0 < first["next_byte_offset"] <= 17
    assert first["next_byte_offset"] == len(first["content"].encode("utf-8"))
    assert ("byte_offset=%s" % first["next_byte_offset"]) in read_artifact(
        str(run / "long.json"), max_bytes=17)
    first_row = json.dumps({"i": 0}) + "\n"
    second_row = json.dumps({"i": 1, "text": "x" * 100}) + "\n"
    wide_meta = write_artifact_text(run / "wide.jsonl", first_row + second_row)
    wide_bytes = (run / "wide.jsonl").read_bytes()
    assert wide_meta["bytes"] == len(wide_bytes)
    assert wide_meta["sha256"] == hashlib.sha256(wide_bytes).hexdigest()
    wide = read_artifact_text(str(run / "wide.jsonl"), offset=2, max_bytes=17)
    prefix = len(first_row.encode("utf-8"))
    assert wide["byte_offset"] == prefix and wide["content"].startswith('{"i": 1')
    assert wide["next_byte_offset"] == prefix + 17
    assert wide["total_records"] == 2
    chunks, cursor = [wide["content"]], wide["next_byte_offset"]
    while cursor is not None:
        view = read_artifact_text(str(run / "wide.jsonl"), byte_offset=cursor, max_bytes=17)
        assert view["total_records"] == 2
        chunks.append(view["content"])
        cursor = view["next_byte_offset"]
    assert "".join(chunks) == second_row
    with pytest.raises(ValueError, match="越出"):
        read_artifact_text("../outside.txt")
    from app.agent.tools._provider import ToolProvider
    assert "read_artifact" in ToolProvider.get_or_build().get_functions()


def test_artifact_utf8_cursor_reconstruction_txt_lines_and_binary(artifact_env):
    run = artifact_env / "run_k3_test"
    text = "A" + "汉😀B" * 80 + "Z"
    write_artifact_text(run / "unicode.txt", text)
    chunks, cursor = [], 0
    while True:
        view = read_artifact_text(str(run / "unicode.txt"), byte_offset=cursor, max_bytes=17)
        assert view["shown_bytes"] <= 17
        chunks.append(view["content"])
        if view["next_byte_offset"] is None:
            break
        assert view["next_byte_offset"] > cursor
        cursor = view["next_byte_offset"]
    assert "".join(chunks) == text
    with pytest.raises(ValueError, match="字符边界"):
        read_artifact_text(str(run / "unicode.txt"), byte_offset=2, max_bytes=17)

    write_artifact_text(run / "lines.txt", "一\n二\n三\n")
    line = read_artifact_text(str(run / "lines.txt"), offset=2, max_lines=1)
    assert line["content"] == "二\n" and line["next_offset"] == 3

    write_artifact_bytes(run / "invalid.txt", b"\xff")
    with pytest.raises(UnicodeDecodeError):
        read_artifact_text(str(run / "invalid.txt"))
    assert read_artifact(str(run / "invalid.txt")).success is False
    write_artifact_bytes(run / "binary_nul.txt", b"abc\x00def")
    with pytest.raises(ValueError, match="NUL"):
        read_artifact_text(str(run / "binary_nul.txt"))


def test_read_artifact_env_default_and_hard_cap(artifact_env, monkeypatch):
    run = artifact_env / "run_k3_test"
    write_artifact_text(run / "long.txt", "x" * 300)
    write_artifact_text(run / "long2.txt", "x" * 300)
    # read_artifact 的默认窗口自 2026-12-21 起由 QD_ARTIFACT_READ_BYTES 控制
    # （QD_OBS_MAX_BYTES 只负责 observe 初显的 2KB 窗口，两处语义已分离）。
    # ★ 2026-12-28：本用例验的是 **LEGACY/env 口径**（默认窗口取 env、硬上限
    #   QD_OBS_READ_MAX_BYTES 夹取）。2026-12-27 的预算单一来源后，声明了
    #   QD_CONTEXT_WINDOW（本项目 .env 有 512000）即 AUTO 模式、读取预算按模型
    #   窗口比例派生、比例型 QD_OBS_* env 被设计性忽略 ⇒ 不断言窗口声明就跑偏。
    #   故先显式清掉窗口声明，回到 LEGACY 前提再验 env 语义（AUTO 派生见
    #   test_budget_profile_20261227）。
    monkeypatch.delenv("QD_CONTEXT_WINDOW", raising=False)
    monkeypatch.delenv("QD_COMPACT_WINDOW", raising=False)
    monkeypatch.setenv("QD_ARTIFACT_READ_BYTES", "32")
    monkeypatch.setenv("QD_OBS_READ_MAX_BYTES", "8192")
    assert "byte_offset=32" in read_artifact(str(run / "long.txt"))
    # 换文件：同文件同参的二次读会被 repeat 熔断（2026-12-24），这里只验硬上限夹取
    monkeypatch.setenv("QD_OBS_READ_MAX_BYTES", "16")
    assert "byte_offset=16" in read_artifact(str(run / "long2.txt"))


def test_large_result_summary_and_keys_are_bounded(artifact_env, monkeypatch):
    from app.agent.tools import _observe as obs
    monkeypatch.setattr(obs, "OBS_DIR", str(artifact_env))
    monkeypatch.setattr(obs, "LEDGER_DIR", str(artifact_env / "ledger"))
    long_key, nested_key = "顶" * 10000, "嵌" * 10000
    payload = {long_key: [{nested_key: 1}], "data": "x" * 3000}
    summary = obs._shape_summary(payload, "json", 30000, 1)
    assert len(summary.encode("utf-8")) <= obs.SUMMARY_BYTES
    assert long_key not in summary and nested_key not in summary
    out, meta = obs.observe("summary_probe", {}, payload)
    assert meta["externalized"] and meta["preview_bytes"] <= obs.PREVIEW_BYTES
    assert long_key not in out and nested_key not in out
    artifact = Path(meta["out_file"]).read_bytes()
    assert long_key in artifact.decode("utf-8") and nested_key in artifact.decode("utf-8")
    assert hashlib.sha256(artifact).hexdigest() == meta["sha256"]


def test_code_call_simple_reserved_name_and_large_stdout(artifact_env):
    tool = CodeCallTool({"timeout": 10, "preview_bytes": 96})
    simple = tool.execute({"code": "print('sum=', sum(range(10)))"})
    assert simple.success and "sum= 45" in simple.output
    for name in ("snippet", "executed_snippet", "stdout", "stderr", "calls", "result"):
        assert Path(simple.metadata["artifacts"][name]).is_file(), name

    reserved = tool.execute({"code": "call_tool = 42\nprint(call_tool)"})
    assert reserved.success and "42" in reserved.output
    large = tool.execute({"code": "print('abcdefgh' * 2000)"})
    assert large.success and large.metadata["preview_bytes"] <= 96
    assert Path(large.metadata["artifacts"]["stdout"]).stat().st_size > 10000
    stdlib = tool.execute({"code": '''import glob, json
assert not glob.__file__.replace("\\\\", "/").endswith("app/agent/tools/code/glob.py")
print(json.loads('{"answer": 42}')["answer"])
'''})
    assert stdlib.success and "42" in stdlib.output, stdlib.output
    for budget in (1, 2, 3):
        assert _tail_preview("前😀", budget) == ("", True)
    assert _tail_preview("前😀", 4) == ("😀", True)
    tiny = CodeCallTool({"timeout": 10, "preview_bytes": 1}).execute(
        {"code": "print('😀', end='')"})
    assert tiny.success and "No stdout" not in tiny.output
    assert "Preview empty" in tiny.output


def test_code_call_nested_tool_and_parent_trace(artifact_env):
    tool = CodeCallTool({"timeout": 60, "preview_bytes": 128})
    source = '''import json
from call_tool import call_tool
for name, params in (
    ("write", {"filePath": "x", "content": "must not run"}),
    ("edit", {"path": "x", "old_string": "a", "new_string": "b"}),
    ("bash", {"command": "echo must-not-run"}),
):
    blocked = call_tool(name, **params)
    assert not blocked["ok"], blocked
r = call_tool("python_calc", expression="6*7")
assert r["ok"], r
payload = json.load(open(r["out_file"], encoding="utf-8"))
print("answer=", payload["result"] + 1)
'''
    out = tool.execute({"code": source})
    assert out.success and "answer= 43" in out.output
    rows = [json.loads(line) for line in Path(
        out.metadata["call_manifest"]).read_text(encoding="utf-8").splitlines() if line]
    assert [row["tool"] for row in rows] == ["write", "edit", "bash", "python_calc"]
    assert [row["ok"] for row in rows] == [False, False, False, True]
    assert all("observation" not in row for row in rows)

    class Collector:
        def __init__(self):
            self.rows = []

        def on_tool_call(self, name, params, output, elapsed_ms, error=None, metadata=None):
            self.rows.append((name, output, error, metadata))

    collector = Collector()
    events = []
    host = SimpleNamespace(_collector=collector, trace=SimpleNamespace(
        emit=lambda event, **fields: events.append((event, fields))))
    AftercareService(host)._trace_tool(
        {"tool": "code_call", "params": {"code": source}}, out.to_dict(), 1.0)
    assert [row[0] for row in collector.rows] == [
        "write", "edit", "bash", "python_calc", "code_call"]
    assert "observation" not in str(collector.rows[0][1])
    assert events == [("code_call_result", {
        "success": True, "qd_run_id": out.metadata["qd_run_id"],
        "nested_calls": 4, "failed_nested_calls": 3})]
    assert events[0][1]["qd_run_id"]


def test_code_call_syntax_error_is_honest_artifact(artifact_env):
    tool = CodeCallTool({"timeout": 10, "preview_bytes": 96})
    syntax = tool.execute({"code": "if True print('bad')"})
    assert not syntax.success and "语法错误" in syntax.output
    assert Path(syntax.metadata["artifacts"]["snippet"]).is_file()
    assert syntax.metadata["artifacts"]["snippet"].endswith("snippet.py.txt")
    assert syntax.metadata["artifacts"]["executed_snippet"].endswith("snippet.executed.py.txt")
    assert Path(syntax.metadata["artifacts"]["result"]).is_file()


_DUAL_STREAM_SPIN = '''import sys
print("O" * 3000 + "OUT_END", flush=True)
print("E" * 3000 + "ERR_END", file=sys.stderr, flush=True)
while True:
    pass
'''


def _assert_dual_stream_failure(stopped, expected):
    assert not stopped.success and expected in stopped.output
    assert "尾部输出" not in stopped.output
    assert stopped.metadata["preview_bytes"] <= 96
    paths = stopped.metadata["artifacts"]
    stdout = Path(paths["stdout"]).read_text(encoding="utf-8")
    stderr = Path(paths["stderr"]).read_text(encoding="utf-8")
    assert stdout.startswith("O" * 3000) and stdout.strip().endswith("OUT_END")
    assert stderr.startswith("E" * 3000) and stderr.strip().endswith("ERR_END")
    assert Path(paths["result"]).is_file()


def test_code_call_wall_timeout_preserves_full_dual_streams(artifact_env, monkeypatch):
    monkeypatch.setenv("QD_JOB_STALL_SECONDS", "20")
    tool = CodeCallTool({"timeout": 10, "preview_bytes": 96})
    stopped = tool.execute({"code": _DUAL_STREAM_SPIN, "timeout_s": 5})
    _assert_dual_stream_failure(stopped, "超时")
    assert "停滞" not in stopped.output


def test_code_call_stall_preserves_full_dual_streams(artifact_env, monkeypatch):
    monkeypatch.setenv("QD_JOB_STALL_SECONDS", "10")
    tool = CodeCallTool({"timeout": 20, "preview_bytes": 96})
    stopped = tool.execute({"code": _DUAL_STREAM_SPIN})
    _assert_dual_stream_failure(stopped, "停滞")


def test_code_call_is_common_core_while_bash_stays_on_demand():
    from app.agent.kernel.tools.read import ReadTool
    from app.agent.qd_tool_face import ToolFaceService
    from app.agent.tools.code.bash import BashTool

    tools = {"code_call": CodeCallTool({}), "bash": BashTool({}), "read": ReadTool({})}

    class Registry:
        def list_tools(self):
            return list(tools)

        def get(self, name):
            return tools[name]

        def get_function_definitions(self):
            return [tool.get_function_definition() for tool in tools.values()]

    host = SimpleNamespace(
        tool_registry=Registry(), _activated=[],
        config=SimpleNamespace(on_demand_tools=[], extra_core_tools=[],
                               tool_tier_mode="tiered", max_active_domain_tools=20))
    host._tool_face = ToolFaceService(host)
    host._tool_face._sync_tool_tiers()
    assert "code_call" in host._core_names
    assert "bash" not in host._core_names and "bash" in host._on_demand_names
    assert "read" in host._core_names


def test_nested_finance_tool_reaches_evidence_review(artifact_env):
    from app.agent.qd_grounding import GroundingService, _code_call_nested_tool_names
    manifest = artifact_env / "run_k3_test" / "code_call_x" / "calls.jsonl"
    write_artifact_text(manifest, json.dumps({
        "tool": "get_realtime_quote", "params": {"codes": "600519"}, "ok": True,
        "out_file": "input.json"}) + "\n")
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "code_call", "arguments": "{}"}}]},
        {"role": "tool", "name": "code_call", "content": "calls_path: " + str(manifest)},
    ]
    assert _code_call_nested_tool_names(messages) == ["get_realtime_quote"]
    host = SimpleNamespace(messages=messages)
    assert GroundingService(host)._evidence_review_applies("分析") is True


def test_metrics_readout_code_call_rates(tmp_path, monkeypatch):
    import time
    from app.agent.scripts import metrics_readout
    from app.agent.chain import metrics as chain_metrics

    now = time.time()
    events = [
        {"event": "run_start", "ts": now},
        {"event": "code_call_result", "ts": now, "success": True,
         "nested_calls": 2, "failed_nested_calls": 0},
        {"event": "code_call_result", "ts": now, "success": False,
         "nested_calls": 1, "failed_nested_calls": 1},
        {"event": "run_finish", "ts": now, "status": "Idle"},
    ]
    trace = tmp_path / "qd_agent_runs.jsonl"
    trace.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    monkeypatch.setattr(metrics_readout, "TRACE", trace)
    monkeypatch.setattr(metrics_readout, "AGENT", tmp_path)
    monkeypatch.setattr(chain_metrics, "read_daily", lambda days: [])
    result = metrics_readout.compute(30)
    assert result["metrics"]["code_call_success_rate"] == 0.5
    assert result["metrics"]["code_call_estimated_step_savings"] == 0.3333
    assert result["raw"]["code_calls"] == 2
    assert result["raw"]["code_call_nested_failed"] == 1


def test_metrics_readout_preselection_utility_pairs_each_trace_stream(tmp_path, monkeypatch):
    import time
    from app.agent.scripts import metrics_readout

    now = time.time()
    events = [
        {"run_id": "session-a", "event": "tool_plan", "selected": ["alpha", "beta"]},
        {"run_id": "session-b", "event": "tool_plan", "selected": ["gamma"]},
        {"run_id": "session-a", "event": "tool_face_ready", "ts": now},
        {"run_id": "session-b", "event": "tool_face_ready", "ts": now},
        {"run_id": "session-b", "event": "tool_call", "tool": "gamma"},
        {"run_id": "session-a", "event": "tool_call", "tool": "alpha"},
        {"run_id": "session-a", "event": "tool_call", "tool": "common_tool"},
        {"run_id": "session-a", "event": "tool_face_final"},
        {"run_id": "session-b", "event": "tool_face_final"},
        {"run_id": "session-a", "event": "tool_plan", "selected": ["unused"]},
        {"run_id": "session-a", "event": "tool_face_ready", "ts": now},
        {"run_id": "session-a", "event": "tool_face_final"},
    ]
    trace = tmp_path / "qd_agent_runs.jsonl"
    trace.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    monkeypatch.setattr(metrics_readout, "TRACE", trace)

    result = metrics_readout._preselection_utility(30)

    assert result["rounds"] == 3
    assert result["rounds_with_candidates"] == 3
    # 2026-12-28：指标键随 `_preselection_utility` 重构改名（按 task_mode 分桶、
    # 口径统一为 candidate_pairs*），语义不变，这里同步键名。
    assert result["candidate_pairs"] == 4
    assert result["candidate_pairs_used"] == 2
    assert result["candidate_pairs_unused"] == 2
    assert result["candidate_use_rate"] == 0.5
    assert result["selected_share_of_used_tools"] == 0.6667
    assert result["discovered_unselected_tool_names"] is None


def test_metrics_readout_preselection_only_skips_database_metrics(tmp_path, monkeypatch, capsys):
    from app.agent.scripts import metrics_readout

    trace = tmp_path / "qd_agent_runs.jsonl"
    trace.write_text("", encoding="utf-8")
    monkeypatch.setattr(metrics_readout, "TRACE", trace)
    monkeypatch.setattr(
        metrics_readout, "compute",
        lambda days: (_ for _ in ()).throw(AssertionError("full metrics should not run")),
    )

    assert metrics_readout.main(["--days", "30", "--preselection-only"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["window_days"] == 30
    assert result["preselection_utility"]["rounds"] == 0


def test_code_call_failure_is_not_trace_success(tmp_path):
    from app.agent.audit.trace_adapter import TraceAdapter
    trace = TraceAdapter(out_dir=tmp_path)
    host = SimpleNamespace(messages=[
        {"role": "tool", "name": "code_call", "tool_call_id": "c1",
         "content": "[code_call success=False returncode=1]"},
    ])
    trace.on_step(host, 1)
    event = json.loads(trace.path.read_text(encoding="utf-8").splitlines()[0])
    assert event["event"] == "tool_result" and event["ok"] is False
