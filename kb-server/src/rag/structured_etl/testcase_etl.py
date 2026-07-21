# -*- coding: utf-8 -*-
"""TESTCASE ETL:测试用例 xlsx → testcase 行(表头检测 + LLM 列映射,不绑死单一模板)。

设计:不同团队用例模板表头各异(场景ID/Test Name/... vs 用例编号/用例名称/... vs
业务品种/业务类型/测试项/测试要点 ...)。两段式:

  1. 表头行检测:多 sheet 扫前 20 行,按「关键字命中数 + 列密度 + 下方数据行数 + 最早行」
     挑最像表头的一行。关键字命中用于在数据行很密的表里区分表头与数据行(表头格命中
     用例编号/步骤/期望 等词,数据格一般不命中);关键字全 0 的清单型模板(如 ETF 测试要点表)
     靠列密度 + 下方数据行数 + 最早行兜底定位表头。
  2. 列→语义键映射:默认用 LLM 把每个表头列映射到下列 8 个语义键之一或 null(通用,
     任意表头/语言/措辞都能处理);LLM 不可用/失败/未传 conf/被开关关闭 时回退到关键字
     子串匹配(白名单,仅认已知词)。两者都跑时取映射列数更多者(LLM 优先),保证已知模板
     在 LLM 偶发欠标时不回退。

语义键:case_id / test_name / scenario(场景/业务品种/类型/类别) / purpose(测试目的)
  / precondition(前置条件) / step_no(步骤编号) / step(测试步骤/测试要点/检查点)
  / expected(期望结果)

规则:
  - 映射后语义键 < 2 列 → 抛 ValueError(ingest 标文件失败,不再静默 0 行成功)。
  - 某语义键文件里没有 → 该字段全留空(不报错)。
  - step_no 缺失 → 按行号自动编号(保证 upsert rid 唯一,避免去重丢行)。
  - 所有原始列按表头存入 payload(明文),不丢未识别列。

返回 List[dict],键对齐 PGStoreService.upsert_testcase。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from commons import logs

# 语义键 → 候选表头关键字(子串匹配,大小写不敏感)。用于【表头行检测】与【LLM 不可用时的
# 关键字回退映射】。列内任一关键字命中即归此列;一格命中多列时按最长关键字归(步骤编号 vs
# 步骤 → 步骤编号;用例编号 vs 用例名称 → 编号优先)。
_KEY_COLUMNS: List[tuple] = [
    ("case_id",      ["用例编号", "用例号", "用例id", "caseid", "case id", "case no", "case_no"]),
    ("test_name",    ["用例名称", "用例标题", "用例名", "测试用例名称", "test name", "test_name"]),
    ("scenario",     ["场景id", "场景名称", "场景", "scenario"]),
    ("purpose",      ["测试目的", "测试目标", "目的", "purpose"]),
    ("precondition", ["前提条件", "前置条件", "前提", "前置", "precondition"]),
    ("step_no",      ["步骤编号", "步骤序号", "步骤id", "步骤号", "step no", "step_no", "step id"]),
    ("step",         ["测试步骤", "操作步骤", "步骤", "step"]),
    ("expected",     ["期望结果", "预期结果", "预期/期望结果", "期望", "预期", "expected"]),
]

# LLM 列映射的 8 个语义键及其语义说明(写进 prompt 给 LLM 看的口径)。
_SCHEMA_KEYS = ("case_id", "test_name", "scenario", "purpose",
                "precondition", "step_no", "step", "expected")
_SCHEMA_DESC = {
    "case_id":      "用例编号/用例ID/CaseID(唯一标识一个用例的编号)",
    "test_name":    "用例名称/测试用例标题/测试项(用例的名称或测试项)",
    "scenario":     "场景/测试场景/业务品种/业务类型/类别(用例所属业务场景或分组)",
    "purpose":      "测试目的/测试目标(用例要达成的测试目的)",
    "precondition": "前置条件/前提条件/前提(执行用例前需满足的条件)",
    "step_no":      "步骤编号/步骤序号/步骤ID(步骤的序号)",
    "step":         "测试步骤/操作步骤/测试要点/检查点/校验点(步骤操作描述或测试检查要点)",
    "expected":     "期望结果/预期结果(步骤执行后期望的结果)",
}


def _match_key(cell_lower: str) -> str:
    """一格文本(已小写)归到哪个语义键;按最长命中关键字取,无命中返回 ''。"""
    best_key = ""
    best_len = 0
    for key, kws in _KEY_COLUMNS:
        for kw in kws:
            if kw.lower() in cell_lower and len(kw) > best_len:
                best_key = key
                best_len = len(kw)
    return best_key


def _keyword_map(header_cells: List[str]) -> Dict[int, str]:
    """关键字回退:把表头列按白名单关键字子串匹配到语义键(每键至多一列,先到先得)。"""
    col_to_key: Dict[int, str] = {}
    used = set()
    for j, cell in enumerate(header_cells):
        if not cell:
            continue
        k = _match_key(cell.lower())
        if k and k not in used:
            col_to_key[j] = k
            used.add(k)
    return col_to_key


def _detect_header_per_sheet(ws) -> Optional[Tuple[list, int]]:
    """单 sheet 内挑最像表头的行(扫前 20 行)。返回 (rows, header_idx) 或 None。

    打分 (kw_hits, non_empty, data_below, -i):关键字命中优先(密集数据表里区分表头/数据);
    其次列密度;其次下方数据行数;最后最早行(表头总在数据前)。三者兜底保证无关键字模板
    (如 ETF 测试要点表)也能定位表头。

    多 sheet 工作簿由 parse_testcase 逐 sheet 调本函数,各自识别表头并合并入库——不同 sheet
    表头列布局常不同(如「标题/前置条件/步骤/预期结果」与「Test Case ID/测试目的/Test Name」
    并存),只取单一最优 sheet 会丢其余 sheet 的用例(如北交所汇总 3 sheet 共 627 行,旧逻辑只
    入库列数最多的协议 sheet 74 行,丢弃含经手费/佣金用例的 401 行主表)。
    """
    rows = list(ws.iter_rows(values_only=True))
    best = None  # (score, header_idx)
    for i in range(min(len(rows), 20)):
        cells = [str(c).strip() if c is not None else "" for c in rows[i]]
        non_empty = sum(1 for c in cells if c)
        if non_empty < 2:
            continue
        data_below = 0
        for rr in rows[i + 1:]:
            if any((c is not None and str(c).strip()) for c in rr):
                data_below += 1
        if data_below < 1:
            continue  # 表头下须有数据行
        kw_hits = sum(1 for c in cells if c and _match_key(c.lower()))
        score = (kw_hits, non_empty, data_below, -i)
        if best is None or score > best[0]:
            best = (score, i)
    if best is None:
        return None
    return (rows, best[1])


def _llm_map_headers(conf, header_cells: List[str]) -> Optional[Dict[int, str]]:
    """LLM 把表头列映射到语义键;返回 {col_idx: key}。不可用/失败/关闭返回 None。

    非阻塞:任何异常都回退(返回 None 由调用方转关键字)。每个语义键至多一列(先到先得)。
    """
    if conf is None:
        return None
    try:
        enabled = (conf.find_first_value("$.agentic_rag.structured") or {}).get(
            "testcase_llm_header_map_enabled", True)
    except Exception:
        enabled = True
    if not enabled:
        return None
    items = [(idx, txt) for idx, txt in enumerate(header_cells) if txt]
    if not items:
        return None
    try:
        from rag.llm_client import get_chat_openai_with_json_retry
        from langchain_core.messages import SystemMessage, HumanMessage
    except Exception as e:
        logs.warn(f"[testcase_etl] LLM 依赖导入失败,回退关键字: {e}")
        return None
    try:
        client = get_chat_openai_with_json_retry(
            conf, model_config_key="llm-model-text-default",
            request_timeout=120, max_completion_tokens=1500)
    except Exception as e:
        logs.warn(f"[testcase_etl] LLM 客户端构建失败,回退关键字: {e}")
        return None
    if client is None:
        return None
    key_desc = "\n".join(f"- {k}: {_SCHEMA_DESC[k]}" for k in _SCHEMA_KEYS)
    lines = "\n".join(f"{n}. {txt}" for n, (_, txt) in enumerate(items, 1))
    guide = (
        "你是测试用例表格列识别专家。下面给出一个测试用例 Excel 的表头列(按顺序编号),"
        "请把每列映射到下列语义键之一;若该列不属于任何语义键,给 null。\n\n"
        f"语义键(只能取这 8 个或 null):\n{key_desc}\n\n"
        "要求:\n"
        "1. 每个语义键至多由一列映射(多列都适合时选最贴切的一列),其余适合的列给 null。\n"
        "2. 只在语义确实吻合时才映射;拿不准的列给 null,不要勉强。\n"
        "3. 严格返回一个 JSON 对象(先一两句简短推理,再给 JSON),结构示例:\n"
        '{"mapping":[{"index":1,"key":"scenario"},{"index":2,"key":null}]}\n'
        "index 为下面列表中的列序号(从 1 开始),与列表顺序对应。不得返回其他可解析的 JSON。"
    )
    user = f"表头列(按顺序编号):\n{lines}\n\n请映射并返回上述 JSON。"
    try:
        parsed = client.invoke([SystemMessage(content=guide), HumanMessage(content=user)])
    except Exception as e:
        logs.warn(f"[testcase_etl] LLM 表头映射 invoke 失败,回退关键字: {e}")
        return None
    if not isinstance(parsed, dict):
        logs.warn(f"[testcase_etl] LLM 未返回 JSON 对象,回退关键字 preview={str(parsed)[:160]}")
        return None
    mapping = parsed.get("mapping")
    if not isinstance(mapping, list):
        return None
    col_to_key: Dict[int, str] = {}
    used = set()
    for m in mapping:
        if not isinstance(m, dict):
            continue
        key = m.get("key")
        if key is None or str(key).strip().lower() in ("", "null", "none"):
            continue
        if key not in _SCHEMA_KEYS:
            continue
        pos = m.get("index")
        try:
            pos = int(pos)
        except Exception:
            continue
        # LLM 的 index 是【非空表头编号列表】的 1-based 序号,回查真实列号(空列不进列表,
        # 故不能直接用 pos-1 当列号,否则中间空列会错位)。
        if pos < 1 or pos > len(items) or key in used:
            continue
        idx = items[pos - 1][0]
        col_to_key[idx] = key
        used.add(key)
    if not col_to_key:
        return None
    return col_to_key


def parse_testcase(file_bytes: bytes, filename: str, source_file: str = "",
                   conf: Any = None) -> List[Dict[str, Any]]:
    try:
        import openpyxl
    except Exception as e:
        raise ValueError(f"TESTCASE 解析依赖 openpyxl 不可用: {e}") from e
    try:
        wb = openpyxl.load_workbook(__to_stream(file_bytes), read_only=True, data_only=True)
    except Exception as e:
        # loud-fail:打不开(非 xlsx / 损坏)→ 抛错,ingest 标文件失败,不再静默 0 行成功。
        # TESTCASE 需 xlsx(.xlsx);若是 csv/txt 等请先转 xlsx 或换类型。
        raise ValueError(f"TESTCASE 文件按 xlsx 打开失败(需 .xlsx): {e}") from e

    # 多 sheet 逐个识别表头并合并入库:不同 sheet 表头列布局常不同(如「标题/前置条件/步骤/
    # 预期结果」与「Test Case ID/测试目的/Test Name」并存),只取单一最优 sheet 会丢其余 sheet
    # 数据。每个 sheet 独立做表头检测 + 列映射(LLM/关键字),映射到 ≥2 语义键才当作用例表处理。
    sf = source_file or filename
    out: List[Dict[str, Any]] = []
    row_counter = 0  # 跨 sheet 连续编号,保证自动 step_no 在整文档内唯一(rid 去重不丢行)
    sheets_used: List[str] = []
    for sheet_name in wb.sheetnames:
        det = _detect_header_per_sheet(wb[sheet_name])
        if det is None:
            continue
        rows, header_idx = det
        header_cells = [str(c).strip() if c is not None else "" for c in rows[header_idx]]

        # 列→语义键:LLM 优先(通用);LLM 不可用/欠标/关闭 时回退关键字。取映射列数更多者(LLM 优先)。
        llm_map = _llm_map_headers(conf, header_cells)
        kw_map = _keyword_map(header_cells)
        if llm_map and (not kw_map or len(llm_map) >= len(kw_map)):
            col_to_key, src = llm_map, "llm"
        elif kw_map:
            col_to_key, src = kw_map, ("keyword(llm-fallback)" if llm_map is not None else "keyword")
        else:
            col_to_key, src = {}, "none"
        if len(col_to_key) < 2:
            # 此 sheet 不像用例表(表头映射不足 2 语义键),跳过;其他 sheet 仍可入库。
            logs.info(
                f"[testcase_etl] 跳过 sheet={sheet_name} 列映射<2 source={src} headers={header_cells}"
            )
            continue

        sheet_rows = 0
        for r in rows[header_idx + 1:]:
            row_counter += 1
            item: Dict[str, Any] = {}
            payload: Dict[str, str] = {}
            for j, val in enumerate(r):
                # payload:所有列按原始表头存(明文),含未识别列——不丢数据。
                hdr = header_cells[j] if j < len(header_cells) else ""
                if hdr:
                    s_raw = "" if val is None else str(val).strip()
                    if s_raw:
                        payload[hdr] = s_raw
                # 固定列投影:按语义键映射(向后兼容现有 recall/decode/KG)。
                key = col_to_key.get(j)
                if not key:
                    continue
                s = "" if val is None else str(val).strip()
                if s:
                    item[key] = s
            # 有效行:至少一个业务字段非空,或 payload 有未识别列(避免纯空行)
            if not any(item.get(k) for k in
                       ("case_id", "test_name", "scenario", "purpose", "precondition", "step", "expected")) \
                    and not payload:
                continue
            if payload:
                item["payload"] = payload
            # step_no 缺失 → 按行号自动编号(跨 sheet 连续,保证 doc 内唯一),避免去重丢行
            if not item.get("step_no"):
                item["step_no"] = f"Step {row_counter}"
            item.setdefault("source_file", sf)
            # case_id 缺失 → 用 test_name/scenario 派生;两者都空则留空(rid 由 step_no 保唯一)
            if not item.get("case_id"):
                tn = item.get("test_name") or ""
                sc = item.get("scenario") or ""
                item["case_id"] = f"{sc}:{tn}" if (sc or tn) else ""
            out.append(item)
            sheet_rows += 1
        sheets_used.append(f"{sheet_name}[{src}:{len(col_to_key)}键:{sheet_rows}行]")

    if not out:
        raise ValueError(
            f"TESTCASE 未识别到足够关键列(各 sheet 均无 ≥2 列映射到 用例编号/名称/步骤/期望 等) "
            f"filename={filename} sheets={wb.sheetnames}"
        )
    logs.info(
        f"[testcase_etl] 解析完成 filename={filename} sheets={len(sheets_used)} "
        f"明细={{{', '.join(sheets_used)}}} 总行数={len(out)}"
    )
    return out


def __to_stream(file_bytes: bytes):
    import io
    return io.BytesIO(file_bytes)