# -*- coding: utf-8 -*-
"""Phase 4:结构化知识 ETL 解析器(四类文件 → 结构化行)。

每类一个解析器,直接从 file_bytes 抽行/表(不走 parser_service 的扁平文本化),
返回 dict 行列表(键名对齐 pg_store_service.upsert_* 入参)。
"""
from .testcase_etl import parse_testcase  # noqa: F401
from .mapping_etl import parse_mapping  # noqa: F401
from .api_etl import parse_api  # noqa: F401
from .qa_etl import parse_qa  # noqa: F401