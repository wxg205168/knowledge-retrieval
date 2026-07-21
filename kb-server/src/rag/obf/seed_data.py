# -*- coding: utf-8 -*-
"""每租户 seed（编译期内嵌进 .so）。

本文件为 S1 测试用固定 seed。正式交付时：按租户重新生成 32 字节随机 seed 写入
本文件，再 Cython 编译进 obf .so（seed 成为编译期常量，不落明文配置）。
seed 不进 git。
"""
from __future__ import annotations

SEED: bytes = bytes.fromhex(
    "a3f7b2e94c1d8a6f0b5e7c2d9f4a1b8ec3d7e6f52a1b9c8d7e6f5a4b3c2d1e0f"
)