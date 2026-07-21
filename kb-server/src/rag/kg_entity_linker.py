# -*- coding: utf-8 -*-
"""KG-lite 实体识别器(Phase 9a,零 LLM)。

把用户查询里的实体串匹配到 kg_node 的 canonical name/aliases,返回命中的 kg_node id 列表,
填入 RetrievalHints.entity_ids,供 orchestrator._graph_expand 沿 kg_edge 拉跨类型邻居。

策略:全名子串匹配(精确,不做 2-gram 模糊,优先正确性)。kg_node 量级小,按域进程内缓存(TTL 60s)
避免每查询全表扫。零 LLM、确定性,快/慢路径都跑。
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional, Tuple

from commons import logs


_CACHE: Dict[Tuple[str, str], Tuple[float, List[Tuple[str, str]]]] = {}  # (domain, entity_type) -> (ts, [(surface, node_id)])
_CACHE_TTL = 60.0


def _load_surfaces(pg, domain: str, entity_type: Optional[str] = None) -> List[Tuple[str, str]]:
    now = time.time()
    # 缓存键含 entity_type:全量缓存键保持 ""(向后兼容),按类型过滤另起键,各自独立 TTL。
    cache_key = (domain, entity_type or "")
    cached = _CACHE.get(cache_key)
    if cached and (now - cached[0]) < _CACHE_TTL:
        return cached[1]
    nodes = pg.list_kg_nodes(entity_type)
    surfaces: List[Tuple[str, str]] = []
    for n in nodes:
        nid = n.get("id") or ""
        if not nid:
            continue
        cands = [n.get("name") or ""]
        cands += list(n.get("aliases") or [])
        # 章节名带"第X章"前缀的,加裸主题词
        nm = n.get("name") or ""
        if nm:
            stripped = nm.split(" ", 1)[-1] if nm.startswith("第") else nm
            if stripped and stripped != nm:
                cands.append(stripped)
        seen = set()
        for c in cands:
            c = (c or "").strip()
            if len(c) < 2 or c in seen:
                continue
            seen.add(c)
            surfaces.append((c, nid))
    _CACHE[cache_key] = (now, surfaces)
    return surfaces


def recognize_entities(pg, domain: str, query: str, top_k: int = 10,
                       entity_type: Optional[str] = None) -> List[str]:
    """从 query 识别命中的 kg_node id。

    双向匹配 + 按最长命中片段排序(优先正确性,兼顾长 prose 表面):
      - surf in q  :表面是 query 的字面子串(短表面/代码/条款号,强信号)
      - ngram in surf:query 的 ngram(2-5 字 CJK 滑窗)出现在表面里(长 prose 用例名/章名,
        query 短不可能含整段 prose,故反向)。按命中 ngram 最长者排序,过滤 2-gram 噪声靠
        "更长 ngram 优先"自然下沉。
    entity_type 非空时只在该类型节点的表面里匹配(供业务图谱前置相位只在 BUSINESS 节点
    链接,避免结构实体噪声)。返回命中的 kg_node id(去重,最多 top_k)。零 LLM。
    """
    try:
        q = (query or "").strip()
        if not q:
            return []
        surfaces = _load_surfaces(pg, domain, entity_type)
        if not surfaces:
            return []
        # query ngram 集合(2-5 字 CJK 滑窗;_extract_terms 兜底非 CJK token)
        ngrams = set()
        from rag.pg_store_service import _extract_terms, _CJK_RUN
        for t in _extract_terms(q):
            ngrams.add(t)
        for run in _CJK_RUN.findall(q):
            for L in range(2, min(6, len(run)) + 1):
                for i in range(len(run) - L + 1):
                    ngrams.add(run[i:i + L])

        scored: List[Tuple[int, int, str, str]] = []  # (score, surf_len, nid, surf)
        for surf, nid in surfaces:
            if not surf:
                continue
            best = 0
            if surf in q:
                best = len(surf)  # 字面命中,强信号
            else:
                for g in ngrams:
                    if g and g in surf and len(g) > best:
                        best = len(g)
            if best >= 2:
                scored.append((best, len(surf), nid, surf))
        # 排序:命中片段长 > 表面长;同 node id 多表面取最高分(去重)
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        hits: List[str] = []
        seen = set()
        for _, _, nid, _ in scored:
            if nid in seen:
                continue
            seen.add(nid)
            hits.append(nid)
            if len(hits) >= top_k:
                break
        return hits
    except Exception as e:
        logs.warn(f"[kg_linker] recognize_entities 失败 domain={domain}: {e}")
        return []


def invalidate_cache(domain: str = "") -> None:
    """入库建图后清缓存,确保新节点立即可识别。

    缓存键为 (domain, entity_type)。domain 给定时清该域全部类型;domain 空时清全表。
    """
    if domain:
        for k in list(_CACHE.keys()):
            if k[0] == domain:
                _CACHE.pop(k, None)
    else:
        _CACHE.clear()