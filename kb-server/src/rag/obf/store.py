# -*- coding: utf-8 -*-
"""vocab 持久化：追加式文件 + HMAC-keystream 流加密 + fcntl 进程锁。

只存 token 字符串；正/逆码表不落盘（码为 (seed, token) 纯函数，由 core.CodeBook
在内存重建，见 §4.1）。

安全说明：此处流加密未做 AEAD 认证。这是有意的简化——vocab 文件单独泄露价值低
（仅 token 列表，无 token→code 映射；真秘密是 seed，编译期内嵌 .so）。加密的目的只是
"不让明文 token 列表直接落盘被 grep"，而非强机密性。若需更强可换标准库外的 AEAD
（如 cryptography 库的 AESGCM），但会引入三方依赖，与"只编 obf 模块、轻依赖"相悖。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import struct
import fcntl
from typing import List

_NONCE_LEN = 16


def _keystream(seed: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(seed, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def _encrypt(seed: bytes, data: bytes) -> bytes:
    nonce = os.urandom(_NONCE_LEN)
    ks = _keystream(seed, nonce, len(data))
    return nonce + bytes(a ^ b for a, b in zip(data, ks))


def _decrypt(seed: bytes, blob: bytes) -> bytes:
    if len(blob) < _NONCE_LEN:
        raise ValueError("vocab 记录损坏（短于 nonce）")
    nonce, ct = blob[:_NONCE_LEN], blob[_NONCE_LEN:]
    ks = _keystream(seed, nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, ks))


class VocabStore:
    """vocab 文件读写。记录格式：4 字节大端长度 + 加密 blob。"""

    def __init__(self, path: str, seed: bytes):
        self.path = path
        self.seed = seed

    def load(self) -> List[str]:
        if not os.path.exists(self.path):
            return []
        tokens: List[str] = []
        with open(self.path, "rb") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                while True:
                    head = f.read(4)
                    if not head:
                        break
                    if len(head) < 4:
                        raise ValueError("vocab 文件损坏（长度前缀不完整）")
                    (ln,) = struct.unpack(">I", head)
                    blob = f.read(ln)
                    if len(blob) != ln:
                        raise ValueError("vocab 文件损坏（记录体不完整）")
                    tokens.append(_decrypt(self.seed, blob).decode("utf-8"))
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return tokens

    def append(self, token: str) -> None:
        """追加一个 token（加密）。进程内并发由 core 的锁串行化；此处 fcntl 防跨进程写交错。"""
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)  # 首次写入时确保 vocab 目录存在（vocab 文件由 open("ab") 创建）
        blob = _encrypt(self.seed, token.encode("utf-8"))
        with open(self.path, "ab") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                f.write(struct.pack(">I", len(blob)))
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)