# -*- coding: utf-8 -*-
"""
原始文件归档存储（混淆保存）
================================

把上传的原始文件字节以**密文**形式落到对象存储（MinIO / S3 兼容），并在 Redis 里
登记元数据 + 计数，供「归档统计」与未来「下载/回溯」使用。

三层职责（单文件内分区，后续可拆）：

(a) ObfCipher —— HMAC-SHA256 流密码 XOR + HMAC 校验位（纯 stdlib）
    与 rag/obf/store.py 加密 vocab 文件的 keystream-XOR 同款思路，无 cryptography 依赖。
    落盘的是密文（nonce + XOR 密文 + tag），防明文落盘、可逆、带 HMAC 防篡改。

(b) MinIOS3Client —— 最小 S3 SigV4 客户端（requests + stdlib）
    容器内无 boto3/minio-py，用 requests 手搓 SigV4 签名，仅 PutBucket/PutObject/
    GetObject/HeadObject/DeleteObject。path-style，与 MinIO 默认一致。

(c) RawFileStore —— 编排（cipher + s3 + redis）
    save / load / stats；强一致（save 失败抛异常，由入库链路上层捕获标记失败）。

设计要点：
- 不加依赖、不 rebuild 镜像（纯 stdlib + requests，均已就位）。
- 幂等计数：同 doc_id 重导只重 put 对象，不重复计数（HEXISTS 判定）。
- seed 缺失 → init 抛错（强一致）。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import struct
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from commons.confs import Configer
from commons import logs

try:
    from commons.redis_builder import StrRedisBuilder
    _REDIS_OK = True
except Exception:
    StrRedisBuilder = None  # type: ignore
    _REDIS_OK = False


class ObfError(Exception):
    """混淆加/解密失败（seed 缺失、密文损坏、HMAC 校验不过）。"""


# ---------------------------------------------------------------------------
# (a) 流密码：HMAC-SHA256 keystream XOR + HMAC 校验位
# ---------------------------------------------------------------------------

_NONCE_LEN = 16
_TAG_LEN = 16
_BLOCK = 32  # SHA256 输出 32 字节


class ObfCipher:
    """对称流密码：seed 驱动的 HMAC-SHA256 keystream，与明文 XOR；末尾附 HMAC 校验位。"""

    def __init__(self, seed: bytes):
        if not seed or len(seed) < 16:
            raise ObfError("ObfCipher: seed 至少 16 字节")
        self._seed = seed

    @classmethod
    def from_hex(cls, hex_seed: str) -> "ObfCipher":
        try:
            return cls(bytes.fromhex(hex_seed or ""))
        except Exception as e:
            raise ObfError(f"ObfCipher: seed hex 解析失败：{e}")

    def _keystream(self, nonce: bytes, length: int) -> bytes:
        """生成长度 length 的密钥流。"""
        out = bytearray()
        i = 0
        while len(out) < length:
            block = hmac.new(self._seed, nonce + struct.pack(">Q", i), hashlib.sha256).digest()
            out.extend(block)
            i += 1
        return bytes(out[:length])

    def encrypt(self, plain: bytes) -> bytes:
        if plain is None:
            raise ObfError("ObfCipher.encrypt: plain is None")
        nonce = os.urandom(_NONCE_LEN)
        ks = self._keystream(nonce, len(plain))
        ct = bytes(p ^ k for p, k in zip(plain, ks))
        tag = hmac.new(self._seed, b"tag" + nonce + ct, hashlib.sha256).digest()[:_TAG_LEN]
        return nonce + ct + tag

    def decrypt(self, blob: bytes) -> bytes:
        if not blob or len(blob) < _NONCE_LEN + _TAG_LEN:
            raise ObfError("ObfCipher.decrypt: 密文过短")
        nonce = blob[:_NONCE_LEN]
        tag = blob[-_TAG_LEN:]
        ct = blob[_NONCE_LEN:-_TAG_LEN]
        expect = hmac.new(self._seed, b"tag" + nonce + ct, hashlib.sha256).digest()[:_TAG_LEN]
        if not hmac.compare_digest(tag, expect):
            raise ObfError("ObfCipher.decrypt: HMAC 校验失败（seed 不匹配或密文被篡改）")
        ks = self._keystream(nonce, len(ct))
        return bytes(c ^ k for c, k in zip(ct, ks))


# ---------------------------------------------------------------------------
# (b) 最小 S3 SigV4 客户端（requests + stdlib）
# ---------------------------------------------------------------------------

class MinIOS3Client:
    """path-style S3 客户端，支持 MinIO。仅实现归档所需的最小操作集。"""

    def __init__(self, endpoint: str, region: str, access_key: str, secret_key: str, bucket: str):
        self._endpoint = endpoint.rstrip("/")
        self._region = region or "us-east-1"
        self._ak = access_key
        self._sk = secret_key.encode("utf-8")
        self._bucket = bucket
        if not self._ak or not self._sk:
            raise ObfError("MinIOS3Client: access_key/secret_key 不能为空")
        if not self._bucket:
            raise ObfError("MinIOS3Client: bucket 不能为空")

    @property
    def bucket(self) -> str:
        return self._bucket

    # ---- SigV4 签名 ----

    def _sign_headers(self, method: str, key: str, body: bytes, extra_headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """生成 SigV4 签名请求头。path-style：URL 为 {endpoint}/{bucket}/{key}。"""
        from urllib.parse import quote

        host = self._endpoint.split("://", 1)[-1]  # 去掉 scheme
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        payload_hash = hashlib.sha256(body or b"").hexdigest()

        # canonical URI（path-style）：有 key → /{bucket}/{key}；无 key（建桶 PUT /{bucket}）→ /{bucket}
        if key:
            canonical_uri = "/" + self._bucket + "/" + quote(key, safe="/")
        else:
            canonical_uri = "/" + self._bucket

        headers: Dict[str, str] = {
            "host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if extra_headers:
            headers.update(extra_headers)

        # 签名头按小写字母序
        signed_names = sorted(headers.keys())
        canonical_headers = "".join(f"{n}:{headers[n].strip()}\n" for n in signed_names)
        signed_headers = ";".join(signed_names)

        canonical_request = "\n".join([
            method.upper(),
            canonical_uri,
            "",  # query string
            canonical_headers,
            signed_headers,
            payload_hash,
        ])

        scope = f"{date_stamp}/{self._region}/s3/aws4_request"
        string_to_sign = "\n".join([
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ])

        k_date = hmac.new(b"AWS4" + self._sk, date_stamp.encode("utf-8"), hashlib.sha256).digest()
        k_region = hmac.new(k_date, self._region.encode("utf-8"), hashlib.sha256).digest()
        k_service = hmac.new(k_region, b"s3", hashlib.sha256).digest()
        k_signing = hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        auth = (
            f"AWS4-HMAC-SHA256 Credential={self._ak}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        headers["authorization"] = auth
        # 返回时不含 host（requests 自己设）
        return {k: v for k, v in headers.items() if k != "host"}

    def _url(self, key: str) -> str:
        from urllib.parse import quote
        return f"{self._endpoint}/{self._bucket}/{quote(key or '', safe='/')}"

    # ---- 操作 ----

    def ensure_bucket(self) -> None:
        """创建 bucket，已存在则忽略。"""
        url = f"{self._endpoint}/{self._bucket}"
        headers = self._sign_headers("PUT", "", b"")
        resp = requests.put(url, headers=headers, timeout=10)
        # 200 新建；409 BucketAlreadyOwnedByYou / BucketAlreadyExists 视为成功
        if resp.status_code in (200, 409):
            return
        body = resp.text[:300]
        if "BucketAlreadyOwned" in body or "BucketAlreadyExists" in body:
            return
        raise ObfError(f"ensure_bucket 失败 [{resp.status_code}]: {body}")

    def put_object(self, key: str, blob: bytes) -> None:
        headers = self._sign_headers("PUT", key, blob)
        resp = requests.put(self._url(key), headers=headers, data=blob, timeout=120)
        if resp.status_code != 200:
            raise ObfError(f"put_object 失败 [{resp.status_code}] key={key}: {resp.text[:300]}")

    def get_object(self, key: str) -> bytes:
        headers = self._sign_headers("GET", key, b"")
        resp = requests.get(self._url(key), headers=headers, timeout=120)
        if resp.status_code != 200:
            raise ObfError(f"get_object 失败 [{resp.status_code}] key={key}: {resp.text[:200]}")
        return resp.content

    def head_object(self, key: str) -> bool:
        headers = self._sign_headers("HEAD", key, b"")
        resp = requests.head(self._url(key), headers=headers, timeout=30)
        return resp.status_code == 200

    def delete_object(self, key: str) -> None:
        headers = self._sign_headers("DELETE", key, b"")
        resp = requests.delete(self._url(key), headers=headers, timeout=30)
        if resp.status_code not in (200, 204, 404):
            raise ObfError(f"delete_object 失败 [{resp.status_code}] key={key}: {resp.text[:200]}")


# ---------------------------------------------------------------------------
# (c) RawFileStore：编排 cipher + s3 + redis
# ---------------------------------------------------------------------------

_ALGO = "hmac-xor-v1"
_GLOBAL = "__global__"


@dataclass
class StoredMeta:
    filename: str
    mime: str
    size: int
    enc_size: int
    algo: str
    created_at: str
    knowledge_type: str = ""  # RULE/TESTCASE/API/MAPPING/QA；用于原始文件页按知识类型过滤

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _guess_mime(filename: str) -> str:
    mime, _ = mimetypes.guess_type(filename or "")
    return mime or "application/octet-stream"


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _redis():
    if not _REDIS_OK:
        return None
    try:
        return StrRedisBuilder().instance
    except Exception as e:
        logs.warn(f"raw_store: Redis 初始化失败：{e}")
        return None


class RawFileStore:
    """原始文件归档：加密 → S3 → Redis 元数据/计数。"""

    def __init__(self, conf: Optional[Configer] = None, config_key: str = "raw_store"):
        self._conf = conf or Configer()
        cfg: Dict[str, Any] = self._conf.find_first_value(f"$.{config_key}") or {}
        self._enabled = bool(cfg.get("enabled", True))
        if not self._enabled:
            self._s3 = None
            self._cipher = None
            self._redis = None
            return

        # P1-K:敏感凭据支持环境变量外置,优先 env > 配置。
        # seed: OBF_SEED;MinIO access_key/secret_key: RAW_ACCESS_KEY/RAW_SECRET_KEY。
        # 避免把混淆种子与对象存储凭据随 config-dev.json 分发进镜像/源码仓库。
        seed_hex = (os.environ.get("OBF_SEED") or "").strip() or str(cfg.get("seed") or "").strip()
        if not seed_hex:
            raise ObfError("raw_store: enabled=true 但 seed 缺失(配置或 OBF_SEED 环境变量均未提供)")
        self._cipher = ObfCipher.from_hex(seed_hex)
        self._s3 = MinIOS3Client(
            endpoint=(os.environ.get("RAW_ENDPOINT") or "").strip() or str(cfg.get("endpoint") or "http://kb-minio:9000"),
            region=str(cfg.get("region") or "us-east-1"),
            access_key=(os.environ.get("RAW_ACCESS_KEY") or "").strip() or str(cfg.get("access_key") or ""),
            secret_key=(os.environ.get("RAW_SECRET_KEY") or "").strip() or str(cfg.get("secret_key") or ""),
            bucket=(os.environ.get("RAW_BUCKET") or "").strip() or str(cfg.get("bucket") or "kb-raw-files"),
        )
        self._redis = _redis()
        # 确保 bucket 存在（强一致：失败抛错，阻断服务启动期使用）
        self._s3.ensure_bucket()
        self._bucket = self._s3.bucket

    # ---- 配置级 helper ----

    @staticmethod
    def enabled(conf: Optional[Configer] = None, config_key: str = "raw_store") -> bool:
        cfg = (conf or Configer()).find_first_value(f"$.{config_key}") or {}
        return bool(cfg.get("enabled", True))

    @property
    def is_enabled(self) -> bool:
        return self._enabled

    # ---- 元数据 / 计数（Redis） ----

    def _meta_key(self, domain: str, doc_id: str) -> str:
        return f"raw:meta:{domain}:{doc_id}"

    def _count_key(self, domain: str) -> str:
        return f"raw:count:{domain}"

    def _today_key(self) -> str:
        return f"raw:today:{_today_str()}"

    def set_knowledge_type(self, domain: str, doc_id: str, knowledge_type: str) -> bool:
        """回填某归档元数据的 knowledge_type 字段（用于旧归档补类型，不改对象本身）。
        元数据不存在则不写入。返回是否写入成功。"""
        if not self._enabled or not self._redis:
            return False
        mkey = self._meta_key(domain, doc_id)
        if not self._redis.exists(mkey):
            return False
        try:
            self._redis.hset(mkey, "knowledge_type", (knowledge_type or "").strip().upper())
            return True
        except Exception as e:
            logs.warn(f"raw_store: 回填 knowledge_type 失败 {domain}/{doc_id}: {e}")
            return False

    def _read_meta(self, domain: str, doc_id: str) -> Optional[StoredMeta]:
        if not self._redis:
            return None
        try:
            raw = self._redis.hgetall(self._meta_key(domain, doc_id))
            if not raw:
                return None
            # decode 可能 bytes/str
            g = {k.decode() if isinstance(k, bytes) else k: (v.decode() if isinstance(v, bytes) else v) for k, v in raw.items()}
            return StoredMeta(
                filename=str(g.get("filename") or ""),
                mime=str(g.get("mime") or ""),
                size=int(g.get("size") or 0),
                enc_size=int(g.get("enc_size") or 0),
                algo=str(g.get("algo") or _ALGO),
                created_at=str(g.get("created_at") or ""),
                knowledge_type=str(g.get("knowledge_type") or ""),
            )
        except Exception as e:
            logs.warn(f"raw_store: read_meta 失败 {domain}/{doc_id}: {e}")
            return None

    def _write_meta_and_count(self, domain: str, doc_id: str, meta: StoredMeta) -> bool:
        """写元数据并（仅新对象）累加计数。返回是否为首次写入（用于幂等）。"""
        if not self._redis:
            return False
        mkey = self._meta_key(domain, doc_id)
        first = not self._redis.exists(mkey)
        pipe = self._redis.pipeline()
        pipe.hset(mkey, mapping={
            "filename": meta.filename,
            "mime": meta.mime,
            "size": meta.size,
            "enc_size": meta.enc_size,
            "algo": meta.algo,
            "created_at": meta.created_at,
            "knowledge_type": meta.knowledge_type,
        })
        if first:
            pipe.hincrby(self._count_key(domain), "files", 1)
            pipe.hincrby(self._count_key(domain), "bytes", meta.size)
            pipe.hincrby(self._count_key(_GLOBAL), "files", 1)
            pipe.hincrby(self._count_key(_GLOBAL), "bytes", meta.size)
            pipe.sadd(self._today_key(), doc_id)
        pipe.execute()
        return first

    # ---- 公开 API ----

    def save(self, domain: str, doc_id: str, file_bytes: bytes, filename: str, mime: Optional[str] = None,
             knowledge_type: str = "") -> StoredMeta:
        """加密并归档原始文件。强一致：任何步骤失败抛异常，由上层标记入库失败。"""
        if not self._enabled:
            raise ObfError("raw_store: 未启用")
        if not domain or not doc_id:
            raise ObfError("raw_store.save: domain/doc_id 不能为空")
        if file_bytes is None:
            raise ObfError("raw_store.save: file_bytes is None")

        blob = self._cipher.encrypt(file_bytes)
        key = f"{domain}/{doc_id}"
        self._s3.put_object(key, blob)

        meta = StoredMeta(
            filename=filename or "",
            mime=mime or _guess_mime(filename or ""),
            size=len(file_bytes),
            enc_size=len(blob),
            algo=_ALGO,
            created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            knowledge_type=(knowledge_type or "").strip().upper(),
        )
        self._write_meta_and_count(domain, doc_id, meta)
        logs.info(f"raw_store: 已归档 domain={domain} doc_id={doc_id} size={meta.size} enc={meta.enc_size} first={self._read_meta(domain, doc_id) is not None}")
        return meta

    def load(self, domain: str, doc_id: str) -> Tuple[bytes, Optional[StoredMeta]]:
        """取回并解密原始文件。"""
        if not self._enabled:
            raise ObfError("raw_store: 未启用")
        key = f"{domain}/{doc_id}"
        blob = self._s3.get_object(key)
        plain = self._cipher.decrypt(blob)
        return plain, self._read_meta(domain, doc_id)

    def delete(self, domain: str, doc_id: str, decrement_counters: bool = True) -> Dict[str, Any]:
        """
        删除归档对象与 Redis 元数据。默认递减 raw 计数（raw:count files/bytes + 全局 + 今日集合），
        使首页归档统计反映实际剩余归档量。返回 {raw_deleted, decremented, meta}。
        """
        if not self._enabled:
            return {"raw_deleted": False, "decremented": False, "meta": None}
        key = f"{domain}/{doc_id}"
        meta = self._read_meta(domain, doc_id)
        deleted = False
        try:
            self._s3.delete_object(key)
            deleted = True
        except ObfError:
            # 对象不存在（404）已由 MinIOS3Client 视为成功；其它异常仍吞掉以保证元数据/计数清理
            deleted = True

        decremented = False
        if self._redis:
            try:
                pipe = self._redis.pipeline()
                pipe.delete(self._meta_key(domain, doc_id))
                if decrement_counters and meta is not None:
                    pipe.hincrby(self._count_key(domain), "files", -1)
                    pipe.hincrby(self._count_key(domain), "bytes", -int(meta.size or 0))
                    pipe.hincrby(self._count_key(_GLOBAL), "files", -1)
                    pipe.hincrby(self._count_key(_GLOBAL), "bytes", -int(meta.size or 0))
                    # created_at 形如 "YYYY-MM-DD HH:MM:SS"
                    date_part = (meta.created_at or "")[:10]
                    if date_part:
                        pipe.srem(f"raw:today:{date_part}", doc_id)
                    decremented = True
                pipe.execute()
            except Exception as e:
                logs.warn(f"raw_store: 清理元数据/计数失败 {domain}/{doc_id}: {e}")
        return {"raw_deleted": deleted, "decremented": decremented, "meta": meta.to_dict() if meta else None}

    def list(self, domain: Optional[str] = None) -> List[Dict[str, Any]]:
        """列示归档文件。扫 Redis raw:meta:* 并解析 domain/doc_id；可选 domain 过滤。"""
        if not self._enabled:
            return []
        out: List[Dict[str, Any]] = []
        if not self._redis:
            return out
        try:
            prefix = "raw:meta:"
            for key in self._redis.scan_iter(match=f"{prefix}*"):
                ks = key.decode() if isinstance(key, bytes) else key
                if not ks.startswith(prefix):
                    continue
                rest = ks[len(prefix):]  # {domain}:{doc_id}，doc_id 形如 doc:xxxx（含冒号），domain 为无冒号 ASCII
                if ":" not in rest:
                    continue
                d, did = rest.split(":", 1)
                if not d or not did:
                    continue
                if domain and d != domain:
                    continue
                meta = self._read_meta(d, did)
                if meta is None:
                    continue
                out.append({
                    "domain": d,
                    "doc_id": did,
                    "filename": meta.filename,
                    "mime": meta.mime,
                    "size": meta.size,
                    "enc_size": meta.enc_size,
                    "algo": meta.algo,
                    "created_at": meta.created_at,
                    "knowledge_type": meta.knowledge_type,
                })
        except Exception as e:
            logs.warn(f"raw_store: list 扫描失败: {e}")
        # 按归档时间倒序
        out.sort(key=lambda x: x.get("created_at") or "", reverse=True)
        return out

    def stats(self) -> Dict[str, Any]:
        """归档统计：总量 / 总字节 / 今日新增 / 分域明细。"""
        if not self._enabled:
            return {"enabled": False}
        r = self._redis
        g = {"files": 0, "bytes": 0}
        by_domain: List[Dict[str, Any]] = []
        today_new = 0
        if r:
            try:
                g = r.hgetall(self._count_key(_GLOBAL)) or {}
                for k, v in list(g.items()):
                    g[k] = int(v or 0)
                today_new = r.scard(self._today_key())
            except Exception as e:
                logs.warn(f"raw_store: stats 读全局计数失败: {e}")
            # 分域：扫描 raw:count:* （除 __global__）
            try:
                for key in r.scan_iter(match="raw:count:*"):
                    ks = key.decode() if isinstance(key, bytes) else key
                    domain = ks.rsplit(":", 1)[-1]
                    if not domain or domain == _GLOBAL:
                        continue
                    h = r.hgetall(key) or {}
                    by_domain.append({
                        "domain": domain,
                        "file_count": int((h.get("files") or 0)),
                        "total_bytes": int((h.get("bytes") or 0)),
                    })
            except Exception as e:
                logs.warn(f"raw_store: stats 扫分域计数失败: {e}")
        by_domain.sort(key=lambda x: x["file_count"], reverse=True)
        return {
            "enabled": True,
            "total_files": int(g.get("files") or 0),
            "total_bytes": int(g.get("bytes") or 0),
            "today_new": int(today_new or 0),
            "by_domain": by_domain,
        }