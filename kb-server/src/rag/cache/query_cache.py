# -*- coding: utf-8 -*-
"""
RAG 查询结果缓存模块
使用现有 Redis 依赖，无需新增包
"""

import json
import hashlib
import threading
from typing import Any, Dict, List, Optional
from functools import lru_cache

try:
    from redis import Redis
    REDIS_AVAILABLE = True
except ImportError:
    REDIS_AVAILABLE = False

try:
    from commons.logs import get_logger
    logger = get_logger(__name__)
except Exception:
    import logging
    logger = logging.getLogger(__name__)


class RAGQueryCache:
    """
    RAG 查询结果缓存 - 使用 Redis

    缓存键格式：rag:cache:{domain}:{level}:{top_k}:{query_hash}
    TTL: 默认 1 小时
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls, redis_host='localhost', redis_port=6379, ttl=3600):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, redis_host='localhost', redis_port=6379, ttl=3600):
        if getattr(self, '_initialized', False):
            return

        self.ttl = ttl
        self.prefix = "rag:cache:"

        # L1: 进程内缓存 (LRU)
        self._l1_cache = {}
        self._l1_lock = threading.Lock()
        self._l1_maxsize = 1000

        # L2: Redis 缓存
        if REDIS_AVAILABLE:
            try:
                self.redis = Redis(host=redis_host, port=redis_port, decode_responses=True)
                logger.info("Redis 缓存已启用")
            except Exception as e:
                logger.warn(f"Redis 连接失败，缓存降级为内存模式：{e}")
                self.redis = None
        else:
            self.redis = None

        self._initialized = True

    def _build_key(self, query: str, domain: str, level: str, top_k: int) -> str:
        """构建缓存键"""
        query_hash = hashlib.md5(query.encode('utf-8')).hexdigest()
        return f"{domain}:{level}:{top_k}:{query_hash}"

    def get(self, query: str, domain: str, level: str, top_k: int) -> Optional[Dict]:
        """获取缓存结果"""
        key = self._build_key(query, domain, level, top_k)

        # L1 检查
        with self._l1_lock:
            if key in self._l1_cache:
                logger.debug(f"L1 缓存命中：{key}")
                return self._l1_cache[key]

        # L2 检查
        if self.redis:
            try:
                cached = self.redis.get(f"{self.prefix}{key}")
                if cached:
                    result = json.loads(cached)
                    # 回写 L1
                    with self._l1_lock:
                        if len(self._l1_cache) >= self._l1_maxsize:
                            # 简单 LRU: 移除最早的一个
                            oldest = next(iter(self._l1_cache))
                            del self._l1_cache[oldest]
                        self._l1_cache[key] = result
                    logger.info(f"L2 缓存命中：{key}")
                    return result
            except Exception as e:
                logger.warn(f"L2 缓存读取失败：{e}")

        return None

    def set(self, query: str, result: Dict, domain: str, level: str, top_k: int) -> bool:
        """设置缓存结果"""
        key = self._build_key(query, domain, level, top_k)

        # 写入 L1
        with self._l1_lock:
            if len(self._l1_cache) >= self._l1_maxsize:
                oldest = next(iter(self._l1_cache))
                del self._l1_cache[oldest]
            self._l1_cache[key] = result

        # 写入 L2
        if self.redis:
            try:
                self.redis.setex(f"{self.prefix}{key}", self.ttl, json.dumps(result, ensure_ascii=False))
                logger.debug(f"L2 缓存写入：{key}")
                return True
            except Exception as e:
                logger.warn(f"L2 缓存写入失败：{e}")

        return False

    def invalidate(self, domain: str = None) -> int:
        """
        失效缓存
        domain: 指定领域，None 则清空全部
        返回失效的键数量
        """
        count = 0

        # 清空 L1
        with self._l1_lock:
            if domain:
                keys_to_delete = [k for k in self._l1_cache if k.startswith(f"{domain}:")]
                for k in keys_to_delete:
                    del self._l1_cache[k]
                count += len(keys_to_delete)
            else:
                count = len(self._l1_cache)
                self._l1_cache.clear()

        # 清空 L2
        if self.redis:
            try:
                if domain:
                    pattern = f"{self.prefix}{domain}:*"
                    keys = self.redis.keys(pattern)
                    if keys:
                        self.redis.delete(*keys)
                        count += len(keys)
                else:
                    pattern = f"{self.prefix}*"
                    keys = self.redis.keys(pattern)
                    if keys:
                        self.redis.delete(*keys)
                        count += len(keys)
            except Exception as e:
                logger.warn(f"Redis 清理失败：{e}")

        logger.info(f"缓存失效完成，共清理 {count} 个键")
        return count


# 全局单例
_cache_instance = None

def get_query_cache(redis_host='localhost', redis_port=6379, ttl=3600) -> RAGQueryCache:
    """获取缓存单例"""
    global _cache_instance
    if _cache_instance is None:
        _cache_instance = RAGQueryCache(redis_host=redis_host, redis_port=redis_port, ttl=ttl)
    return _cache_instance


# 向量嵌入缓存 (使用 lru_cache)
class EmbeddingCache:
    """
    向量嵌入缓存 - 使用 functools.lru_cache
    无需 Redis，纯内存实现
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if getattr(self, '_initialized', False):
            return
        self._embed_cache = {}
        self._lock = threading.Lock()
        self._maxsize = 10000
        self._initialized = True

    def _hash(self, text: str) -> str:
        return hashlib.md5(text.encode('utf-8')).hexdigest()

    def get(self, query: str) -> Optional[List[float]]:
        key = self._hash(query)
        with self._lock:
            return self._embed_cache.get(key)

    def set(self, query: str, embedding: List[float]) -> None:
        key = self._hash(query)
        with self._lock:
            if len(self._embed_cache) >= self._maxsize:
                oldest = next(iter(self._embed_cache))
                del self._embed_cache[oldest]
            self._embed_cache[key] = embedding

    def get_or_compute(self, query: str, compute_fn) -> List[float]:
        """获取或计算嵌入"""
        result = self.get(query)
        if result is not None:
            return result

        result = compute_fn(query)
        self.set(query, result)
        return result
