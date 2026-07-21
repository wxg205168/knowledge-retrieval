# -*- coding: utf-8 -*-
"""
RuleChapterParser —— 规则文档章条树解析(零 LLM)

针对以十进制条款编号(1.1 / 2.1.1 / 3.1.5)作结构路径、以「第X章/节」作标题的
规则文档(如《上海证券交易所交易规则》)。条款号本身即结构路径:
3.1.5 = 第3章·第1节·第5条;2.3 = 第2章·第3条(无节层级)。因此纯正则即可建章条树,
不需要 chapter_regex_splitter 的 LLM 推断。

输出 RuleClause 列表,供入库侧落 {domain}_rule_store(条款级、去向量化)。
解析失败(非此类文档)返回空列表,调用方静默落回老 chunk 链路。

设计要点:
- 零 LLM、零外部依赖,纯字符特征。
- 跳过目录:定位「目 录」行,正文从其后首个「第X章」行开始;无目录则从首个章行开始。
- chapter/section/clause_no 明文存(供精确查找);条款正文(text)由调用方混淆。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List


# 章/节标题:行首「第X章/节」+ 空白 + 标题文字。中文数字或阿拉伯数字。
_CHAPTER_RE = re.compile(r"^第[零一二三四五六七八九十百千0-9]+章\s+(.+?)\s*$")
_SECTION_RE = re.compile(r"^第[零一二三四五六七八九十百千0-9]+节\s+(.+?)\s*$")
# 条款号:行首十进制编号(至少两段,如 1.1 / 2.1.1 / 3.1.5)+ 空白(半角或全角)+ 正文。
_CLAUSE_RE = re.compile(r"^(\d+(?:\.\d+)+)[\s　]+(.*)$")
# 目录标记(「目 录」「目  录」等)
_TOC_RE = re.compile(r"^目\s*录\s*$")
# 行首 markdown 标题标记(如「## 第一章 总则」「## 1.1 ...」)。
# 部分 .txt 是 markdown 导出,每行带 ## 前缀;下方 ^第/^\d 正则锚定行首,
# 不剥前缀会整体不匹配致 0 节点(如《深圳证券交易所交易规则》)。纯文本无 # 时原样返回。
_MD_PREFIX_RE = re.compile(r"^\s*#+\s*")


def _strip_md_prefix(line: str) -> str:
    """剥行首 markdown 标题标记(## / ### ...)后再 strip。无标记时原样。"""
    return _MD_PREFIX_RE.sub("", line).strip()


@dataclass
class RuleClause:
    """单条规则条款。"""
    clause_no: str      # "3.1.5" / "2.3" / "1.1" —— 结构路径本身
    chapter: str        # "第三章 证券买卖"
    section: str        # "第一节 一般规定"(无节时为 "")
    chapter_path: str   # "第三章 证券买卖 > 第一节 一般规定 > 3.1.5"
    text: str           # 条款正文(累积到下一个条款/章/节标题前)


@dataclass
class DocNode:
    """文档树节点(章/节/条三级),供 PageIndex 层级导航。

    结构键(node_key/parent_key)在文档内唯一、不含 doc_id;调用方拼 doc_id 成
    全局唯一的 node_id/parent_id(见 ingest_pipeline._compose_node_ids)。这样
    解析器保持纯文本、无 doc_id 依赖,回填脚本也能从已入库条款字段复算同一套键。

    - chapter 节点:node_key="ch::{chapter}", parent_key=""
    - section 节点:node_key="sec::{chapter}::{section}", parent_key="ch::{chapter}"
    - clause 节点:node_key="cl::{clause_no}",
      parent_key="sec::{chapter}::{section}"(有节)或 "ch::{chapter}"(无节)
    """
    node_type: str       # "chapter" | "section" | "clause"
    level: int           # 1=章, 2=节, 3=条
    title: str           # 章/节标题原文;条款为 clause_no
    chapter: str         # 所属章标题(全);章节点自身即此值
    section: str         # 所属节标题(全);无节为 ""
    clause_no: str       # 条款号;章/节为 ""
    chapter_path: str    # "章 > 节 > 条";章节点="章",节节点="章 > 节"
    text: str            # 条款正文;章/节为 ""
    node_key: str        # 文档内唯一结构键
    parent_key: str      # 父节点结构键;章节点为 ""


def parse_rule_document(text: str) -> List[RuleClause]:
    """解析规则文档为条款列表。非此类文档(无章/无条款)返回 []。

    纯正则,零 LLM。保留向后兼容;新链路用 parse_rule_nodes 拿完整文档树。
    """
    nodes = parse_rule_nodes(text)
    return [
        RuleClause(
            clause_no=n.clause_no,
            chapter=n.chapter,
            section=n.section,
            chapter_path=n.chapter_path,
            text=n.text,
        )
        for n in nodes if n.node_type == "clause"
    ]


def _scan_rule_lines(lines: List[str]):
    """单遍扫描规则文档行,产出 (clauses, chapter_order, section_order)。

    - clauses: List[RuleClause](同旧 parse_rule_document 产出)
    - chapter_order: List[str] 按首次出现顺序的去重章标题
    - section_order: List[(chapter, section)] 按首次出现顺序的去重 (章,节)
    """
    start_idx = 0
    toc_idx = -1
    for i, ln in enumerate(lines):
        if _TOC_RE.match(_strip_md_prefix(ln)):
            toc_idx = i
            break
    if toc_idx >= 0:
        for j in range(toc_idx + 1, len(lines)):
            if _CHAPTER_RE.match(_strip_md_prefix(lines[j])):
                start_idx = j
                break
    else:
        for j, ln in enumerate(lines):
            if _CHAPTER_RE.match(_strip_md_prefix(ln)):
                start_idx = j
                break

    cur_chapter = ""
    cur_section = ""
    cur_clause: RuleClause | None = None
    out: List[RuleClause] = []
    chapter_order: List[str] = []
    section_order: List[tuple] = []
    _seen_ch = set()
    _seen_sec = set()

    def _flush() -> None:
        nonlocal cur_clause
        if cur_clause is not None:
            t = cur_clause.text.strip()
            if t:
                cur_clause.text = t
                out.append(cur_clause)
            cur_clause = None

    for ln in lines[start_idx:]:
        s = _strip_md_prefix(ln)
        if not s:
            if cur_clause is not None:
                cur_clause.text += "\n"
            continue

        m_ch = _CHAPTER_RE.match(s)
        if m_ch:
            _flush()
            cur_chapter = s
            cur_section = ""
            if cur_chapter not in _seen_ch:
                _seen_ch.add(cur_chapter)
                chapter_order.append(cur_chapter)
            continue

        m_sec = _SECTION_RE.match(s)
        if m_sec:
            _flush()
            cur_section = s
            key = (cur_chapter, cur_section)
            if cur_chapter and key not in _seen_sec:
                _seen_sec.add(key)
                section_order.append(key)
            continue

        m_cl = _CLAUSE_RE.match(s)
        if m_cl:
            _flush()
            clause_no = m_cl.group(1)
            body = m_cl.group(2) or ""
            chapter_path_parts = [p for p in (cur_chapter, cur_section, clause_no) if p]
            cur_clause = RuleClause(
                clause_no=clause_no,
                chapter=cur_chapter,
                section=cur_section,
                chapter_path=" > ".join(chapter_path_parts),
                text=body,
            )
            continue

        if cur_clause is not None:
            cur_clause.text += "\n" + s

    _flush()
    return out, chapter_order, section_order


def parse_rule_nodes(text: str) -> List[DocNode]:
    """解析规则文档为章/节/条三级文档树节点列表。非此类文档返回 []。

    纯正则,零 LLM。产出顺序:先章节点(出现序)、再节节点(出现序)、再条款节点
    (解析序)。调用方据此 upsert 到 {domain}_rule_store,并拼 doc_id 成 node_id/parent_id。

    章节节点 text 为空(章/节本身无正文;其上下文由下属条款的 chapter_path 承载)。
    """
    if not text:
        return []
    lines = text.splitlines()
    clauses, chapter_order, section_order = _scan_rule_lines(lines)

    nodes: List[DocNode] = []

    # 章节点(仅保留实际拥有条款的章——避免空章污染导航)
    chapters_with_clauses = {c.chapter for c in clauses if c.chapter}
    for ch in chapter_order:
        if ch not in chapters_with_clauses:
            continue
        nodes.append(DocNode(
            node_type="chapter", level=1, title=ch,
            chapter=ch, section="", clause_no="",
            chapter_path=ch, text="",
            node_key=f"ch::{ch}", parent_key="",
        ))

    # 节节点(仅保留实际拥有条款的节)
    sections_with_clauses = {(c.chapter, c.section) for c in clauses if c.chapter and c.section}
    for (ch, sec) in section_order:
        if (ch, sec) not in sections_with_clauses:
            continue
        nodes.append(DocNode(
            node_type="section", level=2, title=sec,
            chapter=ch, section=sec, clause_no="",
            chapter_path=f"{ch} > {sec}", text="",
            node_key=f"sec::{ch}::{sec}", parent_key=f"ch::{ch}",
        ))

    # 条款节点
    for c in clauses:
        if c.section:
            parent_key = f"sec::{c.chapter}::{c.section}"
        elif c.chapter:
            parent_key = f"ch::{c.chapter}"
        else:
            parent_key = ""
        nodes.append(DocNode(
            node_type="clause", level=3, title=c.clause_no,
            chapter=c.chapter, section=c.section, clause_no=c.clause_no,
            chapter_path=c.chapter_path, text=c.text,
            node_key=f"cl::{c.clause_no}", parent_key=parent_key,
        ))

    return nodes