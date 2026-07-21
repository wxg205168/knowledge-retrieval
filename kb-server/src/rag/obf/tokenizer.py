# -*- coding: utf-8 -*-
"""分词器接口 + 桩实现（S1）。

契约：tokenize(text) 返回 Segment 列表，连续划分 text（无重叠、覆盖全文）。
  Segment = (is_token, value, start, end)
    - is_token=True：该段是词，obf 用 `\x1e`+码 替换
    - is_token=False：该段是 gap（空白/标点等），原样穿过

ingest 与 query 两侧用同一 Tokenizer 实例 → 切分一致。
S1 用 StubTokenizer 跑通机制；S2 用 ES `_analyze`(ik_smart) 实现替换，契约不变
（真 IK 切分更细：CJK 成词、ASCII 小写化、个别全角归一，膨胀与归一以真库为准）。
"""
from __future__ import annotations

from typing import List, Tuple

# (是否为词, 文本, 起始, 结束)
Segment = Tuple[bool, str, int, int]


class Tokenizer:
    def tokenize(self, text: str) -> List[Segment]:
        raise NotImplementedError


class StubTokenizer(Tokenizer):
    """桩分词器：连续 alnum 字符为一个 token，其余为 gap。

    无词典，仅用于跑通编码/解码/持久化机制；与真 ik_smart 的区别是它把整段
    CJK 当一个 token（不拆词），故混淆体通常比真库短。这不影响 S1 的机制验证。
    """

    def tokenize(self, text: str) -> List[Segment]:
        segs: List[Segment] = []
        i = 0
        n = len(text)
        while i < n:
            is_tok = text[i].isalnum()
            j = i
            while j < n and text[j].isalnum() == is_tok:
                j += 1
            segs.append((is_tok, text[i:j], i, j))
            i = j
        return segs