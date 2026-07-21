# -*- coding: utf-8 -*-
"""rag.obf 公开 API。Cython 编译后仅暴露单条 obf/deobf/obf_query（B1：无批量入口）。"""
from __future__ import annotations

from .core import init, obf, deobf, obf_query, CodeBook, is_initialized, is_decode_only, encode_or_skip, decode_or_plain, query_or_plain
from .errors import ObfError, ObfNotInitialized, ObfTooLong, ObfCollision
from .tokenizer import Tokenizer, StubTokenizer
from .es_analyze_tokenizer import EsAnalyzeTokenizer
from .ik_guard import IkMismatchError, assert_ik, ik_plugin_version, probe_tokens

__all__ = [
    "init", "obf", "deobf", "obf_query", "CodeBook",
    "is_initialized", "is_decode_only", "encode_or_skip", "decode_or_plain", "query_or_plain",
    "ObfError", "ObfNotInitialized", "ObfTooLong", "ObfCollision",
    "Tokenizer", "StubTokenizer",
    "EsAnalyzeTokenizer",
    "IkMismatchError", "assert_ik", "ik_plugin_version", "probe_tokens",
]