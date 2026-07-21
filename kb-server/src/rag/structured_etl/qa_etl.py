# -*- coding: utf-8 -*-
"""QA ETL:问答对 jsonl/JSON → qa 行。

真实形态(已核对):{instruction, input, output}(input 恒空,instruction=问题,output=答案)。
复用 qa_generation_service._parse_qa_payload 的兼容解析(JSON 数组/单对象/JSONL)。

返回 List[dict]:{qa_id, question, answer, source_file},键对齐 PGStoreService.upsert_qa。
qa_id = sha256(question) 前 16 hex(幂等)。
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List

from commons import logs


def parse_qa(file_bytes: bytes, filename: str, source_file: str = "") -> List[Dict[str, Any]]:
    try:
        text = file_bytes.decode("utf-8", errors="replace")
    except Exception:
        text = ""
    if not text or not text.strip():
        # loud-fail:空内容 → 抛错(非可接受的"打开了但没抽到"),ingest 标文件失败。
        raise ValueError(f"QA 文件内容为空 filename={filename}")

    try:
        from rag.qa_generation_service import QAGenerationService
        data_list = QAGenerationService._parse_qa_payload(text)
    except Exception as e:
        # loud-fail:非 JSON/JSONL/损坏 → 抛错。QA 需 .json/.jsonl(单对象/数组/逐行 JSON)。
        raise ValueError(f"QA 文件按 json/jsonl 解析失败(需 .json/.jsonl): {e}") from e

    sf = source_file or filename
    out: List[Dict[str, Any]] = []
    for item in data_list:
        if not isinstance(item, dict):
            continue
        q = str(item.get("instruction") or item.get("question") or "").strip()
        a = str(item.get("output") or item.get("answer") or "").strip()
        if not q:
            continue
        qa_id = "qa:" + hashlib.sha256(q.encode("utf-8")).digest()[:16].hex()
        out.append({"qa_id": qa_id, "question": q, "answer": a, "source_file": sf})
    logs.info(f"[qa_etl] 解析完成 filename={filename} 条数={len(out)}")
    return out