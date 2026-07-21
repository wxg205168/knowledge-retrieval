"""
AI 同类文件检测接口 —— 文件智能入库"Step2 AI同类检测"数据源。

两种模式：
- filename：跨域列出文件名，difflib 归一化相似度匹配（纯计算，无外部依赖）。
- content：以上传文件明文为 query，对每个目标域跑 SearchPipeline direct+chunk 检索，
  按 metadata["filename"] 分组、每文件取 max(score)，matched_content 取 top 命中片段。
"""
import base64
import difflib
from typing import Any, Dict, List, Optional

from flask import request
from flask_restx import Resource, fields
from flask_babel import gettext as _

from commons import logs
from commons.confs import Configer
from objs import Result
from rag.es_store_service import list_files_unified
from .knowledge_domains import normalize_domain, filter_existing_domains
from rag.search import SearchPipeline
from rag.search.models import SearchRequest, Thresholds
from . import api, v1_ns, result_specification
from .knowledge_stats import _enumerate_domains

similar_request_model = api.model('KnowledgeSimilarRequest', {
    "request_id": fields.String(readonly=False, description=_('Request ID'), default=""),
    "mode": fields.String(required=True, description=_("检测模式：filename | content"), enum=["filename", "content"]),
    "file_name": fields.String(required=False, description=_("filename 模式：待检测文件名")),
    "content": fields.String(required=False, description=_("content 模式：待检测文件明文（非 base64）")),
    "is_base64": fields.Boolean(required=False, description=_("content 模式：content 是否为 base64 原文件字节；True 时需提供 file_name 以便按扩展名解析")),
    "domains": fields.List(fields.String, required=False, description=_("目标域列表；空=全部域")),
    "threshold": fields.Float(required=False, description=_("相似度阈值 0..1，默认 0.8"), default=0.8),
    "rerank": fields.Boolean(required=False, description=_("content 模式：是否启用大模型语义重排"), default=False),
    "top_k_per_domain": fields.Integer(required=False, description=_("content 模式：每域召回数，默认 20"), default=20),
})

similar_result_specification = api.inherit('KnowledgeSimilarResult', result_specification, {
    "data": fields.Raw(description=_("相似文件检测结果，按域分组"))
})


def _normalize_name(name: str) -> str:
    """归一化文件名：小写、去扩展名、去空白与标点。"""
    import re
    s = (name or "").strip().lower()
    # 去扩展名
    s = re.sub(r"\.[a-z0-9]+$", "", s)
    # 去非字母数字汉字
    s = re.sub(r"[\s\-_·.()（）【】\[\]]+", "", s)
    return s


def _detect_by_filename(conf: Configer, file_name: str, domains: List[str], threshold: float) -> Dict[str, Any]:
    matches: List[Dict[str, Any]] = []
    by_domain: Dict[str, List[Dict[str, Any]]] = {}
    target_name = file_name.strip()
    norm_target = _normalize_name(target_name)
    if not norm_target:
        return {"mode": "filename", "matches": [], "by_domain": {}, "total": 0}

    for d in domains:
        try:
            # 跨 ES+PG 聚合,否则结构化/RULE 文件(不落 chunk_store)在查重时被漏掉。
            files = list_files_unified(conf, d)
        except Exception as e:
            logs.warn(f"similar(filename): 域 {d} 文件列表查询失败: {e}")
            continue
        for f in files:
            fn = (f.get("file_name") or "").strip()
            if not fn:
                continue
            ratio = difflib.SequenceMatcher(None, norm_target, _normalize_name(fn)).ratio()
            if ratio >= threshold:
                item = {
                    "domain": d,
                    "file_name": fn,
                    "doc_id": f.get("doc_id", ""),
                    "score": round(ratio, 3),
                    "matched_content": [],
                    "reason": "文件名称高度相似",
                }
                matches.append(item)
                by_domain.setdefault(d, []).append(item)

    matches.sort(key=lambda x: x["score"], reverse=True)
    return {"mode": "filename", "matches": matches, "by_domain": by_domain, "total": len(matches)}


def _detect_by_content(conf: Configer, content: str, domains: List[str],
                       threshold: float, rerank: bool, top_k_per_domain: int) -> Dict[str, Any]:
    # query 长度保护：取前 2000 字作为 query（去向量后已无 embedding，纯截断防超长喂 BM25/rerank）
    query = (content or "").strip()[:2000]
    if not query:
        return {"mode": "content", "matches": [], "by_domain": {}, "total": 0}

    top_k = max(1, min(int(top_k_per_domain or 20), 64))
    min_score = float(threshold if threshold is not None else 0.6)
    reason = "大模型语义相似" if rerank else "关键词(BM25)语义相似"

    matches: List[Dict[str, Any]] = []
    by_domain: Dict[str, List[Dict[str, Any]]] = {}

    pipeline = SearchPipeline(conf)
    for d in domains:
        try:
            req_obj = SearchRequest(
                query=query,
                mode="direct",
                domain=d,
                level="chunk",
                top_k=top_k,
                thresholds=Thresholds(min_score=min_score),
                rerank=bool(rerank),
            )
            resp = pipeline.run(req_obj)
        except Exception as e:
            logs.warn(f"similar(content): 域 {d} 检索失败: {e}")
            continue

        results = getattr(resp, "results", None) or []
        # 按 metadata["filename"] 分组，每文件取 max(score)
        file_agg: Dict[str, Dict[str, Any]] = {}
        for it in results:
            meta = getattr(it, "metadata", None) or {}
            fn = str(meta.get("filename") or meta.get("file_name") or "").strip()
            if not fn:
                continue
            score = float(getattr(it, "score", 0.0) or 0.0)
            cur = file_agg.get(fn)
            if cur is None:
                content_text = str(getattr(it, "content", "") or "")
                snippet = " ".join(content_text.split())[:40]
                file_agg[fn] = {
                    "domain": d,
                    "file_name": fn,
                    "doc_id": str(meta.get("doc_id") or ""),
                    "score": round(score, 3),
                    "matched_content": [snippet] if snippet else [],
                    "reason": reason,
                }
            else:
                if score > cur["score"]:
                    cur["score"] = round(score, 3)
                content_text = str(getattr(it, "content", "") or "")
                snippet = " ".join(content_text.split())[:40]
                if snippet and len(cur["matched_content"]) < 3 and snippet not in cur["matched_content"]:
                    cur["matched_content"].append(snippet)

        for item in file_agg.values():
            if item["score"] >= min_score:
                matches.append(item)
                by_domain.setdefault(d, []).append(item)

    matches.sort(key=lambda x: x["score"], reverse=True)
    return {"mode": "content", "matches": matches, "by_domain": by_domain, "total": len(matches)}


def _resolve_content_text(payload: Dict[str, Any]) -> str:
    """
    把 content 模式的入参解析为纯文本 query：
    - is_base64=True：content 为原文件 base64 字节，需配合 file_name 按扩展名走 FileParseService 抽取文本
      （与入库链路同一解析器，保证 PDF/DOCX/XLSX 等二进制格式也能正确语义检索）。
    - 否则：content 视为明文，原样返回。
    """
    content = str(payload.get("content") or "")
    is_base64 = bool(payload.get("is_base64", False))
    if not content.strip():
        return ""
    if not is_base64:
        return content

    file_name = str(payload.get("file_name") or "").strip()
    if not file_name:
        raise ValueError("is_base64=True 时必须提供 file_name")

    try:
        file_bytes = base64.b64decode(content)
    except Exception as e:
        raise ValueError(f"base64 解码失败: {e}")

    try:
        from rag.parser_service import FileParseService
        units = FileParseService().parse(file_bytes, file_name)
        text = "\n".join((u.text or "") for u in units).strip()
    except Exception as e:
        logs.warn(f"similar(content): 文件解析失败 filename={file_name}: {e}")
        # 解析失败则退化为 utf-8 直读，至少不阻断流程
        text = file_bytes.decode("utf-8", errors="replace")

    return text


@v1_ns.route('/knowledge/similar')
class KnowledgeSimilarResource(Resource):
    @v1_ns.expect(similar_request_model, validate=False)
    @v1_ns.marshal_with(similar_result_specification)
    @v1_ns.doc(description="AI 同类文件检测：文件名相似 或 内容语义相似（跨域）",
               consumes=["application/json"])
    def post(self):
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            payload = {}
        request_id = payload.get("request_id") or ""

        mode = str(payload.get("mode") or "").strip().lower()
        if mode not in ("filename", "content"):
            return Result.fail(request_id, 400, _("mode 必须为 filename 或 content")).to_fail_resp()

        threshold_raw = payload.get("threshold")
        if threshold_raw is not None:
            try:
                threshold = float(threshold_raw)
            except Exception:
                threshold = 0.8
        else:
            # 默认阈值按模式/是否 rerank 分档:
            #  - filename: difflib ratio(0-1),0.8 合适
            #  - content+rerank: cross-encoder 相关性分普遍 <0.8,0.8 会过滤全空,降到 0.3
            #  - content+BM25: ES BM25 分通常 >1,0.8 不影响
            # 显式传 threshold 总是优先(各档用户可覆盖)。
            if mode == "content" and bool(payload.get("rerank", False)):
                threshold = 0.3
            else:
                threshold = 0.8

        conf = Configer()
        domains_raw = payload.get("domains") or []
        domains = [str(d).strip() for d in domains_raw if str(d).strip()]
        if domains:
            # name→code 归一:前端可能传中文显示名(上交所),归一到 code 再喂 ES,
            # 避免 ElasticsearchStoreService.__init__→ensure_all 凭空建出 {中文}_*_store 脏索引。
            domains = [normalize_domain(conf, d) for d in domains]
            # 读端点:筛掉未落地的域,避免对空域 ensure_all 造伪域索引(读应返回空而非建索引)
            domains = filter_existing_domains(conf, domains)
        if not domains:
            domains = _enumerate_domains(conf)
        if not domains:
            return Result.succ1(request_id).set_data({
                "mode": mode, "matches": [], "by_domain": {}, "total": 0
            }).to_succ_resp1()

        try:
            if mode == "filename":
                file_name = str(payload.get("file_name") or "").strip()
                if not file_name:
                    return Result.fail(request_id, 400, _("file_name 不能为空")).to_fail_resp()
                data = _detect_by_filename(conf, file_name, domains, threshold)
            else:
                content = _resolve_content_text(payload)
                if not content.strip():
                    return Result.fail(request_id, 400, _("content 不能为空")).to_fail_resp()
                rerank = bool(payload.get("rerank", False))
                top_k_per_domain = int(payload.get("top_k_per_domain", 20) or 20)
                data = _detect_by_content(conf, content, domains, threshold, rerank, top_k_per_domain)
            logs.info(f"similar 检测完成 mode={mode} domains={len(domains)} total={data.get('total')}")
            return Result.succ1(request_id).set_data(data).to_succ_resp1()
        except ValueError as ve:
            return Result.fail(request_id, 400, str(ve)).to_fail_resp()
        except Exception as e:
            logs.error(f"similar 检测失败: {e}", e)
            return Result.fail(request_id, 500, str(e)).to_fail_resp()