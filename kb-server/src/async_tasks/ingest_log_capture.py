# -*- coding: utf-8 -*-
"""
入库日志捕获（方案 A：Redis 日志队列 + 前端轮询）

把入库链路（rag.* / async_tasks.* / api.knowledge_add）的日志按 ticket 写入 Redis 列表，
前端凭 ticket 增量拉取（LRANGE offset -1），在入库进度页渲染成实时日志面板。

关键点：
- `current_ticket` 是 contextvars.ContextVar，在 `_task_runner`（runner 线程）与
  `call_split_knowlege_document_task`（子工作线程）入口分别 set —— 新线程不继承父线程上下文，
  必须在各自线程内 set 才能让该线程发出的日志带上 ticket。
- Handler 挂在 root logger，配 _IngestLogFilter：无 ticket 或非白名单 logger 名一律跳过，
  避免抓 pymongo/kombu/urllib3 噪音与无关节点日志。
- Redis：RPUSH 追加（旧→新），超 _MAX_LINES 截断保留最新，TTL 与 ticket 一致（7d）。
- 失败一律吞掉（emit 绝不影响入库主流程）。
"""
from __future__ import annotations

import json
import logging
import traceback
from contextvars import ContextVar
from datetime import datetime
from typing import Optional

try:
    from commons.redis_builder import StrRedisBuilder
    _REDIS_OK = True
except Exception:  # pragma: no cover
    StrRedisBuilder = None  # type: ignore
    _REDIS_OK = False


# 当前线程绑定的入库 ticket；非 None 时该线程的入库日志才会被捕获
current_ticket: ContextVar[Optional[str]] = ContextVar("ingest_current_ticket", default=None)

_LOG_KEY_PREFIX = "knowledge_add:logs"
_MAX_LINES = 1000
_TTL_SECONDS = 7 * 24 * 60 * 60

# 仅捕获这些 logger（及其子 logger）发出的记录
_ALLOWED_PREFIXES = ("rag", "async_tasks", "api.knowledge_add")


def log_key(ticket: str) -> str:
    return f"{_LOG_KEY_PREFIX}:{ticket}"


class _IngestLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if current_ticket.get() is None:
            return False
        name = record.name or ""
        if name in _ALLOWED_PREFIXES:
            return True
        return any(name.startswith(p + ".") for p in _ALLOWED_PREFIXES)


class IngestLogCaptureHandler(logging.Handler):
    """把入库链路日志按 ticket 写入 Redis 列表。"""

    def __init__(self, level: int = logging.INFO) -> None:
        super().__init__(level=level)
        self._redis = None

    def _redis_instance(self):
        if not _REDIS_OK:
            return None
        if self._redis is None:
            try:
                self._redis = StrRedisBuilder().instance
            except Exception:
                self._redis = None
        return self._redis

    def emit(self, record: logging.LogRecord) -> None:
        try:
            ticket = current_ticket.get()
            if not ticket:
                return
            r = self._redis_instance()
            if r is None:
                return
            msg = record.getMessage()
            if record.exc_info:
                msg = (msg or "") + "\n" + "".join(traceback.format_exception(*record.exc_info))
            line = json.dumps(
                {
                    "ts": datetime.now().strftime("%H:%M:%S"),
                    "level": record.levelname,
                    "logger": record.name,
                    "msg": msg,
                },
                ensure_ascii=False,
            )
            key = log_key(ticket)
            length = r.rpush(key, line)
            r.expire(key, _TTL_SECONDS)
            if length > _MAX_LINES:
                r.ltrim(key, -_MAX_LINES, -1)
        except Exception:
            # 日志捕获失败绝不能影响入库主流程
            pass


_handler_instance: Optional[IngestLogCaptureHandler] = None


def install() -> None:
    """挂载 handler 到 root logger（幂等）。须在 logs.initialize 之后调用。"""
    global _handler_instance
    if _handler_instance is not None:
        return
    h = IngestLogCaptureHandler()
    h.addFilter(_IngestLogFilter())
    logging.getLogger().addHandler(h)
    _handler_instance = h


def fetch_logs(ticket: str, offset: int = 0) -> dict:
    """前端轮询用：返回 offset 之后的日志行 + 新 offset。"""
    if not ticket:
        return {"lines": [], "next_offset": offset}
    if not _REDIS_OK:
        return {"lines": [], "next_offset": offset}
    try:
        r = StrRedisBuilder().instance
        key = log_key(ticket)
        length = int(r.llen(key) or 0)
        if offset >= length:
            return {"lines": [], "next_offset": length}
        start = max(0, offset)
        raw = r.lrange(key, start, -1) or []
        lines = []
        for x in raw:
            s = x.decode("utf-8") if isinstance(x, bytes) else str(x)
            try:
                lines.append(json.loads(s))
            except Exception:
                lines.append({"ts": "", "level": "INFO", "logger": "", "msg": s})
        return {"lines": lines, "next_offset": length}
    except Exception as e:
        return {"lines": [], "next_offset": offset, "error": str(e)}


# 模块导入即安装（dynamic_import_modules("async_tasks") 在 logs.initialize 之后执行）
install()