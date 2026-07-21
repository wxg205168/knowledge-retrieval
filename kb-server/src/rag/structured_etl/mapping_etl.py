# -*- coding: utf-8 -*-
"""MAPPING ETL:UF2.0最新表结构.xls → db_table + db_field 行。

77 sheet。结构(已核对):
  - 目录 sheet「数据库目录」:1228 行表目录(类型/名称/中文名/对象号)——模块信息不全,跳过。
  - per-module sheet「表结构-<模块>」:含**多个表块**,每块:
      * 元数据行(若干):col1=='表名' → table_name=col2;col1=='中文名' → cn_name;col1=='对象号' → object_no
      * 字段表头行:col0=='字段',其后 col1..col5 = 字段名|字段类型|空值|字段说明|字段注释
      * 字段行:直到下一个 col1=='表名' 行
    module = sheet 名去掉「表结构-」前缀。

返回 (db_table_rows, db_field_rows),键对齐 PGStoreService.upsert_db_tables/upsert_db_fields。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

from commons import logs


def _cell(row, idx: int) -> str:
    """取行第 idx 列,NaN/None → ''。"""
    try:
        v = row[idx]
    except IndexError:
        return ""
    if v is None:
        return ""
    s = str(v).strip()
    return "" if s.lower() == "nan" else s


def parse_mapping(file_bytes: bytes, filename: str, source_file: str = "") -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    try:
        import pandas as pd
    except Exception as e:
        raise ValueError(f"MAPPING 解析依赖 pandas 不可用: {e}") from e
    try:
        xls = pd.ExcelFile(__to_stream(file_bytes), engine="xlrd")
    except Exception as e:
        # loud-fail:打不开(非 xls / 损坏 / 缺 xlrd)→ 抛错,ingest 标文件失败,不再静默 0 行成功。
        # MAPPING 需 .xls(xlrd 引擎);.xlsx 用 openpyxl,请先转或换类型。
        raise ValueError(f"MAPPING 文件按 xls 打开失败(需 .xls + xlrd): {e}") from e

    db_tables: List[Dict[str, Any]] = []
    db_fields: List[Dict[str, Any]] = []
    sf = source_file or filename

    for sheet_name in xls.sheet_names:
        # 真实前缀:'表结构<大类>-<子类>'(如 '表结构债券-债券交易'),无 '表结构-' 短横线。
        if sheet_name in ("数据库目录", "模块信息") or not sheet_name.startswith("表结构"):
            continue
        module = sheet_name[len("表结构"):].lstrip("-").strip() or sheet_name
        try:
            df = pd.read_excel(xls, sheet_name=sheet_name, header=None)
        except Exception as e:
            logs.warn(f"[mapping_etl] 读 sheet={sheet_name} 失败: {e}")
            continue

        cur_table: Dict[str, str] = {}
        in_fields = False

        for i in range(len(df)):
            row = df.iloc[i].tolist()
            c0 = _cell(row, 0)
            c1 = _cell(row, 1)
            c2 = _cell(row, 2)
            c3 = _cell(row, 3)
            c4 = _cell(row, 4)
            c5 = _cell(row, 5)
            c6 = _cell(row, 6)

            # 字段表头行:col1=='字段' & col2=='字段名'(真实结构,已核对)
            if c1 == "字段" and c2 == "字段名":
                in_fields = True
                continue

            # 字段段结束边界:索引段/修改记录/新表块
            if in_fields and (c1 in ("索引字段", "修改记录") or c1 == "表名" or c1 == "对象号"):
                in_fields = False
                # 不 continue:让下面新表块/对象号逻辑接手处理本行

            # 新表块开始:col1=='表名' → table_name=col2
            if c1 == "表名":
                cur_table = {"table_name": c2, "module": module, "cn_name": "", "object_no": ""}
                in_fields = False
                db_tables.append({
                    "table_name": c2, "cn_name": "", "object_no": "",
                    "module": module, "source_file": sf,
                })
                continue

            # 元数据行(未进字段段时)
            if cur_table and not in_fields:
                if c1 == "中文名" and cur_table.get("table_name"):
                    if db_tables:
                        db_tables[-1]["cn_name"] = c2
                    cur_table["cn_name"] = c2
                elif c1 == "对象号" and cur_table.get("table_name"):
                    if db_tables:
                        db_tables[-1]["object_no"] = c2
                    cur_table["object_no"] = c2
                continue

            # 字段行:col2=字段名(字段数据在 col2..col6,非 col1)
            if in_fields and cur_table.get("table_name") and c2:
                db_fields.append({
                    "table_name": cur_table["table_name"],
                    "field_name": c2,
                    "field_type": c3,
                    "nullable": c4,
                    "field_desc": c5,
                    "field_comment": c6,
                    "source_file": sf,
                })

    logs.info(f"[mapping_etl] 解析完成 filename={filename} tables={len(db_tables)} fields={len(db_fields)}")
    return db_tables, db_fields


def __to_stream(file_bytes: bytes):
    import io
    return io.BytesIO(file_bytes)