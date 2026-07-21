import base64
import ipaddress
import json
import logging
import socket
import time
from datetime import datetime
from typing import Dict, Any, List, Optional
from urllib.parse import urlparse
import requests

from commons import logs
from commons.confs import Configer
from commons.redis_builder import RedisProducer, RedisBuilder, StrRedisBuilder
from rag import IngestPipeline
from rag.ingest_pipeline import IngestOptions
from rag.recaller.knowledge_type import KnowledgeType
from .ingest_log_capture import current_ticket as _ingest_current_ticket


# 回调 URL 允许的前缀白名单(P1-J SSRF 防护):只允许 https(内网可加 http),
# 拒绝 file/ftp/data/gopher 等可能读本地/打内端口的 scheme。
_CALLBACK_ALLOWED_SCHEMES = ("http", "https")


def _is_ssrf_safe_url(url: str) -> tuple:
    """校验回调 URL 是否安全(P1-J SSRF 防护)。
    返回 (ok, reason)。拒绝:
    - 非 http(s) scheme(file/data/gopher/ftp 等,可读本地文件或打内部端口)
    - 解析不到 host
    - host 解析到 私网/环回/链路本地/保留地址(含云元数据 169.254.169.254)
    """
    try:
        parsed = urlparse(url)
    except Exception as e:
        return False, f"URL 解析失败: {e}"
    scheme = (parsed.scheme or "").lower()
    if scheme not in _CALLBACK_ALLOWED_SCHEMES:
        return False, f"非法 scheme={scheme!r}(仅允许 http/https)"
    host = (parsed.hostname or "").strip()
    if not host:
        return False, "URL 缺少 host"
    # 解析所有 A/AAAA 记录,任一落在敏感段即拒绝
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as e:
        return False, f"host 解析失败 host={host}: {e}"
    for info in infos:
        ip_str = info[4][0]
        # IPv6 映射的 IPv4 兼容地址 (::ffff:1.2.3.4) 取 IPv4 部分再判
        if ip_str.startswith("::ffff:"):
            ip_str = ip_str[7:]
        try:
            ip = ipaddress.ip_address(ip_str)
        except Exception:
            continue
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            return False, f"host={host} 解析到敏感地址 {ip}(私网/环回/链路本地/保留/组播)"
    return True, ""




conf:Configer=Configer()


KNOWLEDGE_ADD_STATUS_TTL_SECONDS = 7 * 24 * 60 * 60
KNOWLEDGE_ADD_TICKET_KEY_PREFIX = "knowledge_add:ticket"
KNOWLEDGE_ADD_FILE_KEY_PREFIX = "knowledge_add:file"

TICKET_STATUS_NOT_STARTED = "not_started"
TICKET_STATUS_RUNNING = "running"
TICKET_STATUS_FINISHED = "finished"
TICKET_STATUS_INTERRUPTED = "interrupted"

FILE_STATUS_NOT_IMPORTED = "not_imported"
FILE_STATUS_IMPORTING = "importing"
FILE_STATUS_IMPORTED = "imported"


def _ticket_status_key(ticket: str) -> str:
    return f"{KNOWLEDGE_ADD_TICKET_KEY_PREFIX}:{ticket}"


def _file_status_key(ticket: str, notify_file_id: str) -> str:
    return f"{KNOWLEDGE_ADD_FILE_KEY_PREFIX}:{ticket}:{notify_file_id}"


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _safe_str(value: Any) -> str:
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except Exception:
            return ""
    return "" if value is None else str(value)


def _format_ts(value: Any) -> str:
    """将 Unix 时间戳（字符串或整数）转换为格式化时间字符串，空值返回空字符串"""
    if not value:
        return ""
    try:
        ts = float(value)
        if ts <= 0:
            return ""
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(value)


def init_knowledge_add_ticket_tracking(ticket: str, request_id: Optional[str], files: Optional[List[Dict[str, Any]]] = None):
    """
    初始化知识入库任务状态（Redis，7天过期）
    """
    redis_instance = StrRedisBuilder().instance
    file_list = files or []
    key = _ticket_status_key(ticket)
    now_ts = str(int(time.time()))
    file_ids = [str(o.get("notify_file_id")) for o in file_list if o.get("notify_file_id") is not None and str(o.get("notify_file_id"))]

    redis_instance.hset(key, mapping={
        "ticket": ticket,
        "request_id": request_id or "",
        "status": TICKET_STATUS_NOT_STARTED,
        "message": "",
        "total_files": len(file_list),
        "processed_files": 0,
        "success_files": 0,
        "failed_files": 0,
        "replaced_files": 0,
        "skipped_files": 0,
        "start_at": "",
        "end_at": "",
        "updated_at": now_ts,
        "file_ids": json.dumps(file_ids, ensure_ascii=False)
    })
    redis_instance.expire(key, KNOWLEDGE_ADD_STATUS_TTL_SECONDS)

    # 为每个 notify_file_id 初始化文件状态
    for o in file_list:
        notify_file_id = o.get("notify_file_id")
        if notify_file_id is None:
            continue
        nid = str(notify_file_id).strip()
        if not nid:
            continue
        update_knowledge_add_file_status(
            notify_file_id=nid,
            ticket=ticket,
            status=FILE_STATUS_NOT_IMPORTED,
            file_name=str(o.get("file_name") or "inline.txt"),
            message=""
        )


def update_knowledge_add_file_status(notify_file_id: str,
                                     ticket: str,
                                     status: str,
                                     file_name: Optional[str] = None,
                                     message: Optional[str] = None):
    """
    更新单文件状态（Redis，7天过期）
    """
    if not notify_file_id:
        return
    redis_instance = StrRedisBuilder().instance
    payload = {
        "notify_file_id": str(notify_file_id),
        "ticket": ticket,
        "status": status,
        "file_name": file_name or "",
        "message": message or "",
        "updated_at": int(time.time())
    }
    redis_instance.set(_file_status_key(ticket, str(notify_file_id)), json.dumps(payload, ensure_ascii=False), ex=KNOWLEDGE_ADD_STATUS_TTL_SECONDS)


def mark_knowledge_add_ticket_running(ticket: str):
    redis_instance = StrRedisBuilder().instance
    key = _ticket_status_key(ticket)
    now_ts = str(int(time.time()))
    redis_instance.hset(key, mapping={
        "status": TICKET_STATUS_RUNNING,
        "start_at": now_ts,
        "updated_at": now_ts,
        "message": ""
    })
    redis_instance.expire(key, KNOWLEDGE_ADD_STATUS_TTL_SECONDS)


def mark_knowledge_add_ticket_finished(ticket: str, status: str, message: Optional[str] = None):
    redis_instance = StrRedisBuilder().instance
    key = _ticket_status_key(ticket)
    now_ts = str(int(time.time()))
    redis_instance.hset(key, mapping={
        "status": status,
        "message": message or "",
        "end_at": now_ts,
        "updated_at": now_ts
    })
    redis_instance.expire(key, KNOWLEDGE_ADD_STATUS_TTL_SECONDS)


def increase_knowledge_add_ticket_progress(ticket: str, success: bool):
    redis_instance = StrRedisBuilder().instance
    key = _ticket_status_key(ticket)
    redis_instance.hincrby(key, "processed_files", 1)
    if success:
        redis_instance.hincrby(key, "success_files", 1)
    else:
        redis_instance.hincrby(key, "failed_files", 1)
    redis_instance.hset(key, "updated_at", str(int(time.time())))
    redis_instance.expire(key, KNOWLEDGE_ADD_STATUS_TTL_SECONDS)


def increase_knowledge_add_ticket_dedup(ticket: str, action: str):
    """累加去重计数：replaced=内容已存在已替换更新；skipped=同 ticket/同批次重复跳过。"""
    a = str(action or "").strip().lower()
    if a not in ("replaced", "skipped"):
        return
    redis_instance = StrRedisBuilder().instance
    key = _ticket_status_key(ticket)
    redis_instance.hincrby(key, f"{a}_files", 1)
    redis_instance.expire(key, KNOWLEDGE_ADD_STATUS_TTL_SECONDS)


def query_knowledge_add_ticket_status(ticket: str) -> Optional[Dict[str, Any]]:
    if not ticket:
        return None
    redis_instance = StrRedisBuilder().instance
    key = _ticket_status_key(ticket)
    if not redis_instance.exists(key):
        return None
    data = redis_instance.hgetall(key) or {}
    normalized: Dict[str, Any] = {
        _safe_str(k): _safe_str(v) for k, v in data.items()
    }
    return {
        "ticket": normalized.get("ticket", ticket),
        "request_id": normalized.get("request_id", ""),
        "status": normalized.get("status", ""),
        "message": normalized.get("message", ""),
        "total_files": _safe_int(normalized.get("total_files", 0)),
        "processed_files": _safe_int(normalized.get("processed_files", 0)),
        "success_files": _safe_int(normalized.get("success_files", 0)),
        "failed_files": _safe_int(normalized.get("failed_files", 0)),
        "replaced_files": _safe_int(normalized.get("replaced_files", 0)),
        "skipped_files": _safe_int(normalized.get("skipped_files", 0)),
        "start_at": _format_ts(normalized.get("start_at", "")),
        "end_at": _format_ts(normalized.get("end_at", "")),
        "updated_at": _format_ts(normalized.get("updated_at", ""))
    }


def batch_query_knowledge_add_file_status(ticket: str, file_ids: List[str]) -> List[Dict[str, Any]]:
    redis_instance = StrRedisBuilder().instance
    ret: List[Dict[str, Any]] = []
    for file_id in file_ids:
        normalized_id = str(file_id).strip()
        if not normalized_id:
            continue
        raw = redis_instance.get(_file_status_key(ticket, normalized_id))
        if not raw:
            ret.append({
                "notify_file_id": normalized_id,
                "status": FILE_STATUS_NOT_IMPORTED,
                "ticket": "",
                "file_name": "",
                "message": ""
            })
            continue
        try:
            item = json.loads(_safe_str(raw))
            ret.append({
                "notify_file_id": str(item.get("notify_file_id") or normalized_id),
                "status": str(item.get("status") or FILE_STATUS_NOT_IMPORTED),
                "ticket": str(item.get("ticket") or ""),
                "file_name": str(item.get("file_name") or ""),
                "message": str(item.get("message") or "")
            })
        except Exception:
            ret.append({
                "notify_file_id": normalized_id,
                "status": FILE_STATUS_NOT_IMPORTED,
                "ticket": "",
                "file_name": "",
                "message": ""
            })
    return ret




def _send_callback_notification(callback_url: str, file_name: str, status: str, notify_file_id: Optional[str] = None, error_msg: Optional[str] = None):
    """
    发送文件处理完成的回调通知
    
    Args:
        callback_url: 回调URL
        file_name: 文件名
        status: 完成状态 (success/failed)
        notify_file_id: MTF系统的ID
        error_msg: 错误信息(可选)
    """
    if not callback_url:
        return

    # P1-J SSRF 防护:校验回调 URL,拒绝内网/元数据/非法 scheme(防止上传者借回调探内网/打内部端口)
    ok, reason = _is_ssrf_safe_url(callback_url)
    if not ok:
        logs.error(f"回调通知拒绝执行(SSRF 防护): file={file_name} url={callback_url} reason={reason}")
        return

    try:
        # 转换notify_file_id为int
        file_id = int(notify_file_id) if notify_file_id else 0
        
        # 转换status: "success" -> 1, "failed" -> 2
        status_code = 1 if status == "success" else 2
        
        payload = {
            "file_id": file_id,
            "status": status_code,
            "reason": error_msg if error_msg else ("处理成功" if status == "success" else "处理失败")
        }
        
        response = requests.post(
            callback_url,
            json=payload,
            timeout=10,
            headers={"Content-Type": "application/json"}
        )
        logs.info(f"回调通知发送成功: file={file_name} file_id={file_id} status={status_code} response_code={response.status_code}")
    except Exception as e:
        logs.error(f"回调通知发送失败: file={file_name} notify_file_id={notify_file_id} url={callback_url} error={str(e)}", e)


def call_split_knowlege_document_task(files: List[Dict[str, str]], request_id: str, ticket: str, notify_callback_url: Optional[str] = None) -> List[Dict[str, Any]]:
    # 绑定 ticket 到当前（子工作）线程上下文，使入库链路日志被捕获到 Redis 队列供前端轮询
    _ingest_current_ticket.set(ticket)
    pipeline = IngestPipeline(conf)
    data_rows: List[Dict[str, Any]] = []

    def _parse_tags_field(val: Any) -> List[str]:
        """
        tags 支持字符串（逗号分隔）或 JSON 数组字符串或列表
        """
        if isinstance(val, list):
            return [str(x) for x in val if str(x)]
        if isinstance(val, str) and val.strip():
            s = val.strip()
            try:
                import json as _json
                parsed = _json.loads(s)
                if isinstance(parsed, list):
                    return [str(x) for x in parsed if str(x)]
            except Exception:
                pass
            return [t.strip() for t in s.split(",") if t.strip()]
        return []

    def _decode_base64(b64_str: str) -> bytes:
        return base64.b64decode(b64_str)

    def _ingest_one(domain_name: str, global_tags: str, raw_bytes: bytes, fname: str, notify_file_id: Optional[str] = None, knowledge_type: Optional[str] = None):
        logs.info(f"====== 开始导入文件 request_id={request_id} domain={domain_name} file={fname} notify_file_id={notify_file_id} knowledge_type={knowledge_type} ======")
        start_ts = time.perf_counter()
        file_status = "failed"
        error_message = None

        try:
            options = IngestOptions(
                tags=global_tags,
                extra_metadata={"domain": domain_name, "ticket": ticket},
                domain=domain_name,
                knowledge_type=knowledge_type,
            )
            stats, doc_id = pipeline.ingest_file(raw_bytes, fname, options)
            duration_ms = (time.perf_counter() - start_ts) * 1000
            dedup_action = getattr(stats, "dedup_action", "new") or "new"
            if dedup_action == "replaced":
                logs.info(f"====== 重复文件已更新替换 request_id={request_id} domain={domain_name} file={fname} doc_id={doc_id} ======")
                increase_knowledge_add_ticket_dedup(ticket=ticket, action="replaced")
            elif dedup_action == "skipped":
                logs.info(f"====== 重复文件已跳过（同 ticket/同批次） request_id={request_id} domain={domain_name} file={fname} doc_id={doc_id} ======")
                increase_knowledge_add_ticket_dedup(ticket=ticket, action="skipped")
            else:
                logs.info(f"====== 导入完成 request_id={request_id} domain={domain_name} file={fname} doc_id={doc_id} 耗时={duration_ms:.2f}ms ======")
            data_rows.append({
                "file_name": fname,
                "doc_id": doc_id,
                "counts": stats.counts,
                "error_counts": stats.error_counts,
                "elapsed_ms": stats.elapsed_ms,
                "ingestion_duration_ms": duration_ms,
                "dedup_action": dedup_action,
            })
            file_status = "success"
            dedup_msg = "" if dedup_action == "new" else (
                "重复文件，已更新替换旧版本" if dedup_action == "replaced" else "重复文件，已跳过"
            )
            if notify_file_id:
                update_knowledge_add_file_status(
                    notify_file_id=str(notify_file_id),
                    ticket=ticket,
                    status=FILE_STATUS_IMPORTED,
                    file_name=fname,
                    message=dedup_msg,
                )
            increase_knowledge_add_ticket_progress(ticket=ticket, success=True)
        except Exception as e:
            error_message = str(e)
            if notify_file_id:
                update_knowledge_add_file_status(
                    notify_file_id=str(notify_file_id),
                    ticket=ticket,
                    status=FILE_STATUS_NOT_IMPORTED,
                    file_name=fname,
                    message=error_message
                )
            increase_knowledge_add_ticket_progress(ticket=ticket, success=False)
            raise
        finally:
            # 发送回调通知
            _send_callback_notification(notify_callback_url, fname, file_status, notify_file_id, error_message)

    task_start_ts = time.perf_counter()
    for file in files:
        domain = file.get("domain")
        tags = file.get("tags")
        global_tags = _parse_tags_field(tags)
        file_name = file.get("file_name")
        content = file.get("content")
        is_base64 = file.get("is_base64")
        notify_file_id = file.get("notify_file_id")
        knowledge_type = (file.get("knowledge_type") or "").strip() or None
        logs.info(
            f"请求元信息 request_id={request_id} domain={domain} tags个数={len(global_tags)} notify_file_id={notify_file_id} knowledge_type={knowledge_type}")
        fname = file_name or "inline.txt"
        ingest_started = False
        try:
            # 防御性校验:knowledge_type 必填且必须为合法业务类型(与 /knowledge/add 入口一致,
            # 人工指定不自动探测)。直接调本任务(绕过 API)时也守得住——非法/缺失 → 抛错,
            # 由下方 except 标该文件 NOT_IMPORTED,绝不静默走默认 chunk 链路存错表。
            if knowledge_type is None or knowledge_type.upper() not in set(KnowledgeType.ALL):
                raise ValueError(
                    f"knowledge_type 必填且必须为 [{', '.join(KnowledgeType.ALL)}] 之一(收到:{knowledge_type!r})"
                )
            if notify_file_id:
                update_knowledge_add_file_status(
                    notify_file_id=str(notify_file_id),
                    ticket=ticket,
                    status=FILE_STATUS_IMPORTING,
                    file_name=fname,
                    message=""
                )
            raw = _decode_base64(content) if is_base64 else content.encode("utf-8")
            ingest_started = True
            _ingest_one(domain, global_tags, raw, fname, notify_file_id, knowledge_type)
        except Exception as e:
            logs.error(f"内联内容处理失败：filename={file_name or 'inline.txt'}，错误={str(e)}", e)
            data_rows.append({"file_name": (file_name or "inline.txt"), "error": str(e)})
            if not ingest_started:
                increase_knowledge_add_ticket_progress(ticket=ticket, success=False)
            if notify_file_id:
                update_knowledge_add_file_status(
                    notify_file_id=str(notify_file_id),
                    ticket=ticket,
                    status=FILE_STATUS_NOT_IMPORTED,
                    file_name=fname,
                    message=str(e)
                )
            # 如果 _ingest_one 中没有发送通知（例如在解析阶段失败），这里再发送一次
            _send_callback_notification(notify_callback_url, fname, "failed", notify_file_id, str(e))

    total_duration_ms = (time.perf_counter() - task_start_ts) * 1000
    file_names = [(f.get("file_name") or "inline.txt") for f in files]
    logs.info(f"====== 子线程导入批次完成 request_id={request_id} files={len(files)} filenames={file_names} 总耗时={total_duration_ms:.2f}ms ======")
    return data_rows
