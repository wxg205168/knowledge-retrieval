# -*- coding: utf-8 -*-
"""混淆/解混淆核心（S1：纯 Python，桩分词器）。

后续：S2 接 ES `_analyze`(ik_smart) 替换 StubTokenizer；S3+ 内联读写路径；
最后 Cython 编译本模块为 .so，删 .py。

强约束（见实施方案 §3.1）：
  - obf/deobf/obf_query 均为单条纯函数，不就地修改入参；码为 (seed, token) 纯函数故
    已落库码永不随 vocab 增长而变（关键：旧混淆体永远解得出）。vocab 仅 init 时一次性
    load，无主动跨进程同步（§4.3）；读路径 miss 时懒重载新增 token（见 CodeBook._refresh）。
  - 不暴露任何批量入口（B1）：仅 obf/deobf/obf_query 三个单条 API。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import threading
from typing import Optional, List, Dict

from .errors import ObfError, ObfNotInitialized, ObfTooLong, ObfCollision
from .tokenizer import Tokenizer, StubTokenizer
from .store import VocabStore
from . import seed_data

_MARKER = "\x1e"            # token 码前缀（ES 倒排按此切分）
_CODE_LEN = 10              # 定长码（原 6，码空间 62^6≈5.7e10，百万文档量级即 birthday 碰撞；
                            # 升至 10：62^10≈8.4e17，50% 碰撞需 ~10.8 亿唯一 token，自然语料不可达）
_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_BASE62_N = len(_BASE62)     # 62
_MAX_LEN = 65535            # Milvus VARCHAR 上限（vector_store_service.py:250）
_PLACEHOLDER = "~" * _CODE_LEN  # OOV 占位码（~ 不在 base62，永不与实码碰撞）

# --- B5 反调试（§6.4：轻量，接受 determined root 绕过） ---
# 仅在编译为 .so 时启用：.so 内嵌每租户 seed（真秘密），需抬高运行期调试/内存转储成本；
# dev 纯 .py 仅有测试 seed（非秘密），不启用以保持开发人体工学（可在 py-spy/pytest 下跑）。
# 检测：读 /proc/self/status 的 TracerPid，非 0 = 有 ptrace 附着（gdb/lldb/py-spy/strace -p 等）。
# 响应：抛 ObfError 拒服务（fail-closed，不产出 obf/deobf、不泄露 seed）；不 os._exit 以免误杀
# 生产服务（如运维短暂 py-spy 取样），由上层 upsert/search 既有异常路径记录。
# 副作用：py-spy/perf 等合法 ptrace 工具运行期会触发拒服务——交付文档须写明（S12）。
_COMPILED = __file__.endswith((".so", ".pyd"))


def _tracer_pid() -> int:
    """读 /proc/self/status 的 TracerPid；不可读（非 Linux）或缺失返回 0。"""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("TracerPid:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1])
                    break
    except Exception:
        pass
    return 0


def _check_debug() -> None:
    """被调试（TracerPid!=0）则抛 ObfError 拒服务。仅编译态调用。"""
    if _tracer_pid() != 0:
        raise ObfError("rag.obf 检测到调试器（TracerPid!=0），拒绝运行以保护 seed/码表")


if _COMPILED:
    _check_debug()  # 模块加载期：被附加调试器则 import 即失败 → 服务拒启


class CodeBook:
    """正/逆码表（内存重建，不落盘）。

    码为 (seed, token) 纯函数：code(token) = base62(HMAC(seed, token) mod 62^_CODE_LEN)。
    纯函数保证 vocab 增长时已有 token 的码不变（关键：已落库混淆体不会因新增 token 而解不出）。
    碰撞（两 token 同码，birthday 概率随唯一 token 数 N 升高，N₅₀≈1.18·√(62^L)；
    L=10 时 N₅₀≈10.8 亿，自然语料不可达）在注册期检测并抛 ObfCollision → 轮换 seed 重灌。
    """

    def __init__(self, seed: bytes, store: VocabStore, tokenizer: Tokenizer):
        self.seed = seed
        self.store = store
        self.tokenizer = tokenizer
        self._fwd: Dict[str, str] = {}   # token -> code
        self._rev: Dict[str, str] = {}  # code  -> token
        self._lock = threading.Lock()
        self._loaded_size: Optional[int] = None  # vocab 文件上次加载时的字节数（懒重载判定）
        for tok in store.load():
            self._register(tok, append=False)
        self._sync_file_stat()

    def _sync_file_stat(self) -> None:
        """记录当前 vocab 文件字节数，供 _refresh 判定是否需重载。"""
        try:
            self._loaded_size = os.stat(self.store.path).st_size
        except Exception:
            self._loaded_size = None

    def _refresh(self) -> None:
        """懒同步（§4.3：无主动跨进程同步，仅 miss 时拉）：vocab 文件增长则重载并登记
        新增 token（append=False，不回写、不重算已有码）。跨进程 ingest 追加的新 token
        由此对已运行的读/query 进程可见——修复多进程部署下 deobf 漏码（输出残留 \\x1e+码）
        与 obf_query 出占位码（查询漏命中）的静默错。

        纯函数码不变性：已有 token 的码不变，仅 vocab 扩充；重载只登记 _fwd 中尚无的 token。
        """
        try:
            cur = os.stat(self.store.path).st_size
        except Exception:
            return
        if self._loaded_size is not None and cur == self._loaded_size:
            return  # 文件未变，无需重载
        with self._lock:
            for tok in self.store.load():
                if tok not in self._fwd:
                    self._register(tok, append=False)
            self._loaded_size = cur

    def _code_for(self, token: str) -> str:
        d = hmac.new(self.seed, token.encode("utf-8"), hashlib.sha256).digest()
        n = int.from_bytes(d, "big") % (_BASE62_N ** _CODE_LEN)
        chars: List[str] = []
        for _ in range(_CODE_LEN):
            chars.append(_BASE62[n % _BASE62_N])
            n //= _BASE62_N
        return "".join(reversed(chars))  # 定长 6

    def _register(self, token: str, append: bool) -> str:
        code = self._code_for(token)
        existing = self._rev.get(code)
        if existing is not None and existing != token:
            raise ObfCollision(
                f"码碰撞：token={token!r} 与 {existing!r} 同码 {code}（需轮换 seed 重灌）"
            )
        self._fwd[token] = code
        self._rev[code] = token
        if append:
            self.store.append(token)
        return code

    def has(self, token: str) -> bool:
        return token in self._fwd

    def ensure(self, token: str) -> str:
        """ingest 侧：返回实码；新 token 追加进 vocab 文件。"""
        with self._lock:
            c = self._fwd.get(token)
            if c is not None:
                return c
            return self._register(token, append=True)

    def code_or_placeholder(self, token: str) -> str:
        """query 侧：在册用实码，OOV 用占位码（不追加 vocab、不写索引）。

        miss 时懒重载（_refresh）以吸纳跨进程 ingest 新追加的 token；仍 miss 才出占位码。
        """
        c = self._fwd.get(token)
        if c is None:
            self._refresh()
            c = self._fwd.get(token)
        return c if c is not None else _PLACEHOLDER

    def reverse(self, code: str) -> Optional[str]:
        """读侧：码→token。miss 时懒重载（_refresh）吸纳跨进程新增 token 后再查；仍 miss 返回 None。"""
        tok = self._rev.get(code)
        if tok is None:
            self._refresh()
            tok = self._rev.get(code)
        return tok


# 模块全局单例（init 后设置；Cython 编译后仍为模块级单例）
_cb: Optional[CodeBook] = None
# 退化标志：仅用于 PG 读路径 decode 的兜底装载（ES/IK 启动期不可达时由
# _ensure_obf_for_decode 退化分支 init(decode_only=True) 设置）。置 True 时
# encode_or_skip / query_or_plain 走明文穿透（等价 obf 关闭），避免用 StubTokenizer
# 产生与 ik_smart 进程不一致的码污染索引；decode_or_plain 不受影响（仅需逆码表）。
_decode_only: bool = False


def init(vocab_path: str, seed: Optional[bytes] = None,
         tokenizer: Optional[Tokenizer] = None, decode_only: bool = False) -> None:
    """初始化码表：解密加载 vocab 文件、内存重建正/逆表。可重复调用（重载）。

    decode_only=True：仅装载逆码表供读路径 decode 兜底（PG 读路径在 ES 懒初始化被绕过时用），
    不挂真实分词器（用 StubTokenizer 仅填充结构），并置全局 _decode_only=True，使
    encode_or_skip / query_or_plain 走明文穿透——防止退化进程用 Stub 分词产出错码污染索引。
    """
    global _cb, _decode_only
    s = seed if seed is not None else seed_data.SEED
    store = VocabStore(vocab_path, s)
    _cb = CodeBook(s, store, tokenizer or StubTokenizer())
    _decode_only = bool(decode_only)


def _cb_or_raise() -> CodeBook:
    if _cb is None:
        raise ObfNotInitialized("rag.obf 未 init；请先 init(vocab_path)")
    return _cb


def _sanitize(text: str) -> str:
    """前置清洗：剔除标记符污染（原文极少含 \x1e/\x1f，若有则替为空格）。"""
    return text.replace(_MARKER, " ").replace("\x1f", " ")


def obf(text: str) -> str:
    """编码（ingest 侧）：token→码，gap 原样穿过；新 token 追加 vocab；超 65535 抛 ObfTooLong。

    纯函数：不修改入参，返回新字符串。Milvus 与 ES 共用同一 obf → 两库字节级一致。
    """
    if _COMPILED:
        _check_debug()
    cb = _cb_or_raise()
    text = _sanitize(text)
    out = []
    for is_tok, value, _s, _e in cb.tokenizer.tokenize(text):
        if is_tok:
            out.append(_MARKER + cb.ensure(value))
        else:
            out.append(value)
    s = "".join(out)
    if len(s) > _MAX_LEN:
        raise ObfTooLong(f"混淆后 {len(s)} > {_MAX_LEN}，跳过该条（禁止静默截断）")
    return s


def obf_query(text: str) -> str:
    """查询改写（ES multi_match 前）：在册 token 用实码，OOV 用占位码；不追加 vocab。"""
    if _COMPILED:
        _check_debug()
    cb = _cb_or_raise()
    text = _sanitize(text)
    out = []
    for is_tok, value, _s, _e in cb.tokenizer.tokenize(text):
        if is_tok:
            out.append(_MARKER + cb.code_or_placeholder(value))
        else:
            out.append(value)
    return "".join(out)


def deobf(text: str) -> str:
    """解码（读路径）：遇 _MARKER+定长码 反查得 token，其余字符原样输出。未命中码原样保留。"""
    if _COMPILED:
        _check_debug()
    cb = _cb_or_raise()
    out = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == _MARKER and i + 1 + _CODE_LEN <= n:
            code = text[i + 1:i + 1 + _CODE_LEN]
            tok = cb.reverse(code)
            if tok is not None:
                out.append(tok)
                i += 1 + _CODE_LEN
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def is_initialized() -> bool:
    """obf 是否已 init（码表已装载）。写/读路径据此判断混淆是否启用。

    退化装载（decode_only）也算已 init（逆码表可用，decode 正常），但 encode/query
    侧应另查 is_decode_only() 决定是否真启用混淆。
    """
    return _cb is not None


def is_decode_only() -> bool:
    """是否处于仅解码兜底模式（退化装载）。True 时 encode/query 走明文穿透。"""
    return _decode_only


def encode_or_skip(text: str) -> Optional[str]:
    """写路径便利函数（S3 内联用）。

    返回值：
      - 未 init（混淆未启用）→ 返回原文（明文落盘，保持现有行为不变；启用由启动期
        bootstrap 调 init 控制，故未 init 即等价于关闭混淆）。
      - 已 init → 返回 obf(text)（纯函数，不就地修改入参；Milvus/ES 同输入同输出）。
      - ObfTooLong（混淆后超 65535）→ 返回 None，调用方应跳过该条并告警（禁止静默截断）。

    纯函数：不修改入参，故 ingest_pipeline 先写 Milvus 再写 ES 同一对象不会双重混淆。
    """
    # 退化装载（decode_only）时 obf 未真正启用，走明文（等价 obf 关闭），避免错码污染索引。
    if _cb is None or _decode_only:
        return text
    try:
        return obf(text)
    except ObfTooLong:
        return None


def decode_or_plain(text) -> str:
    """读路径便利函数（S4 内联用）。

      - 未 init 或 text 非 str（如 None）→ 原样返回（休眠，行为不变）。
      - 已 init 且 text 为 str → deobf(text)。

    deobf 对无 `_MARKER` 的文本原样穿过，故迁移期新旧记录混存时安全：新混淆体被解码、
    旧明文不变。此为读路径唯一解混淆边界（domain unit 构造点）；其下游 rerank/返回
    均消费已解码的 h.data.text，无需再调。
    """
    if _cb is None or not isinstance(text, str):
        return text
    return deobf(text)


def query_or_plain(text) -> str:
    """查询改写便利函数（S5 内联用，ES multi_match 前）。

      - 未 init 或 text 非 str → 原样返回（休眠，行为不变）。
      - 已 init 且 text 为 str → obf_query(text)。

    obf_query 与写入侧 obf 共用同一分词器/同一码表、同一 `_MARKER` 拼回：在册 token
    出实码、OOV 出占位码、gap 原样穿过，返回 `\x1e code \x1e code ...` 形态 → 与索引中
    混淆体同形可命中倒排。**不追加 vocab、不写索引**（仅查询侧）。无长度守卫（query 不入
    Milvus VARCHAR，超长由 ES 自行处理）。
    """
    # 退化装载（decode_only）时走明文查询（与索引侧明文一致），避免占位码错配。
    if _cb is None or _decode_only or not isinstance(text, str):
        return text
    return obf_query(text)