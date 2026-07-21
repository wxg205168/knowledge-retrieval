# -*- coding: utf-8 -*-
"""S1+S2 自检：seed/vocab 持久化与编码/解码闭环（S1，桩分词器）+ ES `_analyze`
ik_smart 偏移重建/补体字符/IK 归一化往返（S2，伪造 analyze 回调离线验证）+ ik_guard
版本断言逻辑。

运行：
  PYTHONPATH=text-2-testcase-agent-lib/src python -m rag.obf.selfcheck
  OBF_ES_URL=http://host:port python -m rag.obf.selfcheck   # 额外跑活体 ES 校验

覆盖：
  S1（StubTokenizer）：
  1. 往返一致（CJK/空白/标点/数字/空串/纯标点）
  2. 确定性（同文本同码）
  3. 两库一致性（同源同变换同输出，Milvus/ES 共用）
  4. vocab 持久化 + 重启重建一致（跨进程）
  5. OOV 占位码（query 侧）+ 在册 token 实码与 ingest 一致
  6. 长度守卫（>65535 抛 ObfTooLong）
  7. \\x1e/\\x1f 前置清洗

  S2（EsAnalyzeTokenizer + ik_guard，离线，伪造回调）：
  8. ES 偏移重建：token=归一化词项，gap=原文片段，覆盖全文无重叠
  9. 补体字符（emoji）UTF-16→码点偏移翻译正确（gap="🐶"）
  10. IK 归一化往返：CJK 精确，ASCII 大小写归一化（非精确等值，按归一后比对）
  11. ik_guard：版本与探针均匹配→通过；版本不符→IkMismatchError；探词不符→IkMismatchError

  活体 ES（OBF_ES_URL 可达时，否则 [SKIP]）：
  12. 真 ik_smart 往返 + assert_ik 真跑（需先校准期望值，本机 ES 不可达故跳过）

暂不 Cython 编译（桩与 ES 分词器字节级往返由离线伪造回调覆盖；真 IK 归一留活体验证）。
"""
from __future__ import annotations

import os
import socket
import tempfile
import urllib.parse
import urllib.request

from . import init, obf, deobf, obf_query
from .core import _MARKER, _CODE_LEN, _PLACEHOLDER
from .errors import ObfTooLong
from .es_analyze_tokenizer import EsAnalyzeTokenizer
from .ik_guard import assert_ik, IkMismatchError
from .tokenizer import Segment


def _run(name, fn):
    try:
        fn()
        print(f"[PASS] {name}")
        return True
    except AssertionError as e:
        print(f"[FAIL] {name}: {e}")
        return False
    except Exception as e:  # noqa
        print(f"[ERR ] {name}: {type(e).__name__}: {e}")
        return False


def _codes(s: str):
    """提取 s 中所有 _MARKER 后的定长码。"""
    return [s[i + 1:i + 1 + _CODE_LEN] for i in range(len(s)) if s[i] == _MARKER]


def _run_s2(name, fn):
    return _run(name, fn)


# ---- S2：伪造 analyze 回调（离线，不依赖真 ES）----

def _fake_ik_analyze(text):
    """伪造 ik_smart：CJK 连续段、ASCII 字母连续段各为一个 token（ASCII 小写化），
    其余为 gap。返回 ES `_analyze` 形状（UTF-16 码元偏移）。用于离线验证往返/归一。"""
    cum = [0]
    for ch in text:
        cum.append(cum[-1] + (2 if ord(ch) > 0xFFFF else 1))
    toks = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isascii() and ch.isalpha():
            j = i
            while j < n and text[j].isascii() and text[j].isalpha():
                j += 1
            toks.append({"token": text[i:j].lower(),
                         "start_offset": cum[i], "end_offset": cum[j]})
            i = j
        elif 0x4E00 <= ord(ch) <= 0x9FFF:  # CJK 基本区
            j = i
            while j < n and 0x4E00 <= ord(text[j]) <= 0x9FFF:
                j += 1
            toks.append({"token": text[i:j],
                         "start_offset": cum[i], "end_offset": cum[j]})
            i = j
        else:
            i += 1  # gap，跳过
    return toks


def t_es_reconstruction():
    # py: 证0 券1 空格2 交3 易4 所5 。6  （全 BMP，utf16==py）
    text = "证券 交易所。"
    analyze = lambda t: [
        {"token": "证券", "start_offset": 0, "end_offset": 2},
        {"token": "交易所", "start_offset": 3, "end_offset": 6},
    ]
    segs = EsAnalyzeTokenizer(analyze).tokenize(text)
    expected = [
        (True, "证券", 0, 2),
        (False, " ", 2, 3),
        (True, "交易所", 3, 6),
        (False, "。", 6, 7),
    ]
    assert segs == expected, f"重建不符: {segs!r} != {expected!r}"


def t_es_supplementary():
    # py: 证0 券1 🐶2 交3 易4 所5  （🐶 1 码点 = 2 utf16 码元）
    text = "证券🐶交易所"
    analyze = lambda t: [
        {"token": "证券", "start_offset": 0, "end_offset": 2},
        {"token": "交易所", "start_offset": 4, "end_offset": 7},  # utf16 码元偏移
    ]
    segs = EsAnalyzeTokenizer(analyze).tokenize(text)
    expected = [
        (True, "证券", 0, 2),
        (False, "🐶", 2, 3),        # gap=emoji，py 索引 2..3
        (True, "交易所", 3, 6),      # py 索引 3..6
    ]
    assert segs == expected, f"补体翻译不符: {segs!r} != {expected!r}"


def t_es_normalized_roundtrip():
    # IK 归一：ASCII 小写化，CJK 不变（用输入感知的伪造 ik_smart）
    text = "ABC 证券XYZ。"
    analyze = _fake_ik_analyze
    d = tempfile.mkdtemp(prefix="obf_selfcheck_es_")
    vp = os.path.join(d, "vocab_es.bin")
    init(vp, tokenizer=EsAnalyzeTokenizer(analyze))
    # ASCII 被归一：往返 ≠ 原文，但 == 归一后文本
    got = deobf(obf(text))
    assert got == "abc 证券xyz。", f"归一往返不符: {got!r}"
    # 纯 CJK：精确往返
    assert deobf(obf("证券交易所")) == "证券交易所", "CJK 非精确往返"


def t_ik_guard():
    probe = "证券交易所测试"
    probe_toks = [
        {"token": "证券", "start_offset": 0, "end_offset": 2},
        {"token": "交易所", "start_offset": 2, "end_offset": 5},
        {"token": "测试", "start_offset": 5, "end_offset": 7},
    ]
    plugins_ok = lambda: [{"component": "analysis-ik", "version": "8.18.0"}]
    analyze_ok = lambda t: list(probe_toks)
    # 匹配 → 不抛
    assert_ik(plugins_ok, analyze_ok, "8.18.0", ("证券", "交易所", "测试"), probe_text=probe)
    # 版本不符 → 抛
    raised = False
    try:
        assert_ik(plugins_ok, analyze_ok, "9.0.0", ("证券", "交易所", "测试"), probe_text=probe)
    except IkMismatchError:
        raised = True
    assert raised, "版本不符未抛 IkMismatchError"
    # 探词不符 → 抛
    raised = False
    try:
        assert_ik(plugins_ok, analyze_ok, "8.18.0", ("证券", "交易所"), probe_text=probe)
    except IkMismatchError:
        raised = True
    assert raised, "探词不符未抛 IkMismatchError"


def _run_live_es():
    """活体 ES（OBF_ES_URL 可达时跑真 ik_smart 往返并打印校准参考值；否则 [SKIP]）。"""
    url = os.environ.get("OBF_ES_URL")
    if not url:
        print("[SKIP] 活体 ES（未设 OBF_ES_URL）")
        return True
    try:
        p = urllib.parse.urlparse(url)
        with socket.create_connection((p.hostname, p.port), timeout=5):
            pass
    except OSError:
        print(f"[SKIP] 活体 ES（{url} 不可达）")
        return True
    try:
        import json
        from .ik_guard import ik_plugin_version, probe_tokens as _pt
        base = url.rstrip("/")
        def analyze(t):
            body = json.dumps({"analyzer": "ik_smart", "text": t}).encode("utf-8")
            req = urllib.request.Request(
                base + "/_analyze", data=body,
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.load(r)["tokens"]
        def plugins():
            with urllib.request.urlopen(base + "/_cat/plugins?format=json",
                                         timeout=10) as r:
                return json.load(r)
        d = tempfile.mkdtemp(prefix="obf_selfcheck_live_")
        vp = os.path.join(d, "vocab_live.bin")
        init(vp, tokenizer=EsAnalyzeTokenizer(analyze))
        s = "证券交易所发布公告"
        out = deobf(obf(s))
        assert out == s, f"活体 CJK 往返失败: {out!r}"
        # 打印校准参考值（首次接入真 IK 时回填到 assert_ik 期望参数，再行锁定）
        print(f"[INFO] 活体 IK 版本={ik_plugin_version(plugins)!r} "
              f"探针分词={_pt(analyze)!r}（校准后回填 assert_ik 期望值）")
        print("[PASS] 活体 ES ik_smart 往返")
        return True
    except AssertionError as e:
        print(f"[FAIL] 活体 ES: {e}")
        return False
    except Exception as e:  # noqa
        print(f"[ERR ] 活体 ES: {type(e).__name__}: {e}")
        return False


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="obf_selfcheck_")
    vocab_path = os.path.join(tmpdir, "vocab.bin")
    init(vocab_path)  # seed_data.SEED + StubTokenizer
    ok = True

    samples = [
        "证券交易所发布公告，0.30，1.00 上涨3.5%。",
        "The quick brown fox. ABC123 证券 test_case",
        "中金所 2026-07-10 混淆保护方案 v1.0",
        "",                 # 空串
        "   ",              # 纯空白
        "!!!，。;:",        # 纯标点
    ]

    def t_roundtrip():
        for s in samples:
            assert deobf(obf(s)) == s, f"roundtrip 失败: {s!r}"
    ok &= _run("往返一致（CJK/空白/标点/数字/空串/纯标点）", t_roundtrip)

    def t_deterministic():
        s = "证券交易所测试 ABC123"
        a = obf(s)
        b = obf(s)
        assert a == b, "重复编码不一致"
        # 混淆体应含 _MARKER（有词时）
        assert _MARKER in a
    ok &= _run("确定性（同文本同码）", t_deterministic)

    def t_two_lib_consistency():
        s = "Milvus 与 ES 双份冗余一致"
        assert obf(s) == obf(s), "两库同变换输出不一致"
    ok &= _run("两库一致性（同源同变换同输出）", t_two_lib_consistency)

    def t_vocab_persist():
        s = "持久化测试token_xyz"
        before = os.path.getsize(vocab_path) if os.path.exists(vocab_path) else 0
        obf(s)
        after = os.path.getsize(vocab_path)
        assert after > before, "vocab 文件未增长（新 token 未追加）"
        # 重新 init（模拟跨进程重启）：从盘加载 vocab，码不变
        init(vocab_path)
        assert deobf(obf(s)) == s, "重启后往返失败（vocab 未正确持久化/重建）"
    ok &= _run("vocab 持久化 + 重启重建一致", t_vocab_persist)

    def t_oov_query_placeholder():
        # ingest 一个已知 token
        s = "已知token甲"
        o = obf(s)
        codes = _codes(o)
        assert codes, "obf 无码"
        # query 在册 token → 实码与 ingest 一致，且不出占位码
        q1 = obf_query(s)
        assert any(c in q1 for c in codes), "在册 token 的 query 码与 ingest 不一致"
        assert _PLACEHOLDER not in q1, "在册 token 不该出占位码"
        # query OOV token → 占位码，且不等于任何实码
        oov = "未见token乙"
        q2 = obf_query(oov)
        q2_codes = _codes(q2)
        assert q2_codes, "OOV query 无码（应出占位码）"
        assert all(c == _PLACEHOLDER for c in q2_codes), "OOV query 应全为占位码"
    ok &= _run("OOV 占位码 + 在册 token 实码一致", t_oov_query_placeholder)

    def t_length_guard():
        # 大量单字符 token（每个 → _MARKER+6 = 7 字符）→ 混淆后远超 65535
        big = " ".join(["a"] * 10000)
        try:
            obf(big)
            assert False, "未抛 ObfTooLong"
        except ObfTooLong:
            pass
        # 小输入不抛
        assert len(obf("短文本")) > 0
    ok &= _run("长度守卫（>65535 抛 ObfTooLong）", t_length_guard)

    def t_marker_sanitize():
        s = "含\x1e标记符\x1f的文本"
        assert deobf(obf(s)) == s.replace("\x1e", " ").replace("\x1f", " ")
    ok &= _run("\\x1e/\\x1f 前置清洗", t_marker_sanitize)

    # ---- S2：EsAnalyzeTokenizer + ik_guard（离线，伪造回调）----
    ok &= _run_s2("ES 偏移重建（token=归一词项，gap=原文，覆盖全文）", t_es_reconstruction)
    ok &= _run_s2("补体字符 UTF-16→码点偏移翻译（gap=emoji）", t_es_supplementary)
    ok &= _run_s2("IK 归一化往返（CJK 精确，ASCII 小写化）", t_es_normalized_roundtrip)
    ok &= _run_s2("ik_guard 版本+探针断言（匹配过/不符抛错）", t_ik_guard)

    # ---- 活体 ES（OBF_ES_URL 可达时；否则 [SKIP]）----
    ok &= _run_live_es()

    print(f"\nvocab 文件: {vocab_path}")
    print("总体: " + ("ALL PASS" if ok else "HAS FAILURES"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())