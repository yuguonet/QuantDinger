# -*- coding: utf-8 -*-
"""片段补丁（A1）单测：去重 / 源文哈希失效 / 时间衰减 / shadow 不注入 / 坏行不炸。

所有用例把存储指到 pytest 的 tmp_path（`QD_FRAGMENT_PATCH_DIR`），并注入假目录
适配器，绝不触碰真实 `skills/` 与真实状态目录。
"""
import json
import time

from app.agent import fragment_patch
from app.agent.utils.jsonl_io import write_jsonl_atomic


class _Info:
    def __init__(self, name, body):
        self.name = name          # 目录名（canonical）
        self.body = body          # 源文正文（决定哈希）
        self.dir_path = ""


class _FakeCatalog:
    """最小适配器：`get(name)` 同时支持目录名与显示名别名。"""

    def __init__(self):
        self._by = {}

    def put(self, info, *aliases):
        self._by[info.name] = info
        for a in aliases:
            self._by[a] = info
        return self

    def get(self, name):
        return self._by.get(str(name or "").strip())


def _setup(monkeypatch, tmp_path, mode="shadow"):
    monkeypatch.setenv("QD_FRAGMENT_PATCH", mode)
    monkeypatch.setenv("QD_FRAGMENT_PATCH_DIR", str(tmp_path))
    catalog = _FakeCatalog()
    info = _Info("market-screener", "body v1")
    catalog.put(info, "市场筛选")
    return catalog, info


def test_same_failure_dedups_and_counts_hits(monkeypatch, tmp_path):
    catalog, _ = _setup(monkeypatch, tmp_path)
    assert fragment_patch.record_failure("market-screener", "数据源超时", catalog=catalog) is True
    assert fragment_patch.record_failure("market-screener", " 数据源超时 \n", catalog=catalog) is True
    items = fragment_patch.load("market-screener", catalog)
    assert len(items) == 1, "归一化后的同一文本只应有一条"
    assert items[0]["hits"] == 2


def test_display_name_and_dir_name_share_one_file(monkeypatch, tmp_path):
    catalog, _ = _setup(monkeypatch, tmp_path)
    assert fragment_patch.record_failure("市场筛选", "参数缺失", catalog=catalog) is True
    # 目录名读取应命中显示名写入的补丁（统一到条目 name）
    assert len(fragment_patch.load("market-screener", catalog)) == 1


def test_source_hash_change_invalidates_old_patch(monkeypatch, tmp_path):
    catalog, info = _setup(monkeypatch, tmp_path)
    fragment_patch.record_failure("market-screener", "旧坑", catalog=catalog)
    assert len(fragment_patch.load("market-screener", catalog)) == 1
    info.body = "body v2"          # 源文变更 ⇒ 旧补丁失效
    assert fragment_patch.load("market-screener", catalog) == []
    fragment_patch.record_failure("market-screener", "新坑", catalog=catalog)
    items = fragment_patch.load("market-screener", catalog)
    assert [i["text"] for i in items] == ["新坑"]


def test_time_decay_orders_by_hits_and_age(monkeypatch, tmp_path):
    catalog, info = _setup(monkeypatch, tmp_path)
    kh = fragment_patch._source_hash(info)
    now = time.time()
    path = fragment_patch._file_for("market-screener")
    write_jsonl_atomic(path, [
        {"ts": now - 90 * 86400, "last_seen": now - 90 * 86400,
         "fragment": "market-screener", "source_hash": kh,
         "kind": "failure", "text": "旧但高频", "hits": 10},
        {"ts": now, "last_seen": now, "fragment": "market-screener",
         "source_hash": kh, "kind": "failure", "text": "新但低频", "hits": 1},
    ])
    # 半衰期 30 天：旧记录 10 × 0.5^3 = 1.25 > 1 ⇒ 旧记录仍排前
    monkeypatch.setenv("QD_FRAGMENT_PATCH_HALFLIFE_DAYS", "30")
    assert fragment_patch.load("market-screener", catalog)[0]["text"] == "旧但高频"
    # 半衰期 10 天：10 × 0.5^9 ≈ 0.02 < 1 ⇒ 新记录反超（衰减真实生效）
    monkeypatch.setenv("QD_FRAGMENT_PATCH_HALFLIFE_DAYS", "10")
    assert fragment_patch.load("market-screener", catalog)[0]["text"] == "新但低频"


def test_shadow_writes_but_does_not_inject(monkeypatch, tmp_path):
    catalog, _ = _setup(monkeypatch, tmp_path, mode="shadow")
    fragment_patch.record_failure("market-screener", "数据源超时", catalog=catalog)
    assert len(fragment_patch.load("market-screener", catalog)) == 1, "shadow 仍要写"
    assert fragment_patch.render("market-screener", catalog) == "", "shadow 不得注入"


def test_active_injects_top_items(monkeypatch, tmp_path):
    catalog, _ = _setup(monkeypatch, tmp_path, mode="active")
    monkeypatch.setenv("QD_FRAGMENT_PATCH_INJECT", "2")
    for t in ("坑一", "坑二", "坑三"):
        fragment_patch.record_failure("market-screener", t, catalog=catalog)
    out = fragment_patch.render("market-screener", catalog)
    assert "[片段补丁·market-screener" in out
    assert out.count("\n- ") == 2, "注入条数受 QD_FRAGMENT_PATCH_INJECT 限制"


def test_off_mode_writes_nothing(monkeypatch, tmp_path):
    catalog, _ = _setup(monkeypatch, tmp_path, mode="off")
    assert fragment_patch.record_failure("market-screener", "数据源超时", catalog=catalog) is False
    assert fragment_patch.render("market-screener", catalog) == ""


def test_corrupted_line_is_skipped(monkeypatch, tmp_path):
    catalog, info = _setup(monkeypatch, tmp_path, mode="active")
    kh = fragment_patch._source_hash(info)
    path = fragment_patch._file_for("market-screener")
    good = {"ts": time.time(), "last_seen": time.time(), "fragment": "market-screener",
            "source_hash": kh, "kind": "failure", "text": "可读补丁", "hits": 1}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{这不是 JSON\n" + json.dumps(good, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    items = fragment_patch.load("market-screener", catalog)
    assert [i["text"] for i in items] == ["可读补丁"], "坏行被跳过、好行照常读"


def test_unknown_fragment_without_hash_never_injects(monkeypatch, tmp_path):
    """拿不到源文正文（无哈希）⇒ 不注入无法校验的补丁。"""
    monkeypatch.setenv("QD_FRAGMENT_PATCH", "active")
    monkeypatch.setenv("QD_FRAGMENT_PATCH_DIR", str(tmp_path))
    catalog = _FakeCatalog().put(_Info("no-body", ""))
    assert fragment_patch.record_failure("no-body", "某错误", catalog=catalog) is True
    assert fragment_patch.load("no-body", catalog) == []
    assert fragment_patch.render("no-body", catalog) == ""