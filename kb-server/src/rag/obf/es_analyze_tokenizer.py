# -*- coding: utf-8 -*-
"""ES `_analyze`(ik_smart) 分词器（S2）。

用 ES 的 ik_smart 替换 S1 的 StubTokenizer，保持 tokenize() 契约不变：
tokenize(text) -> List[Segment]，连续划分 text（无重叠、覆盖全文）。
  Segment = (is_token, value, start, end)
    - token value = ES 归一化词项（作 vocab key；IK 会做 ASCII 小写化等归一，故
      ingest/query 两侧同分词器同归一 → 同 key 同码，而 deobf 还原的是归一化词，
      CJK 精确、ASCII 大小写归一化——设计稿 §5.1 接受）
    - gap   value = 原文未切分片段（空格/标点/emoji 等，原样穿过，不被归一）
    - start/end = Python 码点索引（由 ES 的 UTF-16 码元偏移翻译而来；仅参考，core 不用）

ik_smart 非重叠切分 + 偏移量 → 精确重建原文（设计稿 §5.1）。

解耦：本类不直接依赖 elasticsearch 库；调用方注入 analyze(text)->tokens 回调，
tokens 为 ES `_analyze` 原样返回的 dict 列表（含 token/start_offset/end_offset）。
这样 obf 模块 Cython 编译时只依赖标准库（hashlib/hmac/struct/fcntl/bisect），
ES 客户端构造与连接管理留在应用层，不进 .so。

注意 ES 偏移量为 UTF-16 码元索引（Java String），Python str 按码点索引；对 BMP
字符二者一致，对补体字符（emoji 等，1 码点=2 码元）不一致，故做翻译。
"""
from __future__ import annotations

import bisect
from typing import Callable, List

from .tokenizer import Tokenizer, Segment

AnalyzeFn = Callable[[str], List[dict]]


def _utf16_cumulative(s: str) -> List[int]:
    """cum[i] = s[:i] 的 UTF-16 码元长度（i 为 Python 码点索引，0..len(s)）。"""
    cum = [0]
    for ch in s:
        cum.append(cum[-1] + (2 if ord(ch) > 0xFFFF else 1))
    return cum


def _u16_to_py(cum: List[int], u: int) -> int:
    """UTF-16 码元偏移 u → Python 码点索引（token 边界落在字符边界上）。"""
    return bisect.bisect_right(cum, u) - 1


class EsAnalyzeTokenizer(Tokenizer):
    """调 ES `_analyze`(ik_smart) 切分文本，重建 token+gap 段序列。"""

    def __init__(self, analyze: AnalyzeFn, analyzer_name: str = "ik_smart"):
        self._analyze = analyze
        self._analyzer = analyzer_name

    def tokenize(self, text: str) -> List[Segment]:
        tokens = self._analyze(text)
        # 按起始偏移排序；防御非重叠假设（ik_smart 保证，但仍稳健处理）
        tokens = sorted(tokens, key=lambda t: t.get("start_offset", 0))
        cum = _utf16_cumulative(text)
        n = len(text)
        segs: List[Segment] = []
        cur = 0  # Python 码点游标
        for t in tokens:
            tok = t.get("token")
            if not tok:
                continue
            s_py = _u16_to_py(cum, int(t["start_offset"]))
            e_py = _u16_to_py(cum, int(t["end_offset"]))
            if e_py <= s_py:
                continue
            if s_py < cur:
                # 与前一段重叠/回退：跳过本 token（不应发生在 ik_smart，防御性处理）
                continue
            if s_py > cur:
                segs.append((False, text[cur:s_py], cur, s_py))  # gap：原文未切分片段
            segs.append((True, tok, s_py, e_py))  # token：ES 归一化词项（vocab key）
            cur = e_py
        if cur < n:
            segs.append((False, text[cur:n], cur, n))  # 尾部 gap
        return segs