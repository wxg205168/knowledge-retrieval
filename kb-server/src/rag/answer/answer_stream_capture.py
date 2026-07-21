# -*- coding: utf-8 -*-
"""
回答流式捕获（list + offset，照搬 ingest_log_capture 的增量轮询模式）

把 AnswerGenerator 流式产出的 token 片段按 session_id 写入 Redis 列表，
前端凭 session_id 增量拉取（LRANGE offset -1），在「智能问答」卡渲染成逐字输出。

与 ingest_log_capture 的区别：
- 不挂 root logger、不用 contextvar；显式传 session_id 给 publish_chunk。
- 每条记录是 {ts, text, done}；done=True 的末条带 final（完整 answer + 忠实度 audit）。
- TTL 30 分钟（问答会话短命，远小于入库 7d）。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

try:
    from commons.redis_builder import StrRedisBuilder
    _REDIS_OK = True
except Exception:  # pragma: no cover
    StrRedisBuilder = None  # type: ignore
    _REDIS_OK = False


_KEY_PREFIX = "answer:stream"
_TTL_SECONDS = 30 * 60


def _key(session_id: str) -> str:
    return f"{_KEY_PREFIX}:{session_id}"


def publish_chunk(
    session_id: str,
    text: str = "",
    done: bool = False,
    final: Optional[Dict[str, Any]] = None,
) -> None:
    """追加一个 token 片段到会话流。done=True 时 final 携带完整 answer + audit。"""
    if not session_id or not _REDIS_OK:
        return
    try:
        r = StrRedisBuilder().instance
        line = json.dumps(
            {
                "ts": datetime.now().strftime("%H:%M:%S"),
                "text": text or "",
                "done": bool(done),
                "final": final,
            },
            ensure_ascii=False,
        )
        r.rpush(_key(session_id), line)
        r.expire(_key(session_id), _TTL_SECONDS)
    except Exception:
        # 流式捕获失败绝不能影响生成主流程
        pass


def publish_event(
    session_id: str,
    event: str,
    payload: Optional[Dict[str, Any]] = None,
    done: bool = False,
) -> None:
    """追加一个结构化事件到会话流（用于检索链路逐轮实时等场景）。

    写入 {ts, event, done, ...payload}。前端按 event 分发：
    - "trace" {domain, trace}：某域当前 trace 快照（逐轮增量）
    - "citations" {citations}：检索完成，下发证据列表
    - "no_evidence" {}：检索无命中，结束
    - 其它事件按需扩展。token/final 仍走 publish_chunk（等价 event="token"）。
    """
    if not session_id or not _REDIS_OK:
        return
    try:
        r = StrRedisBuilder().instance
        line = json.dumps(
            {
                "ts": datetime.now().strftime("%H:%M:%S"),
                "event": event,
                "done": bool(done),
                **(payload or {}),
            },
            ensure_ascii=False,
        )
        r.rpush(_key(session_id), line)
        r.expire(_key(session_id), _TTL_SECONDS)
    except Exception:
        pass


def fetch_chunks(session_id: str, offset: int = 0) -> Dict[str, Any]:
    """前端轮询用：返回 offset 之后的 chunk 列表 + 新 offset + 是否完成 + final。"""
    if not session_id:
        return {"chunks": [], "next_offset": offset, "finished": False}
    if not _REDIS_OK:
        return {"chunks": [], "next_offset": offset, "finished": False}
    try:
        r = StrRedisBuilder().instance
        key = _key(session_id)
        length = int(r.llen(key) or 0)
        if offset >= length:
            return {"chunks": [], "next_offset": length, "finished": False}
        raw = r.lrange(key, max(0, offset), -1) or []
        chunks: List[Dict[str, Any]] = []
        finished = False
        final: Optional[Dict[str, Any]] = None
        for x in raw:
            s = x.decode("utf-8") if isinstance(x, bytes) else str(x)
            try:
                obj = json.loads(s)
            except Exception:
                obj = {"ts": "", "text": s, "done": False, "final": None}
            chunks.append(obj)
            if obj.get("done"):
                finished = True
                final = obj.get("final")
        return {"chunks": chunks, "next_offset": length, "finished": finished, "final": final}
    except Exception as e:
        return {"chunks": [], "next_offset": offset, "finished": False, "error": str(e)}