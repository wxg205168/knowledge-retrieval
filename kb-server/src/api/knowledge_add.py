"""
RAG upload and collections API
"""
import time
from threading import Lock, Thread
from typing import List, Dict, Any, Optional
from commons.confs import Configer

from flask_restx import Resource, fields
from flask_babel import gettext as _
from flask import request, g

from commons import logs
from objs import Result, uuid_key
from . import api, v1_ns, result_specification
from .knowledge_domains import load_domain_maps, resolve_domain_code

# Services
from async_tasks.split_document_tasks_new import (
    call_split_knowlege_document_task,
    init_knowledge_add_ticket_tracking,
    mark_knowledge_add_ticket_running,
    mark_knowledge_add_ticket_finished,
    query_knowledge_add_ticket_status,
    batch_query_knowledge_add_file_status,
    TICKET_STATUS_FINISHED,
    TICKET_STATUS_INTERRUPTED,
)
from async_tasks.ingest_log_capture import current_ticket as _ingest_current_ticket, fetch_logs as _fetch_ingest_logs
from rag.recaller.knowledge_type import KnowledgeType


# ---- API models

# Using reqparse for both multipart/form-data and application/json payloads.

knowledge_add_result_specification = api.inherit('RagUploadResult', result_specification, {
    "request_id": fields.String(readonly=False, description=_('Request ID,the same as the "request_id" in the request'), default=""),
    "status": fields.Integer(readonly=True, description=_('Status: 1: success, not 1 failure, the specific number indicates the error code'), default=0),
    "message": fields.String(readonly=False, description=_('Error message,return empty string on success'), default=""),
    "data": fields.List(fields.Raw, description=_("每文件统计摘要"))
})

# 统一解析器：支持 application/json 与 multipart/form-data

knowledge_add_object_model = v1_ns.model(_('knowledge add object'), {
    'notify_file_id': fields.String(required=False, description='MTF系统的 file id，用于回调通知'),
    'domain': fields.String(required=True, description='领域名称'),
    'tags': fields.String(required=True,description='标签'),
    'file_name': fields.String(required=False,description='文件名称'),
    'content': fields.String(required=False,description='文件内容'),
    'is_base64': fields.String(required=True,description='是否base64编码，true/false'),
    'knowledge_type': fields.String(required=True, description=_('知识类型,必填,人工指定(不做自动探测以保分类准确)。合法值:RULE/TESTCASE/QA/API/MAPPING;RULE 走零LLM章条解析+条款级ES,TESTCASE/API/MAPPING/QA 走 PG 结构化表,不传或非法值接口直接 400 拒绝'))
})

knowledge_add_request_model = v1_ns.model(_('knowledge add request model'), {
    "request_id": fields.String(readonly=False, description=_('Request ID,the same as the "request_id" in the request'), default=""),
    'files': fields.List(fields.Nested(knowledge_add_object_model), description="文件对象列表"),
    'notify_callback_url': fields.String(required=False, description="文件上传完成后的回调通知URL")
})

knowledge_add_ticket_query_request_model = v1_ns.model(_('knowledge add ticket query request model'), {
    "request_id": fields.String(readonly=False, description=_('Request ID,the same as the "request_id" in the request'), default=""),
    "ticket": fields.String(required=True, description='任务 ticket')
})

knowledge_add_files_query_request_model = v1_ns.model(_('knowledge add files query request model'), {
    "request_id": fields.String(readonly=False, description=_('Request ID,the same as the "request_id" in the request'), default=""),
    "ticket": fields.String(required=True, description='任务 ticket'),
    "file_ids": fields.List(fields.String, required=True, description='notify_file_id 列表')
})

knowledge_add_ticket_query_result_specification = api.inherit('knowledge_add_ticket_query_result_specification', result_specification, {
    "data": fields.Raw(description="任务状态")
})

knowledge_add_files_query_result_specification = api.inherit('knowledge_add_files_query_result_specification', result_specification, {
    "data": fields.List(fields.Raw, description="文件状态列表")
})


def _merge_tags(*tag_lists: Optional[List[str]]) -> List[str]:
    merged: List[str] = []
    for lst in tag_lists:
        if lst:
            merged.extend([str(x) for x in lst if str(x)])
    # 去重保持顺序
    seen = set()
    ret: List[str] = []
    for t in merged:
        if t not in seen:
            seen.add(t)
            ret.append(t)
    return ret


# ---- Resources



# @v1_ns.route('/knowledge/add')
# class KnowledgeAdd(Resource):
#     @v1_ns.expect(knowledge_add_request_model, validate=False)
#     @v1_ns.marshal_with(knowledge_add_result_specification)
#     @v1_ns.doc(description="上传文档并触发解析→切分→摘要→向量化→落库→问答生成流水线，返回统计摘要与 doc_id",
#                consumes=["application/json", "multipart/form-data"])
#     def post(self):
#         conf = Configer()
#         payload = api.payload
#         logs.info(f"开始处理上传请求 Content-Type={request.content_type}")

#         request_id = payload.get("request_id")
#         files: List[Dict[str, str]] = payload.get("files")

#         queue_name: str = conf.find_first_value("$.celery.queue_name")
#         ticket: str = uuid_key()
#         workflow = chain(
#             call_split_knowlege_document_task.si(files=files, request_id=request_id, ticket=ticket)
#         )
#         async_result = workflow.apply_async(queue=queue_name)
#         task_id_list: List[str] = CeleryBuilder().get_chain_task_ids(async_result=async_result)
#         ret = {
#             "ticket": ticket
#         }

#         redis_instance = StrRedisBuilder().instance

#         d = {
#             "task": async_result.id,
#             "sub_tasks": task_id_list,
#         }
#         redis_instance.hset("ticket-task-mappings", ticket, json.dumps(d))

#         return Result.succ1(uuid_key()).set_data(ret).to_succ_resp1()
    


TASK_LOCK = Lock()

@v1_ns.route('/knowledge/add')
class KnowledgeAdd(Resource):
    @v1_ns.expect(knowledge_add_request_model, validate=False)
    @v1_ns.marshal_with(knowledge_add_result_specification)
    @v1_ns.doc(description="上传文档并触发解析→切分→摘要→向量化→落库→问答生成流水线，返回统计摘要与 doc_id",
               consumes=["application/json", "multipart/form-data"])
    def post(self):
        """
        知识库上传接口
        """
        payload = api.payload
        logs.info(f"开始处理上传请求 Content-Type={request.content_type}")

        request_id = payload.get("request_id")
        files: List[Dict[str, str]] = payload.get("files") or []
        notify_callback_url = payload.get("notify_callback_url")
        if not files:
            return Result.fail(request_id or uuid_key(), 400, _("files不能为空")).to_fail_resp()

        # knowledge_type 必填且必须为合法业务类型:人工指定,不做自动探测(自动探测怕不准)。
        # 缺失/拼错会让文件静默走错入库链路(结构化入 PG / 规则入 ES rule_store / 否则 chunk),
        # 检索端再聪明也救不回存错的表,故在入口 fail-fast 拒绝。合法值集合见 KnowledgeType.ALL
        # (单一来源,后续新增类型只需扩该元组)。
        _valid_set = set(KnowledgeType.ALL)
        for _f in files:
            _kt = str(_f.get("knowledge_type") or "").strip().upper()
            if _kt not in _valid_set:
                _fn = _f.get("file_name") or "未知文件"
                return Result.fail(
                    request_id or uuid_key(), 400,
                    _("knowledge_type 必填且必须为 [%s] 之一(收到:%r,文件:%s)")
                    % (", ".join(KnowledgeType.ALL), _f.get("knowledge_type"), _fn)
                ).to_fail_resp()
        if not TASK_LOCK.acquire(blocking=False):
            return Result.fail(request_id, 409, _("当前已有处理任务正在进行，请稍后再试")).to_fail_resp()

        task_files = [file.copy() for file in files]
        # knowledge_type 归一为大写,透传给下游 ingest,避免大小写差异。
        for _f in task_files:
            _kt = str(_f.get("knowledge_type") or "").strip().upper()
            if _kt:
                _f["knowledge_type"] = _kt
        ticket: str = uuid_key()

        # 防御性 name→code 归一:前端可能传中文域(上交所),统一归一到小写 code 再入库,
        # 避免 ES 用中文键(上交所_rule_store)而 PG _validate_domain 拒中文致结构化四类静默 0 命中。
        try:
            _add_aliases, _ = load_domain_maps(Configer())
            for _f in task_files:
                if _f.get("domain"):
                    _f["domain"] = resolve_domain_code(_f["domain"], _add_aliases)
        except Exception as _ee:
            logs.warn(f"[knowledge_add] 域名 name→code 归一失败(忽略,原样入库): {_ee}")

        # P7-C:文档重灌会使该域的检索路由经验(rag:exp)陈旧,提交时按域失效。
        # 粗粒度整域清空(无法精准定位受影响查询);失败不阻塞 ingest。
        try:
            from rag.recaller.retrieval_planner import RetrievalPlanner
            _exp_domains = {str(f.get("domain") or "").strip() for f in task_files if f.get("domain")}
            if _exp_domains:
                _planner = RetrievalPlanner(Configer())
                for _d in _exp_domains:
                    _planner.invalidate_experience(_d)
        except Exception as _ee:
            logs.warn(f"[knowledge_add] 经验记忆失效失败(忽略): {_ee}")

        try:
            init_knowledge_add_ticket_tracking(ticket=ticket, request_id=request_id, files=task_files)
        except Exception as exc:
            TASK_LOCK.release()
            logs.error(f"初始化任务状态失败 ticket={ticket}", exc)
            raise

        def _task_runner(thread_files: List[Dict[str, str]], task_request_id: Optional[str], task_ticket: str, callback_url: Optional[str] = None):
            # 绑定 ticket 到 runner 线程上下文，使其日志被捕获到 Redis 队列供前端轮询
            _ingest_current_ticket.set(task_ticket)
            # 从配置读取并分片启动子线程，主线程等待所有子线程完成；记录总耗时
            start_ts = time.perf_counter()
            child_errors: List[str] = []
            try:
                mark_knowledge_add_ticket_running(task_ticket)
                conf = Configer()
                parts = 0
                try:
                    parts = int(conf.find_first_value("$.knowledge_add.threads") or 0)
                except Exception:
                    parts = 0
                total = len(thread_files) if thread_files else 0
                if parts <= 0:
                    parts = min(2, total) if total > 0 else 1

                # 简洁分片
                chunk_size = (total + parts - 1) // parts
                chunks = [thread_files[i:i + chunk_size] for i in range(0, total, chunk_size)]

                threads: List[Thread] = []
                def _child(files_chunk: List[Dict[str, str]]):
                    try:
                        call_split_knowlege_document_task(files=files_chunk,
                                                          request_id=task_request_id,
                                                          ticket=task_ticket,
                                                          notify_callback_url=callback_url)
                    except Exception as exc:  # pylint: disable=broad-except
                        child_errors.append(str(exc))
                        logs.error(f"子线程任务执行失败 ticket={task_ticket}", exc)

                for c in chunks:
                    t = Thread(target=_child, args=(c,), daemon=True)
                    threads.append(t)
                    t.start()
                    # stagger thread starts to avoid burst (10s)
                    time.sleep(10)

                for t in threads:
                    t.join()

                total_ms = (time.perf_counter() - start_ts) * 1000
                current_status = query_knowledge_add_ticket_status(task_ticket) or {}
                failed_count = int(current_status.get("failed_files") or 0)
                if child_errors or failed_count > 0:
                    message = "; ".join(child_errors) if child_errors else f"存在失败文件数: {failed_count}"
                    mark_knowledge_add_ticket_finished(task_ticket, TICKET_STATUS_INTERRUPTED, message)
                else:
                    mark_knowledge_add_ticket_finished(task_ticket, TICKET_STATUS_FINISHED, "")
                logs.info(f"====== 子线程批量处理完成: parts={parts} files={total} elapsed_ms={total_ms:.2f} ======")
            except Exception as exc:  # pylint: disable=broad-except
                mark_knowledge_add_ticket_finished(task_ticket, TICKET_STATUS_INTERRUPTED, str(exc))
                logs.error(f"异步任务执行失败 ticket={task_ticket}", exc)
            finally:
                TASK_LOCK.release()

        worker_thread = Thread(target=_task_runner,
                               args=(task_files, request_id, ticket, notify_callback_url),
                               daemon=True)
        try:
            worker_thread.start()
        except Exception as exc:  # pragma: no cover
            mark_knowledge_add_ticket_finished(ticket, TICKET_STATUS_INTERRUPTED, str(exc))
            TASK_LOCK.release()
            logs.error("线程启动失败", exc)
            raise

        return Result.succ1(uuid_key()).set_data({"ticket": ticket}).to_succ_resp1()


@v1_ns.route('/knowledge/add/task/status')
class KnowledgeAddTaskStatus(Resource):
    @v1_ns.expect(knowledge_add_ticket_query_request_model, validate=False)
    @v1_ns.marshal_with(knowledge_add_ticket_query_result_specification)
    @v1_ns.doc(description="通过 ticket 查询知识入库任务状态")
    def post(self):
        payload = api.payload or {}
        request_id = payload.get("request_id") or uuid_key()
        ticket = str(payload.get("ticket") or "").strip()
        if not ticket:
            return Result.fail(request_id, 400, _("ticket不能为空")).to_fail_resp()

        task_status = query_knowledge_add_ticket_status(ticket)
        if not task_status:
            return Result.fail(request_id, 404, _("ticket不存在或已过期")).to_fail_resp()

        return Result.succ1(request_id).set_data(task_status).to_succ_resp1()


@v1_ns.route('/knowledge/add/logs')
class KnowledgeAddLogs(Resource):
    @v1_ns.expect(knowledge_add_ticket_query_request_model, validate=False)
    @v1_ns.marshal_with(knowledge_add_ticket_query_result_specification)
    @v1_ns.doc(description="按 ticket 增量拉取入库日志（offset 之后的行 + next_offset）")
    def post(self):
        payload = api.payload or {}
        request_id = payload.get("request_id") or uuid_key()
        ticket = str(payload.get("ticket") or "").strip()
        if not ticket:
            return Result.fail(request_id, 400, _("ticket不能为空")).to_fail_resp()
        try:
            offset = int(payload.get("offset") or 0)
        except Exception:
            offset = 0
        data = _fetch_ingest_logs(ticket, offset)
        return Result.succ1(request_id).set_data(data).to_succ_resp1()


@v1_ns.route('/knowledge/add/files/status')
class KnowledgeAddFilesStatus(Resource):
    @v1_ns.expect(knowledge_add_files_query_request_model, validate=False)
    @v1_ns.marshal_with(knowledge_add_files_query_result_specification)
    @v1_ns.doc(description="通过 notify_file_id 列表批量查询文件导入状态")
    def post(self):
        payload = api.payload or {}
        request_id = payload.get("request_id") or uuid_key()
        ticket = str(payload.get("ticket") or "").strip()
        file_ids = payload.get("file_ids") or []
        if not ticket:
            return Result.fail(request_id, 400, _("ticket不能为空")).to_fail_resp()
        if not isinstance(file_ids, list) or not file_ids:
            return Result.fail(request_id, 400, _("file_ids不能为空")).to_fail_resp()

        normalized_ids = [str(o).strip() for o in file_ids if str(o).strip()]
        if not normalized_ids:
            return Result.fail(request_id, 400, _("file_ids不能为空")).to_fail_resp()

        rows = batch_query_knowledge_add_file_status(ticket, normalized_ids)
        return Result.succ1(request_id).set_data(rows).to_succ_resp1()


