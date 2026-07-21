"""narrative 层级 PageIndex 派生(Phase B)。

从 api_narrative_store 的 section_path 字符串确定性派生 node_id/parent_id/node_type/level/title,
供 recall_interface narrative 兜底按 parent_id 拉兄弟 section(同章接口)补上下文。

section_path 形态(实测):
  - 多段:`"2 实时文件和数据库接口规范 > 2.1 行情接口 mktdt00.txt"`(' > ' 拼接,数字前缀)
  - 单段 + 数字前缀:`"2.9 执行报告消息"` / `"3 盘后数据接口规范"`
  - 单段无数字前缀:`"目录"` / `"《市场参与者接口规格说明书》1.67版发布说明"`(标题页/版本说明)
  - 空字符串:整文档封面/前言无 heading

派生规则(零 LLM):
  - 多段:parent_id = 去掉最后一段的 prefix(section_path);node_type="section";level=段数
  - 单段 + 数字前缀 X.Y...:parent 键 = 去掉最后数字段(X);parent_id 指向该合成的 chapter;
    node_type="section";level=数字段数
  - 单段无数字前缀 / 空:node_type="doc",parent_id="",level=0(根/封面,不入兄弟遍历)
  - title = 叶段文本

注:同一 section_path 的多个 chunk(3000 字切分)共享同一 node_id/parent_id —— 兄弟遍历按
parent_id term 查天然按 _id 去重,无害。doc_id 用作 node_id 命名空间隔离多文档同 path。
"""
import re
from typing import Dict

# 数字前缀(可含多级点):"2.1"、"3.12.4"、"10"
_NUM_PREFIX_RE = re.compile(r"^(\d+(?:\.\d+)*)")
# 中文序号章:"一、" / "第X章"
_CN_CHAPTER_RE = re.compile(r"^(第[一二三四五六七八九十百0-9]+章|一、|二、|三、|四、|五、|六、|七、|八、|九、|十、)")


def _seg_num_prefix(seg: str) -> str:
    """返回段的数字前缀(如 '2.1'),无则返回 ''。中文序号章视为一级,返回其原文。"""
    t = seg.strip()
    m = _NUM_PREFIX_RE.match(t)
    if m:
        return m.group(1)
    if _CN_CHAPTER_RE.match(t):
        return t
    return ""


def _drop_last_num_segment(prefix: str) -> str:
    """'2.9' -> '2';'3' -> '';中文章 -> ''(无更上层)。"""
    if not prefix:
        return ""
    if _NUM_PREFIX_RE.fullmatch(prefix):
        parts = prefix.split(".")
        if len(parts) <= 1:
            return ""
        return ".".join(parts[:-1])
    return ""  # 中文章无数字上层


def derive_narrative_node(section_path: str, doc_id: str) -> Dict[str, object]:
    """从 section_path 派生 {node_id, parent_id, node_type, level, title}。

    section_path:api_narrative_store 的 ' > ' 拼接路径(可能为空)。
    doc_id:所属文档 id,作 node_id 命名空间。
    返回:node_id/parent_id/node_type/level/title 五字段(空 section_path 时 parent_id="")
    """
    sp = (section_path or "").strip()
    segments = [s.strip() for s in sp.split(" > ") if s.strip()]
    prefix = f"doc:{doc_id}:narr:"
    if not segments:
        return {
            "node_id": f"{prefix}{sp}",
            "parent_id": "",
            "node_type": "doc",
            "level": 0,
            "title": sp,
        }

    leaf = segments[-1]
    node_id = f"{prefix}{sp}"

    if len(segments) > 1:
        # 多段:parent = 去叶后的 prefix 路径
        parent_key = " > ".join(segments[:-1])
        return {
            "node_id": node_id,
            "parent_id": f"{prefix}{parent_key}",
            "node_type": "section",
            "level": len(segments),
            "title": leaf,
        }

    # 单段:靠数字前缀定 parent
    num_prefix = _seg_num_prefix(leaf)
    if not num_prefix:
        # 单段无数字前缀(目录/版本/封面):根节点
        return {
            "node_id": node_id,
            "parent_id": "",
            "node_type": "doc",
            "level": 0,
            "title": leaf,
        }
    parent_num = _drop_last_num_segment(num_prefix)
    if not parent_num:
        # 顶层章(如 "3 盘后数据接口规范"):parent=""(由 backfill 合成根 chapter 或作根)
        return {
            "node_id": node_id,
            "parent_id": "",
            "node_type": "chapter",
            "level": 1,
            "title": leaf,
        }
    # 单段带子级前缀(如 "2.9 执行报告消息"):parent 指向合成 chapter(用数字键)
    # 合成父节点 key 用纯数字前缀(可能无对应正文 doc,backfill 会补 structural 节点)
    return {
        "node_id": node_id,
        "parent_id": f"{prefix}{parent_num}",
        "node_type": "section",
        "level": num_prefix.count(".") + 1,
        "title": leaf,
    }