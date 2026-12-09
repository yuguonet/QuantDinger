# -*- coding: utf-8 -*-
"""三级地址锚定 —— 数值在「落盘原件」里的 (记录/行, JSON pointer) 反查。

用途（方案 §17 P0-1 溯源门分级接地的**锚定层**）：
  给定一个数值 + 一份落盘原件 out_file（JSONL 每行一记录 / 整份 JSON / 纯文本），
  反查该数值出现在哪些 (记录号 Ln / 行号, JSON pointer) —— 确定性、零 LLM、零领域词。
  供对拍与接地门做「先锚定(唯一定位→强溯源)、后比例(弱/未溯源)」的分级判定。

匹配：变体归一 —— 千分位逗号 / 百分号 / 亿·万后缀 / ±容差，视作同一数值（对齐 grounding E2）。
"""
import json
import os
import re

_NUM_TOK = re.compile(r"-?\d+(?:\.\d+)?")


def _norm_num(s):
    """字符串 → float（归一：去千分位逗号、百分号、亿/万后缀）。非数值/空 → None。"""
    if s is None:
        return None
    t = str(s).strip().replace(",", "")
    mult = 1.0
    if t.endswith("亿"):
        mult, t = 1e8, t[:-1]
    elif t.endswith("万"):
        mult, t = 1e4, t[:-1]
    if t.endswith("%"):
        mult, t = 1e-2, t[:-1]
    try:
        return float(t) * mult
    except Exception:
        return None


def _eq(n, v):
    if n is None or v is None:
        return False
    return abs(n - v) <= abs(n) * 1e-6 + 1e-9


def _match(number, leaf):
    """number 是否与 leaf（数值或含嵌入数值的字符串）归一相等。"""
    n = _norm_num(number)
    if n is None:
        return False
    if _eq(n, _norm_num(leaf)):
        return True
    for tok in _NUM_TOK.findall(str(leaf)):
        if _eq(n, _norm_num(tok)):
            return True
    return False


def _walk(obj, prefix=""):
    """遍历 JSON 节点，产出 (pointer, 叶子值)。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k).replace("~", "~0").replace("/", "~1")
            yield from _walk(v, prefix + "/" + key)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, prefix + "/" + str(i))
    else:
        yield (prefix or "/", obj)


def anchor(number, out_file):
    """在 out_file 里反查 number，返回锚点列表 [(记录/行号, pointer), ...]。

    优先级：逐行 JSONL（每行一记录）→ 整份 JSON → 纯文本逐行。确定性、fail-soft（读不到返回空）。
    """
    hits = []
    try:
        with open(out_file, encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
    except Exception:
        return hits
    lines = text.splitlines()
    parsed_any = False
    for ridx, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            if _match(number, line):
                hits.append(("L%d" % ridx, "/"))
            continue
        parsed_any = True
        for ptr, leaf in _walk(obj):
            if _match(number, leaf):
                hits.append(("L%d" % ridx, ptr))
    if not parsed_any:
        try:
            obj = json.loads(text)
            for ptr, leaf in _walk(obj):
                if _match(number, leaf):
                    hits.append(("L1", ptr))
        except Exception:
            for ridx, line in enumerate(lines, 1):
                if _match(number, line):
                    hits.append(("L%d" % ridx, "/"))
    return hits


def anchor_all(numbers, out_files):
    """对一组数值在若干原件上逐一锚定；返回 {number: [(out_file, Ln, ptr), ...]}。"""
    out = {}
    for n in numbers:
        spots = []
        for f in out_files:
            for ln, ptr in anchor(n, f):
                spots.append((f, ln, ptr))
        out[n] = spots
    return out


def _num_tokens(text):
    return _NUM_TOK.findall(text or "")


def _self_test():
    import tempfile
    d = tempfile.mkdtemp()
    jf = os.path.join(d, "a.jsonl")
    with open(jf, "w", encoding="utf-8") as fh:
        fh.write('{"name":"x","last":12.5,"net":56.132,"pct":"7.08%"}\n')
        fh.write('{"name":"y","last":33.4,"rows":[{"v":1.0},{"v":2.5}]}\n')
    pf = os.path.join(d, "b.json")
    with open(pf, "w", encoding="utf-8") as fh:
        fh.write('{"a":{"k":[{"q":561.32}]},"b":"净额 12.30 亿"}')
    assert anchor("12.5", jf) == [("L1", "/last")], anchor("12.5", jf)
    assert ("L1", "/net") in anchor("56.132", jf)
    assert ("L1", "/pct") in anchor("7.08", jf)            # 百分号归一
    assert ("L2", "/rows/1/v") in anchor("2.5", jf)
    assert anchor("999.9", jf) == []
    assert ("L1", "/a/k/0/q") in anchor("561.32", pf)
    assert ("L1", "/b") in anchor("12.30", pf)              # 字符串内嵌数值
    print("GROUNDING_ANCHOR SELF-TEST OK")


if __name__ == "__main__":
    _self_test()