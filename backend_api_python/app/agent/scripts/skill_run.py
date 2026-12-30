# -*- coding: utf-8 -*-
"""skill_run.py —— 执行型技能的统一子进程入口（差距 B，2026-10-02）。

供 run_skill 工具 / task 子 agent / 人工跑批共用。子进程形态的意义：
  1. 超时可击杀（长流水线跑飞不拖死主 agent）；
  2. 崩溃隔离（技能代码异常不污染主进程）；
  3. 产物天然落文件（大结果不必挤进上下文）。

用法：
    python scripts/skill_run.py <技能名>
    python scripts/skill_run.py strategy-debug '{"fn": "debug_strategy", "kwargs": {"strategy": "break", "code": "600519"}}'

输出（stdout，单行 JSON）：
    {"name":..., "ok":bool, "result":<预览，恒为合法 JSON>,
     "preview_note":<裁剪事实，仅被裁时出现>,
     "artifact_path":"<artifact 根内指针：read_artifact 唯一可读句柄>",
     "job_result_path":"<作业目录全量结果：artifact 根外，read_artifact 会拒绝>",
     "elapsed_s":...}
     预览按**整条目**裁剪（2026-10-21）：条目要么完整、要么整条不在，永不盲切
     字符 —— 盲切会把证据卡拦腰斩断，主 agent 拿到半张卡的坏 JSON。裁剪事实放
     外层信封 preview_note（传输层元信息不混进技能载荷）。

产物落点（F26-D2，2026-10-18）：
  · 工具路径（run_skill 派活）：父进程建好作业目录经 env `QD_SKILL_JOB_DIR` 传入，
    全量结果写 `<job_dir>/result.json`，并在**调用前后** touch `last_progress`
    （停滞看门狗的观测源，见 app/agent/exec/job_runner.py）；
  · 人工直跑（无该 env）：回落旧扁平输出 `<backend>/tmp/skill_output/<ts>_<name>.json`
    —— 这是文档化的直跑用法，不是兜底。

全自动注册（2026-11-28）：手工 `EXECUTABLE_SKILLS` 已移除，改为从
QDSkillAdapter 自动发现技能目录下的 run.py 并导出公开函数。本模块
通过 PEP 562 `__getattr__` 懒导出 `EXECUTABLE_SKILLS` 兼容旧消费者。
"""
from __future__ import annotations

import inspect
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

# ⚠ 本文件按**脚本路径**运行（`python scripts/skill_run.py`，见模块头「用法」），
#   此时没有包上下文 ⇒ 顶层 `from ..paths import ...` 必炸
#   （ImportError: attempted relative import with no known parent package）。
#   2026-12-17 实测：该顶层相对导入让**所有执行型技能** rc=1（run_skill/test_33/
#   test_49 全红）——文件迁进 scripts/ 后没改掉包级导入。根锚点一律从 __file__
#   派生：scripts/skill_run.py ⇒ parents[0]=scripts、[1]=app/agent、[2]=backend，
#   脚本 / 包（app.agent.scripts.skill_run）两种加载方式同值。
_AGENT_ROOT = Path(__file__).resolve().parents[1]


def _find_backend() -> Path:
    """向上搜索 backend 根（含 app/__init__.py 的目录），与 agent 嵌套深度无关。

    skill_run 按**脚本路径**运行（非 `-m`），不能用包相对导入 ⇒ 内联本逻辑
    （口径同 `paths.backend_root`）。`QD_BACKEND_ROOT` env 可显式指定。
    """
    env = (os.getenv("QD_BACKEND_ROOT") or "").strip()
    if env and Path(env).is_dir():
        return Path(env).resolve()
    p = Path(__file__).resolve().parent
    for _ in range(16):
        if (p / "app" / "__init__.py").is_file():
            return p
        if p.parent == p:
            break
        p = p.parent
    # 兜底（非常规布局）：app/agent/scripts → scripts → agent → app → backend
    return _AGENT_ROOT.parents[1]


def _executable_skills_registry() -> dict[str, tuple[str, tuple[str, ...], str]]:
    """
    从 QDSkillAdapter 自动构建可执行技能注册表。
    
    要求：已将 backend_api_python 根目录加入 sys.path（main() 已做）。
    返回格式：{name: (mod_path, allowed_functions_tuple, default_fn)}
    其中 mod_path 为裸名 `skills.{name}.run`（契约测试要求）。
    """
    try:
        # 确保 backend 根在 sys.path（main() 已挂，但保险起见）
        backend_root = str(_find_backend())
        if backend_root not in sys.path:
            sys.path.insert(0, backend_root)
        
        from app.agent.skills_adapter import QDSkillAdapter
        
        # 无参构造：走 `_default_dirs()`（= app/agent/skills），与 qd_service 同源。
        # ⚠️ 不可传字符串：构造函数签名是 `skills_dirs: List[str] = None`，
        #   内部 `for d in dirs:` 逐元素遍历，传 str 会退化成逐字符迭代 → 扫不到任何技能。
        adapter = QDSkillAdapter()
        # QDSkillAdapter 在 __init__ 里已自动扫描技能目录
        return adapter._build_executable_skills_map()
    except Exception:
        # 兜底：返回空字典，main() 会按"未知技能"处理
        return {}


def _executable_skills() -> dict[str, tuple[str, tuple[str, ...], str]]:
    """取（并缓存）自动发现的可执行技能注册表。

    ⚠️ 不能只靠 PEP 562 的模块 `__getattr__`：它只在**外部按属性访问**时触发，
    模块内部函数里的全局名查找（`EXECUTABLE_SKILLS`）走的是 globals dict，
    不会触发 `__getattr__` ⇒ main() 里直接引用会 NameError。
    因此这里提供显式的取值函数，模块内部与外部都走它。
    """
    cached = globals().get("_EXECUTABLE_SKILLS_CACHE")
    if cached is not None:
        return cached
    val = _executable_skills_registry()
    globals()["_EXECUTABLE_SKILLS_CACHE"] = val
    globals()["EXECUTABLE_SKILLS"] = val
    return val


# PEP 562：模块级 __getattr__ 懒导出 EXECUTABLE_SKILLS（兼容旧消费者）
# 首次访问时构建并缓存进 globals，后续直接命中
def __getattr__(name: str) -> Any:
    if name == "EXECUTABLE_SKILLS":
        return _executable_skills()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# 产物根锚 agent 子项目根（AGENT_ROOT=app/agent），随 agent 搬迁 —— agent 目录可迁移。
#   （早前一度迁到 backend/tmp，与「app/agent 为子项目根、产物自带」原则冲突，已改回）
#   parents: 0=scripts 1=agent
_OUT_DIR = _AGENT_ROOT / "tmp" / "skill_output"
# 预览裁剪（结构化裁剪替代字符盲切）
# 预算推导（test_skill_run_preview.py ① 号契约锁定）：技能 run() 交付 =
# rank 全量（45 行 × ~603 字符）+ 满卡 N 张（~2,017 字符/张）+ 顶层信封 ⇒
# 47000 = observation 闸 45000 + 2000 信封余量，配套 skill 侧
# _DEEP_BUDGET_CHARS=44500（三闸联动，改小前先过测试；env
# `QD_SKILL_PREVIEW_LIMIT` 可调（≤0/非法回落缺省）。
_PREVIEW_LIMIT = 47000
_STR_CUT_MARK = "……【字符串过长已截断；需要明细用 read_artifact(path=artifact_path)】"
_STR_CUT_MIN = 128   # 短于此的字符串不参与截断：截了救不回预算，还白毁语义
_LIST_ITEM_SEP = 2   # json.dumps 缺省分隔符 ", " 的长度（批量估算条目占用用）


def _preview_limit() -> int:
    """预览预算：env `QD_SKILL_PREVIEW_LIMIT` 优先，≤0/非法回落模块缺省。"""
    raw = os.environ.get("QD_SKILL_PREVIEW_LIMIT", "") or ""
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return _PREVIEW_LIMIT
    return v if v > 0 else _PREVIEW_LIMIT


def _dumps(obj) -> str:
    """预览统一序列化口径（与全量落盘一致：非 ASCII 直出、未知类型转 str）。"""
    return json.dumps(obj, ensure_ascii=False, default=str)


def _normalize(result):
    """经 dumps/loads 往返把返回体拷成**纯 JSON 类型**副本。

    易错点：裁剪必须工作在副本上 —— main() 之后还要把**原样** result 写进
    full_path，且调用方（测试/技能）不得被预览改动污染；直接 deepcopy 会碰上
    技能产出里的任意对象（default=str 的存在暗示了这一点），JSON 往返最稳。
    """
    return json.loads(_dumps(result))


def _dict_list_paths(node, path: str):
    """yield (path, list)：非空且元素**全为 dict** 的列表（可整条裁剪的候选）。

    只裁 dict 列表：条目是自包含对象（证据卡/明细行），整条丢弃语义无损；
    标量列表（themes/missing/errors）语义是"清单"，丢一项就是丢事实，不动。
    path 以**载荷根**为空串（与 artifact 同根，模型可原样喂给
    `read_artifact(json_path=…)`）；列表层级记 "[]"。
    """
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _dict_list_paths(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        if node and all(isinstance(it, dict) for it in node):
            yield path, node
        for it in node:
            yield from _dict_list_paths(it, f"{path}[]" if path else "[]")


def _drop_tail_items(work, limit: int, preview: str):
    """第一层裁剪：按**整条目**丢。返回 ({裁剪路径: 丢的条数}, 新 preview)。

    每轮挑序列化占比最大的候选列表，按条目均摊体积从**尾部**批量丢整条
    （deep_analyze 按 p_up 降序，尾巴最弱）。丢完重序列化复核，不达标继续，
    直到装下或无候选 —— 条目严格递减保证终止，绝不产出半条。
    """
    dropped: dict[str, int] = {}
    while len(preview) > limit:
        candidates = list(_dict_list_paths(work, ""))
        if not candidates:
            break
        path, lst = max(candidates, key=lambda c: len(_dumps(c[1])))
        sizes = [len(_dumps(it)) + _LIST_ITEM_SEP for it in lst]
        overshoot = len(preview) - limit
        avg = sum(sizes) / len(sizes)
        k = max(1, min(len(lst), math.ceil(overshoot / avg)))
        del lst[-k:]
        dropped[path] = dropped.get(path, 0) + k
        preview = _dumps(work)
    return dropped, preview


def _string_spots(node):
    """yield (container, key, value)：树里全部字符串值（container[key] 可回写），
    key 在 list 容器里是下标。供第二层超大字符串截断用。"""
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(v, str):
                yield node, k, v
            else:
                yield from _string_spots(v)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            if isinstance(v, str):
                yield node, i, v
            else:
                yield from _string_spots(v)


def _cut_long_strings(work, limit: int, preview: str):
    """第二层裁剪：超大字符串截短（唯一改语义的层级）。返回 (截断数, 新 preview)。

    每轮挑最长串按超出量截短，截断处补 _STR_CUT_MARK 可见标记。源串去掉 c 个
    字符至少省 c 个序列化字符（转义只多不少），故减去 len(MARK) 后仍保证
    截后 ≤ 预算；找不到足够长的串就停手，宁可超预算也不毁短串语义。
    """
    cut = 0
    while len(preview) > limit:
        longest = None
        for container, key, s in _string_spots(work):
            if len(s) > _STR_CUT_MIN and (longest is None or len(s) > longest[2]):
                longest = (container, key, s)
        if longest is None:
            break
        container, key, s = longest
        keep = max(0, len(s) - (len(preview) - limit) - len(_STR_CUT_MARK))
        container[key] = s[:keep] + _STR_CUT_MARK
        cut += 1
        preview = _dumps(work)
    return cut, preview


def _build_preview(result, limit=None) -> tuple:
    """把技能返回体裁成回传主 agent 的预览：恒为**合法 JSON**，永不盲切。

    两层语义（tests/test_skill_run_preview.py 为契约）：
      1. 整条目层：dict 列表从尾部丢整条，条目要么完整、要么整条不在；
      2. 字符串层：整条丢完仍超预算时才截超大字符串，截断处留可见标记。
    Returns:
        (preview, note)。note 无裁剪时为 {}；被裁时
        {"trimmed": True, "dropped_items": {路径: 条数}, "strings_cut": N}，
        由 main() 放进**外层信封** preview_note 字段 —— 传输层元信息不混进技能载荷。
    """
    if limit is None or limit <= 0:
        limit = _preview_limit()
    work = _normalize(result)
    preview = _dumps(work)
    if len(preview) <= limit:
        return preview, {}
    dropped, preview = _drop_tail_items(work, limit, preview)
    strings_cut = 0
    if len(preview) > limit:
        strings_cut, preview = _cut_long_strings(work, limit, preview)
    if not (dropped or strings_cut):
        # 结构上无可裁（无 dict 列表、无够长的串）——如实回全量，不伪造 note。
        return preview, {}
    note = {"trimmed": True}
    if dropped:
        note["dropped_items"] = dropped
    if strings_cut:
        note["strings_cut"] = strings_cut
    return preview, note


def _touch(job_dir: str) -> None:
    """进度戳（F26-D2）。延迟 import：本进程刚启动时 `app.*` 还不可导，
    须等 main() 里先把 backend 根挂上 sys.path。job_dir 为空 = 人工直跑，不戳。"""
    if not job_dir:
        return
    from app.agent.exec.job_runner import touch_progress
    touch_progress(job_dir)


def main() -> int:
    # 注册表：模块内部引用全局名不会触发 PEP 562 __getattr__，故走显式取值函数
    registry = _executable_skills()
    if len(sys.argv) < 2 or sys.argv[1] not in registry:
        print(json.dumps({"ok": False, "error":
                          f"未知技能。可执行: {sorted(registry)}"}, ensure_ascii=False))
        return 2
    name = sys.argv[1]
    spec = {}
    if len(sys.argv) > 2 and sys.argv[2].strip():
        try:
            spec = json.loads(sys.argv[2])
        except Exception as e:
            print(json.dumps({"ok": False, "correctable": True,
                              "error": f"arguments 不是合法 JSON: {e}"}, ensure_ascii=False))
            return 2

    mod_path, allowed, default_fn = registry[name]
    fn_name = str(spec.get("fn") or default_fn)
    if fn_name not in allowed:
        print(json.dumps({"ok": False, "correctable": True, "error":
                          f"fn 不在白名单: {fn_name}（允许: {list(allowed)}）"}, ensure_ascii=False))
        return 2
    kwargs = spec.get("kwargs") or {}
    if not isinstance(kwargs, dict):
        print(json.dumps({"ok": False, "correctable": True,
                          "error": "kwargs 必须是对象"}, ensure_ascii=False))
        return 2

    t0 = time.time()
    job_dir = os.environ.get("QD_SKILL_JOB_DIR", "") or ""
    try:
        # 只挂 backend_api_python（保证 `import app.*` 成立）。
        # （·）原本还挂 app/agent 让 `skills.*` 裸名成立 ——
        # 改造后包内相对导入，EXECUTABLE_SKILLS 里的裸名由 modpath.resolve 补前缀，
        # 不再需要把包目录塞进 sys.path（那正是 M-1 双实例的成因）。
        sys.path.insert(0, str(_find_backend()))
        _touch(job_dir)   # F26-D2：作业启动即留进度戳（看门狗"已开工"证据）
        import importlib
        from app.agent.modpath import import_module
        fn = getattr(import_module(mod_path), fn_name)
        sig = inspect.signature(fn)
        # 参数必须放在 kwargs 里。历史上顶层参数被静默忽略
        # （只读 spec["kwargs"]），导致 run(codes=...) 实际重跑无参第一轮，
        # 模型还会误以为第二轮失败而反复重试 —— 这里直接显式报错并给正确写法。
        stray = sorted((set(spec) - {"fn", "kwargs"}) & set(sig.parameters))
        if stray:
            # 折叠治法（2026-12-17 用户指示，历史既定）：顶层 stray 参数直接并入 kwargs，
            # 不报错——"参数写错→报错→换写法重试"这一路收窄（此前报错模型会换写法重试
            # 浪费一轮；折叠一次到位）。
            merged = dict(kwargs or {})
            for _k in stray:
                merged[_k] = spec[_k]
            kwargs = merged
        # 框架级参数：档位与单点覆盖 —— **不进技能签名**，由 exec/skill_params
        # 统一校验并写进本子进程的环境变量（进程退出即失效，不污染父进程）。
        # 技能侧零改动：继续 os.getenv 就能读到覆盖值。
        from app.agent.exec import skill_params as _sp
        _profile = str(kwargs.pop("profile", "") or "standard")
        _overrides = kwargs.pop("overrides", None)
        if isinstance(_overrides, str):
            try:
                _overrides = json.loads(_overrides) if _overrides.strip() else None
            except Exception:
                print(json.dumps({"ok": False, "correctable": True, "error":
                                  f"overrides 不是合法 JSON: {_overrides[:80]}"},
                                 ensure_ascii=False))
                return 2
        try:
            _prep = _sp.prepare(_AGENT_ROOT / "skills" / name, name,
                                _profile, _overrides)
        except ValueError as e:
            print(json.dumps({"ok": False, "correctable": True,
                              "error": f"参数档位错误: {e}"},
                             ensure_ascii=False))
            return 2
        unknown = set(kwargs) - set(sig.parameters)
        if unknown:
            # 模型编造 kwargs（strategy/market_cap/with_mtf…）被拒后
            # 会 read_skill 查用法再重试 —— 直接把正确调法 + 结论规则回给它。
            allowed = sorted(sig.parameters)
            print(json.dumps({
                "ok": False,
                "correctable": True,
                "error": f"未知参数: {sorted(unknown)}",
                "hint": f"请只用: {allowed}；一键入口 arguments='{{\"fn\":\"{fn_name}\"}}' 或 arguments=''（全默认）",
                "report_guide": {
                    "STEPS": "按 hint 重试 run_skill 一次即可；禁止 read_skill / 重新检索工具 / market_flow",
                    "priority": "支撑与弱转强/强转弱 ≫ 涨跌幅",
                },
            }, ensure_ascii=False))
            return 2
        result = fn(**kwargs)
    except Exception as e:
        print(json.dumps({"ok": False, "name": name,
                          "error": f"{type(e).__name__}: {e}"[:2000]}, ensure_ascii=False))
        return 1

    # 产物落盘 + 预览回传（差距 B 第 3 条：主上下文只拿结论，不搬明细）
    if job_dir:
        # F26-D2：作业目录模式 —— 全量落 <job>/result.json，与 bridge 的 report.json 同范式
        full_path = Path(job_dir) / "result.json"
        try:
            full_path.parent.mkdir(parents=True, exist_ok=True)
            full_path.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str),
                                 encoding="utf-8")
            _touch(job_dir)   # 产物落定 = 最后一次有效进展
        except Exception:
            full_path = None
    else:
        # 人工直跑：旧扁平输出（文档化用法，见模块头）
        _OUT_DIR.mkdir(parents=True, exist_ok=True)
        full_path = _OUT_DIR / f"{time.strftime('%Y%m%d_%H%M%S')}_{name}.json"
        try:
            full_path.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str),
                                 encoding="utf-8")
        except Exception:
            full_path = None

    # ★ 结果正文再发一份到 **artifact 根**（2026-12-22）：`read_artifact` 只认
    #   artifact 根内路径（`runtime/artifacts.resolve_artifact` 拒绝逃逸），而技能
    #   作业目录 `jobs/<id>/result.json` 在根外 ⇒ 直接把 full_path 交给模型会 failed，
    #   模型退到 code_call 再失败，实测连打 17 次直到 step_wrapped。这里给一个
    #   **根内指针**，预览被裁时模型能一次读回被裁字段。
    artifact_path = ""
    try:
        from app.agent.runtime.artifacts import (artifact_run_dir, atomic_write_text,
                                                 artifact_pointer)
        _rid = (os.getenv("QD_RUN_ID") or "").strip() or f"skill_{name}"
        _adir = artifact_run_dir(_rid, create=True)
        _afile = _adir / f"{name}_{time.strftime('%H%M%S')}.json"
        atomic_write_text(_afile,
                          json.dumps(result, ensure_ascii=False, default=str))
        artifact_path = artifact_pointer(_afile)
    except Exception:      # fail-open：取不到指针就退回"不要读"的旧口径
        artifact_path = ""

    # 预览按整条目结构化裁剪（永不盲切字符）；裁剪事实进外层信封 preview_note，
    # 技能载荷 result 本身不被元信息污染（契约见 tests/test_skill_run_preview.py）。
    preview, preview_note = _build_preview(result)
    envelope = {
        "ok": True, "name": name, "fn": fn_name,
        # ★ next_action 放**最前键序**（json.dumps 保序）：主 agent 打开信封先看到
        #   「下一动作=写结论」，再才是 result 明细 ——  实测模型拿预览后
        #   去 read/grep full_path、activate_tools 补枪，烧掉 3~4 轮。
        # ★ 可读句柄**只有一个**（2026-12-22）：`artifact_path`（artifact 根内指针）。
        #   作业目录 full_path 在 artifact 根外，`read_artifact` 的 resolve_artifact
        #   会直接拒绝（实测模型拿着 full_path 连试 read_artifact/code_call 各失败，
        #   连打 10+ 轮到 step_wrapped）。故把它降级为 `job_result_path`（人工排查用），
        #   并在 next_action 里显式说明它不可读。
        "next_action": ("直接写结论；禁止 read/grep job_result_path（artifact 根外，read_artifact"
                        " 会拒绝）、activate_tools、bash/python 重算"
                        + ("；需要明细用 read_artifact(path=artifact_path)"
                           if artifact_path else "")),
        "result": preview,
        "artifact_path": artifact_path,
        "job_result_path": str(full_path) if full_path else "",
        "elapsed_s": round(time.time() - t0, 2),
    }
    if preview_note:
        # ★ 被裁时**必须**指回全量（2026-12-22）：原文案是"预览已够写结论，勿读
        #   full_path"，但 `dropped_items` 意味着关键字段可能已经不在预览里
        #   （实测 002439 的买点/止损随 3 条 candidates 一起被裁，模型照着原文案
        #   直接写"待补"，交付被证据自审判降级）。裁了就要说清楚去哪儿读、读什么；
        #   路径必须是 **artifact 指针**（见上），否则 read_artifact 直接拒绝。
        envelope["preview_note"] = preview_note
        _paths = list((preview_note.get("dropped_items") or {}).keys())
        # dropped_items 的路径与 artifact **同根** ⇒ 可直接作为 json_path 原样使用
        # （历史形态带 `result.` 前缀，是信封字段名而非载荷根，已统一）。
        _jp = _paths[0] if _paths else ""
        if artifact_path:
            envelope["next_action"] = (
                "先看 result.summary（含 candidate_digest / buyable_detail 等紧凑字段），"
                "够写结论就直接写；确需明细再 read_artifact(path=%s, json_path=%s, "
                "max_bytes=16000)（单次窗口有上限，勿逐个下标反复读）；"
                "禁止重跑技能、activate_tools、bash/python 重算"
                % (artifact_path, _jp or ""))
        else:
            envelope["next_action"] = (
                "预览已裁剪（%s）；写结论时对缺失字段标注未获取，"
                "禁止重跑技能、activate_tools、bash/python 重算" % (_jp or "明细"))
        envelope["must_read_paths"] = _paths
    print(json.dumps(envelope, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    _rc = main()
    # 本进程是**一次性**的：结果已写盘、已回传 stdout，之后没有任何东西需要优雅收尾。
    # 走正常解释器退出会被第三方常驻线程拖死 —— 实测：
    # 技能的 run() 只跑 51~58s，随后进程 >10min 不退出（TDX 心跳线程是
    # 非 daemon，threading._shutdown() 死等它），于是 run_skill 恒定表现为
    # 「超时（>600s）已中止」。流水线本身并不慢，是退出卡住制造了慢的假象。
    # 因此显式 flush 后直接 os._exit，把控制权立刻交还父进程。
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(_rc)