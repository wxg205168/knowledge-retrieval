# -*- coding: utf-8 -*-
"""API ETL:接口规范文档 → interface_message + interface_field + narrative。

支持三种输入(按文件 magic bytes 自动分流,不再绑定单一格式):
  - pdf:用户直接上传 PDF → 复用 pdf2docx 先转 docx(PDFFileStorageAdapter._convert_pdf_to_docx_bytes),
    再走 docx 路径(python-docx 按表头分桶)。与业务规则(RULE)走 FileParseService 的 PDF→docx→markdown 链一致,
    区别在 API 侧拿到 docx 后直接喂 _parse_api_docx,保留接口表抽取逻辑。
  - docx 原件:zip(PK) → python-docx 解析(老路径,按 body 顺序遍历 paragraph+table)。
  - markdown/txt:用户预先把 word/pdf 转成 markdown(.txt/.md),按 `##` 标题 + 管道表解析。
  三种路径共用同一套表头分桶启发式(_classify_rows),抽到的结构一致。

真实表形状(已核对 docx 样本 Ver1.31 + md 样本 Ver1.32):
  - 字段表:header ('域名','字段描述') → interface_field 行(field_name=域名, field_desc=字段描述)
    per-message 字段表多为 ['Tag','域名','必须','字段描述'],Tag 列现回填进 field_tag(原被丢)。
  - 报文清单表:header 含 'ApplID'/'MsgType'/'报文号' → interface_message 行
  - 参考/字典表:含说明性列('说明'/'含义'/'类型定义'/'字段描述'/'可选字段填写说明')→ interface_field 行
    (6.1 数据类型 / 6.2 会话层域定义 / 6.3 业务层域定义 / 名词释义 / AppID 说明 等,
    原先被跳过致数据字典查询不可命中;name/tag/类型 列分别进 field_name/field_tag/field_type,
    desc 拼接其余列保真)
  - 其余(枚举矩阵/平台时段/流程时序表):跳过(info,不阻断)

markdown 形态(Ver1.32.txt):整篇以字面 `\n` 作换行(0 真换行),先转真换行;
标题 `## 一、 前言` / `## 2.1 连接` / `## 2.1.1 通信版本号`,层级由编号推断
(中文序号章=1,`X.Y`=2,`X.Y.Z`=3);表为 markdown 管道表 `| ... |`,单元格内 `<br>` 清成空格。

失败语义(不再静默 0 行成功):
  - 格式不匹配/打不开/空内容 → 抛 ValueError(ingest 透传标文件失败,用户可见)。
  - 打开了但抽到 0 行(文档确无可识别报文表)→ 正常返回 [](Phase 4 接受覆盖不全)。

返回 (interface_messages, interface_fields, narrative_chunks):
  narrative_chunks = [{section_path, text}] 供 ES api_narrative_store(PageIndex 叙述)。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

from commons import logs


def _heading_level(style_name: str) -> int:
    if not style_name:
        return 0
    m = re.match(r"Heading\s*(\d+)", style_name)
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------------------
# 入口:格式自动分流
# ---------------------------------------------------------------------------

def parse_api(file_bytes: bytes, filename: str, source_file: str = "") -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """按 magic bytes 分流:pdf → 先转 docx 再走 docx 路径;docx → docx 路径;否则 markdown/txt 路径。"""
    sf = source_file or filename
    if _looks_like_pdf(file_bytes):
        # PDF:复用已有的 pdf2docx 转换(PDFFileStorageAdapter._convert_pdf_to_docx_bytes),
        # 拿到 docx 字节后喂 _parse_api_docx(python-docx 按表头分桶抽报文/字段),与 RULE 走的
        # PDF→docx→markdown 链一致,只是 API 侧直接用 docx 结构不走 markdown 扁平化。
        try:
            from services.file_storage_adapters.pdf_adapter import PDFFileStorageAdapter
            docx_bytes = PDFFileStorageAdapter._convert_pdf_to_docx_bytes(file_bytes)
        except Exception as e:
            raise ValueError(f"API PDF 转 docx 失败(检查 PDF 是否损坏): {e}") from e
        return _parse_api_docx(docx_bytes, filename, sf)
    if _looks_like_docx(file_bytes):
        return _parse_api_docx(file_bytes, filename, sf)
    # markdown/txt 路径
    try:
        text = file_bytes.decode("utf-8", errors="replace")
    except Exception as e:  # pragma: no cover
        raise ValueError(f"API 文件既非 docx/pdf 也无法解码为文本: {e}") from e
    if not text.strip():
        raise ValueError(f"API 文件内容为空 filename={filename}")
    return _parse_api_markdown(text, filename, sf)


def _looks_like_pdf(file_bytes: bytes) -> bool:
    """PDF magic = '%PDF'。"""
    return file_bytes[:4] == b"%PDF"


def _looks_like_docx(file_bytes: bytes) -> bool:
    """docx = zip,magic = PK\x03\x04。"""
    return file_bytes[:4] == b"PK\x03\x04"


# ---------------------------------------------------------------------------
# 共享:表头分桶 + 行发射(字符串行,docx 与 markdown 共用)
# ---------------------------------------------------------------------------

def _emit_message_rows_from_rows(hdr: List[str], rows: List[List[str]],
                                 sf: str, section_path: str,
                                 messages: List[Dict[str, Any]]) -> None:
    def _find_idx(*keys) -> int:
        for i, h in enumerate(hdr):
            for k in keys:
                if k in h:
                    return i
        return -1

    idx_msg = _find_idx("MsgType", "报文号")
    idx_name = _find_idx("说明", "ApplID", "应用标识")
    idx_biz = _find_idx("业务")
    idx_plat = _find_idx("平台")
    for cells in rows:
        if not any(cells):
            continue
        msg_type = cells[idx_msg] if 0 <= idx_msg < len(cells) else ""
        msg_name = cells[idx_name] if 0 <= idx_name < len(cells) else ""
        if not msg_type and not msg_name:
            continue
        business = cells[idx_biz] if 0 <= idx_biz < len(cells) else ""
        platform = cells[idx_plat] if 0 <= idx_plat < len(cells) else ""
        messages.append({
            "msg_type": msg_type.strip(),
            "msg_name": msg_name.strip(),
            "business": business.strip(),
            "platform": platform.strip(),
            "section_path": section_path,
            "source_file": sf,
        })


def _emit_field_rows_from_rows(hdr: List[str], rows: List[List[str]],
                               sf: str, section_path: str, leaf: str,
                               fields: List[Dict[str, Any]]) -> None:
    # 找 '域名' 列(取最后一个,变体里第二个域名才是字段名)、'字段描述' 列与 'Tag' 列(可选)
    # Tag 列原先被丢弃(field_tag 恒空),现补回——per-message 字段表 header 多为
    # ['Tag','域名','必须','字段描述'],Tag 是字段在 FIX/STEP 里的数字标识,检索"Side(54)"
    # 这类查询需要它。纯增量:旧路径 field_tag="",现填实际值。
    idx_name = -1
    idx_desc = -1
    idx_tag = -1
    for i, h in enumerate(hdr):
        hs = h.strip()
        if hs == "域名":
            idx_name = i  # 取最后一个域名列
        if "字段描述" in h:
            idx_desc = i
        if hs == "Tag":
            idx_tag = i
    if idx_name < 0 or idx_desc < 0:
        return
    for cells in rows:
        if not any(cells):
            continue
        field_name = cells[idx_name] if idx_name < len(cells) else ""
        field_desc = cells[idx_desc] if idx_desc < len(cells) else ""
        if not field_name and not field_desc:
            continue
        field_tag = cells[idx_tag].strip() if 0 <= idx_tag < len(cells) else ""
        fields.append({
            "msg_type": leaf or "",
            "field_tag": field_tag,
            "field_name": field_name.strip(),
            "field_type": "",
            "field_length": "",
            "field_desc": field_desc.strip(),
            "section_path": section_path,
            "source_file": sf,
        })


# 参考/字典表识别用的"说明性列"关键字(出现任一即视为可抽字段行,保证数据完整性)
_REF_DESC_KEYS = ("字段描述", "说明", "含义", "类型定义", "可选字段填写说明")


def _emit_reference_rows_from_rows(hdr: List[str], rows: List[List[str]],
                                   sf: str, section_path: str, leaf: str,
                                   fields: List[Dict[str, Any]]) -> None:
    """参考/字典表 → interface_field 行。

    用于标准字段表(域名+字段描述)形状之外的、含说明性列的字典表,典型形态:
      - 6.1 数据类型        ['数据类型','类型定义','说明']
      - 6.2 会话层域定义    ['Tag','域名','类型','说明']
      - 6.3 业务层域定义    ['Tag','域名','类型','说明']   ← 179 行,最高价值
      - 名词释义            ['词汇缩写','含义']
      - AppID 可选字段说明  ['应用标识 AppID','可选字段填写说明']
    这些表原先在 _classify_rows 末尾被"跳过未识别表"丢弃,内容不落任何检索存储,
    导致"Side(54) 类型/含义"等数据字典查询无法命中。现统一抽成 interface_field 行。

    列定位:
      - name 列优先级:header=='域名' > =='数据类型' > =='词汇缩写' > =='消息类型'
        > 含 'AppID'/'ApplID' > 首列兜底。
      - tag 列:header=='Tag'(精确);type 列:header=='类型'(精确,不会误匹 '类型定义')。
      - desc:除 name/tag/type 外的所有列按 'header: value' 拼接(仅非空),最大化保真——
        例如 6.1 会把 '类型定义' 与 '说明' 都纳入 desc。
    msg_type 取 section leaf(如 '6.3 业务层域定义'),与 per-message 字段行的 msg_type
    (具体报文名)不同 → PK(_hash_id(doc_id,"if",msg_type,field_tag,field_name))不冲突,字典行
    与 per-message 字段行可共存。
    """
    def _find_exact(*keys) -> int:
        for i, h in enumerate(hdr):
            if h.strip() in keys:
                return i
        return -1

    def _find_contains(*keys) -> int:
        for i, h in enumerate(hdr):
            for k in keys:
                if k in h:
                    return i
        return -1

    idx_name = _find_exact("域名", "数据类型", "词汇缩写", "消息类型")
    if idx_name < 0:
        idx_name = _find_contains("AppID", "ApplID")
    if idx_name < 0:
        idx_name = 0  # 首列兜底
    idx_tag = _find_exact("Tag")
    idx_type = _find_exact("类型")
    structural = {idx_name, idx_tag, idx_type}

    for cells in rows:
        if not any(cells):
            continue
        field_name = cells[idx_name].strip() if 0 <= idx_name < len(cells) else ""
        parts: List[str] = []
        for i, h in enumerate(hdr):
            if i in structural:
                continue
            val = cells[i].strip() if i < len(cells) else ""
            if not val:
                continue
            hh = h.strip()
            parts.append(f"{hh}: {val}" if hh else val)
        field_desc = " | ".join(parts).strip()
        if not field_name and not field_desc:
            continue
        field_tag = cells[idx_tag].strip() if 0 <= idx_tag < len(cells) else ""
        field_type = cells[idx_type].strip() if 0 <= idx_type < len(cells) else ""
        fields.append({
            "msg_type": leaf or "",
            "field_tag": field_tag,
            "field_name": field_name,
            "field_type": field_type,
            "field_length": "",
            "field_desc": field_desc,
            "section_path": section_path,
            "source_file": sf,
        })


def _classify_rows(hdr: List[str], rows: List[List[str]], sf: str,
                   section_path: str, leaf: str,
                   messages: List[Dict[str, Any]],
                   fields: List[Dict[str, Any]]) -> None:
    """表头分桶启发式:
    - MsgType/ApplID/报文号 → message
    - 域名 + 字段描述       → per-message 字段表(含 Tag 列回填)
    - 含说明性列(说明/含义/类型定义/字段描述/可选字段填写说明)→ 参考/字典表字段行
    - 其余(枚举矩阵/流程时序表)→ 跳过(噪控)
    """
    if not hdr:
        return
    joined = "|".join(hdr)
    if "MsgType" in joined or "ApplID" in joined or "报文号" in joined:
        _emit_message_rows_from_rows(hdr, rows, sf, section_path, messages)
        return
    # 标准 per-message 字段表:域名(精确列名) + 字段描述(子串,兼容 '字段描述(必填)' 变体)
    if "域名" in hdr and "字段描述" in joined:
        _emit_field_rows_from_rows(hdr, rows, sf, section_path, leaf, fields)
        return
    # 参考/字典表:含说明性列即抽,保证数据字典(6.1/6.2/6.3/名词释义/AppID 说明)可检索
    if any(k in joined for k in _REF_DESC_KEYS):
        _emit_reference_rows_from_rows(hdr, rows, sf, section_path, leaf, fields)
        return
    logs.info(f"[api_etl] 跳过未识别表 section={section_path} header={hdr[:4]}")


# ---------------------------------------------------------------------------
# docx 路径
# ---------------------------------------------------------------------------

def _parse_api_docx(file_bytes: bytes, filename: str, sf: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    try:
        import docx
        from docx.text.paragraph import Paragraph
        from docx.table import Table
        from docx.oxml.ns import qn
    except Exception as e:
        raise ValueError(f"API docx 解析依赖 python-docx 不可用: {e}") from e
    try:
        import io
        d = docx.Document(io.BytesIO(file_bytes))
    except Exception as e:
        raise ValueError(
            f"API 文件按 docx 打开失败(若是 markdown/txt 请直接用该格式上传,不要改扩展名为 .docx): {e}"
        ) from e

    messages: List[Dict[str, Any]] = []
    fields: List[Dict[str, Any]] = []
    narrative: List[Dict[str, Any]] = []

    # Heading 栈:[(level, text)]
    stack: List[Tuple[int, str]] = []
    cur_section_path = ""
    cur_leaf = ""  # 当前叶子 heading 文本(报文小节名,作 msg_type 兜底)
    narrative_buf: List[str] = []

    def _flush_narrative():
        text = "\n".join(narrative_buf).strip()
        if text:
            narrative.append({"section_path": cur_section_path, "text": text})
        narrative_buf.clear()

    body = d.element.body
    for child in body.iterchildren():
        tag = child.tag
        if tag == qn("w:p"):
            p = Paragraph(child, d)
            style = p.style.name if p.style else ""
            text = p.text.strip()
            lvl = _heading_level(style)
            if lvl > 0:
                _flush_narrative()
                while stack and stack[-1][0] >= lvl:
                    stack.pop()
                stack.append((lvl, text))
                cur_section_path = " > ".join(t for _, t in stack)
                cur_leaf = text
            else:
                if text and len(text) > 6:
                    narrative_buf.append(text)
        elif tag == qn("w:tbl"):
            _flush_narrative()
            tbl = Table(child, d)
            _classify_table(tbl, sf, cur_section_path, cur_leaf, messages, fields)

    _flush_narrative()
    logs.info(
        f"[api_etl] 解析完成(docx) filename={filename} messages={len(messages)} "
        f"fields={len(fields)} narrative={len(narrative)}"
    )
    return messages, fields, narrative


def _row_cells(row) -> List[str]:
    return [c.text.strip() for c in row.cells]


def _classify_table(tbl, sf: str, section_path: str, leaf: str,
                    messages: List[Dict[str, Any]], fields: List[Dict[str, Any]]) -> None:
    if len(tbl.rows) == 0:
        return
    hdr = _row_cells(tbl.rows[0])
    rows = [_row_cells(r) for r in tbl.rows[1:]]
    _classify_rows(hdr, rows, sf, section_path, leaf, messages, fields)


# ---------------------------------------------------------------------------
# markdown/txt 路径
# ---------------------------------------------------------------------------

_MD_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_MD_SEP = re.compile(r"^\|?[\s\-:|]+\|?$")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)


def _md_heading_level(title: str) -> int:
    """从标题编号推断层级(标题都是 `##`,层级靠编号):中文序号章=1,`X.Y`=2,`X.Y.Z`=3。"""
    t = title.strip()
    if re.match(r"^[一二三四五六七八九十百]+、", t) or re.match(r"^第[一二三四五六七八九十百0-9]+章", t):
        return 1
    m = re.match(r"^(\d+(?:\.\d+)*)", t)
    if m:
        return m.group(1).count(".") + 1
    return 1


def _md_split_row(line: str) -> List[str]:
    l = line.strip()
    if l.startswith("|"):
        l = l[1:]
    if l.endswith("|"):
        l = l[:-1]
    return [_BR_RE.sub(" ", c).strip() for c in l.split("|")]


def _parse_md_table(block: List[str]) -> Tuple[List[str], List[List[str]]]:
    """block = 连续以 | 开头的行;返回 (header, rows)。无分隔行 → 空表。"""
    if len(block) < 2:
        return [], []
    hdr = _md_split_row(block[0])
    if not _MD_SEP.match(block[1].strip()):
        return hdr, []
    rows = [_md_split_row(l) for l in block[2:]]
    rows = [r for r in rows if any(c for c in r)]
    return hdr, rows


def _parse_api_markdown(text: str, filename: str, sf: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    # 用户从 word/pdf 转 markdown 时常以字面 \n 作换行(0 真换行),先转真换行
    text = text.replace("\\n", "\n")
    lines = text.split("\n")

    messages: List[Dict[str, Any]] = []
    fields: List[Dict[str, Any]] = []
    narrative: List[Dict[str, Any]] = []

    stack: List[Tuple[int, str]] = []
    cur_section_path = ""
    cur_leaf = ""
    narrative_buf: List[str] = []

    def _flush_narrative():
        t = "\n".join(narrative_buf).strip()
        if t:
            narrative.append({"section_path": cur_section_path, "text": t})
        narrative_buf.clear()

    i, n = 0, len(lines)
    while i < n:
        line = lines[i].strip()
        m = _MD_HEADING.match(line)
        if m:
            _flush_narrative()
            title = m.group(1).strip()
            lvl = _md_heading_level(title)
            while stack and stack[-1][0] >= lvl:
                stack.pop()
            stack.append((lvl, title))
            cur_section_path = " > ".join(t for _, t in stack)
            cur_leaf = title
            i += 1
            continue
        if line.startswith("|"):
            j = i
            while j < n and lines[j].strip().startswith("|"):
                j += 1
            block = lines[i:j]
            i = j
            _flush_narrative()
            hdr, rows = _parse_md_table(block)
            if hdr:
                _classify_rows(hdr, rows, sf, cur_section_path, cur_leaf, messages, fields)
            continue
        if line:
            # 跳过极短行(如单字符序号);与 docx 路径 len>6 一致以减噪
            if len(line) > 1:
                narrative_buf.append(line)
        i += 1

    _flush_narrative()
    logs.info(
        f"[api_etl] 解析完成(md) filename={filename} messages={len(messages)} "
        f"fields={len(fields)} narrative={len(narrative)}"
    )
    return messages, fields, narrative