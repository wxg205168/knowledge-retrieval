# -*- coding: utf-8 -*-
"""obf 模块异常。"""
from __future__ import annotations


class ObfError(Exception):
    """obf 模块基异常。"""


class ObfNotInitialized(ObfError):
    """未 init 即调用 obf/deobf/obf_query。"""


class ObfTooLong(ObfError):
    """混淆后超过 Milvus VARCHAR 上限 65535，调用方应跳过该条并告警（禁止静默截断）。"""


class ObfCollision(ObfError):
    """两 token 算出同一码（概率 10⁻⁶ 量级）。需轮换 seed 并重灌库。"""