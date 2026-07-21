"""
知识库资产统计聚合接口 —— 驾驶舱 / 总览页数据源。

遍历全部 domain 的 chunk 层文件清单并聚合：
- 文件总量 / 切片总量 / 领域数 / 今日新增
- 各域 file_count / chunk_count / today_new / tags
- 跨域同名重复文件
- 治理指标：重复文件数、异常文件数（近 7d 入库失败累计）、排队的文件（not_imported）、处理中的文件（importing）
- AI 分析近似指标：重复检测完成率、今日扫描、自动分类（带 tags 文件数）

存储字节数不可得（file_bytes 仅日志未持久化），故用"切片总量"作为数据规模指标。
"""
import json
from datetime import datetime
from typing import Any, Dict, List, Set, Tuple

from flask_restx import Resource, fields
from flask_babel import gettext as _

from commons import logs
from commons.confs import Configer
from commons.redis_builder import StrRedisBuilder
from objs import Result
from rag.es_store_service import list_domains_from_indices, list_files_unified
from rag.raw_store import RawFileStore
from . import api, v1_ns, result_specification

stats_result_specification = api.inherit('KnowledgeStatsResult', result_specification, {
    "data": fields.Raw(description=_("知识库资产统计聚合数据"))
})


def _enumerate_domains(conf: Configer) -> List[str]:
    """Phase 5:从 ES 索引名解析出全部 domain(替代 Milvus 集合名列举)。"""
    return list_domains_from_indices(conf)


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _is_today(created_at: Any) -> bool:
    if not created_at:
        return False
    s = str(created_at).strip()
    if not s:
        return False
    # created_at 为 ISO 字符串，取前 10 位日期比较；兼容带 T 或带空格
    date_part = s[:10]
    try:
        datetime.strptime(date_part, "%Y-%m-%d")
    except Exception:
        return False
    return date_part == _today_str()


def _scan_ticket_governance() -> Dict[str, int]:
    """扫 Redis 入库状态键，聚合 治理计数。

    - queued_files:    文件级状态 == not_imported（已登记，尚未开始解析）
    - processing_files:文件级状态 == importing（正在走入库流水线）
    - anomaly_count:   票据级 failed_files 累计（近 7d 入库失败文件数）
    """
    queued = 0
    processing = 0
    anomaly = 0
    try:
        redis_instance = StrRedisBuilder().instance

        def _norm(v: Any) -> str:
            if isinstance(v, bytes):
                try:
                    return v.decode("utf-8")
                except Exception:
                    return ""
            return "" if v is None else str(v)

        # 文件级状态：排队 vs 处理中
        for key in redis_instance.scan_iter(match="knowledge_add:file:*"):
            try:
                raw = redis_instance.get(key)
                if not raw:
                    continue
                item = json.loads(_norm(raw))
                status = str(item.get("status") or "")
                if status == "not_imported":
                    queued += 1
                elif status == "importing":
                    processing += 1
            except Exception:
                continue

        # 票据级：异常（失败文件累计）
        for key in redis_instance.scan_iter(match="knowledge_add:ticket:*"):
            try:
                data = redis_instance.hgetall(key) or {}
                normalized = {_norm(k): _norm(v) for k, v in data.items()}
                try:
                    anomaly += int(normalized.get("failed_files") or 0)
                except Exception:
                    pass
            except Exception:
                continue
    except Exception as e:
        logs.warn(f"stats: 扫描入库状态失败: {e}")
    return {
        "queued_files": queued,
        "processing_files": processing,
        "anomaly_count": anomaly,
    }


@v1_ns.route('/knowledge/stats')
class KnowledgeStatsResource(Resource):
    @v1_ns.marshal_with(stats_result_specification)
    @v1_ns.doc(description="聚合全部知识域的资产统计：文件量/切片量/领域数/今日新增/各域分布/重复文件/治理指标")
    def get(self):
        """知识库资产统计聚合"""
        conf = Configer()
        domains = _enumerate_domains(conf)

        domain_stats: List[Dict[str, Any]] = []
        total_files = 0
        total_chunks = 0
        today_new_files = 0
        auto_tagged_files = 0

        # file_name -> [domains] 跨域同名聚合
        name_to_domains: Dict[str, List[str]] = {}

        for d in domains:
            try:
                # 跨 ES(chunk/segment/qa/rule/narrative)+ PG(六结构化表)按 doc_id 聚合,
                # 否则 RULE/结构化域(RULE→rule_store,TESTCASE/MAPPING/API/QA→PG)不落 chunk_store,
                # 纯扫 chunk_store 恒返 0 文件——入库成功但统计/列表显示 0 的回归根因。
                files = list_files_unified(conf, d, include_tags=True)
            except Exception as e:
                logs.warn(f"stats: 域 {d} 文件列表查询失败: {e}")
                files = []

            d_file_count = len(files)
            d_chunk_count = 0
            d_today_new = 0
            d_tagged = 0
            for f in files:
                d_chunk_count += int(f.get("chunk_count") or 0)
                if _is_today(f.get("created_at")):
                    d_today_new += 1
                if f.get("tags"):
                    d_tagged += 1
                fn = (f.get("file_name") or "").strip()
                if fn:
                    name_to_domains.setdefault(fn, []).append(d)

            domain_stats.append({
                "domain": d,
                "file_count": d_file_count,
                "chunk_count": d_chunk_count,
                "today_new": d_today_new,
                "tagged_files": d_tagged,
            })
            total_files += d_file_count
            total_chunks += d_chunk_count
            today_new_files += d_today_new
            auto_tagged_files += d_tagged

        # 跨域同名重复（同一文件名出现在 ≥2 个不同域，或同域内多 doc_id 视为重复）
        duplicate_files: List[Dict[str, Any]] = []
        for fn, dlist in name_to_domains.items():
            uniq_domains = sorted(set(dlist))
            if len(uniq_domains) >= 2 or len(dlist) >= 2:
                duplicate_files.append({
                    "file_name": fn,
                    "domains": uniq_domains,
                    "count": len(dlist),
                })
        duplicate_files.sort(key=lambda x: x["count"], reverse=True)
        duplicate_count = len(duplicate_files)

        gov = _scan_ticket_governance()

        # 原始文件归档（混淆保存）统计。enabled=false → {enabled: False}，前端按此隐藏卡片。
        try:
            raw_store_stats = RawFileStore(conf).stats() if RawFileStore.enabled(conf) else {"enabled": False}
        except Exception as e:
            logs.warn(f"stats: raw_store 统计失败: {e}")
            raw_store_stats = {"enabled": False, "error": str(e)}

        data = {
            "total_files": total_files,
            "total_chunks": total_chunks,
            "total_domains": len(domains),
            "today_new_files": today_new_files,
            "domains": domain_stats,
            "duplicate_files": duplicate_files,
            "governance": {
                "duplicate_count": duplicate_count,
                "anomaly_count": gov.get("anomaly_count", 0),
                "queued_files": gov.get("queued_files", 0),
                "processing_files": gov.get("processing_files", 0),
            },
            "raw_store": raw_store_stats,
            "ai_analysis": {
                "dup_detection_done_pct": 100.0,
                "today_scanned": today_new_files,
                "auto_tagged": auto_tagged_files,
            },
        }
        logs.info(f"stats 聚合完成 domains={len(domains)} files={total_files} chunks={total_chunks} "
                  f"today_new={today_new_files} duplicate={duplicate_count}")
        return Result.succ1("").set_data(data).to_succ_resp1()