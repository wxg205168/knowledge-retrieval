// 知识类型自动推断（前端"预填提示"，非后端分类）。
// 后端 knowledge_type 仍必填且人工指定（不做自动探测以保分类准确，见 knowledge_add.py:53）；
// 此处仅在前端按文件名/内容预填一个建议值，用户可改，最终提交仍是显式类型。
//
// 两条信号：
//  1) 文件名关键词：全格式适用，最长命中优先；RULE 仅作兜底（命中规则类词且无更具体类型时）。
//  2) 纯文本内容结构嗅探：仅对可解码的 txt/md/csv/tsv/json 生效；docx/pdf/xlsx 等二进制前端无法抽文本，走文件名。

export type KnowledgeTypeCode = 'RULE' | 'TESTCASE' | 'API' | 'MAPPING' | 'QA'

// 文件名关键词（小写匹配）。具体类型（TESTCASE/API/MAPPING/QA）优先；RULE 兜底。
const FILENAME_KEYWORDS: { type: KnowledgeTypeCode; kws: string[] }[] = [
  { type: 'TESTCASE', kws: ['测试用例', '测试案例', '测试场景', '测试集', '用例', 'testcase', 'test_case', 'test-case'] },
  { type: 'API', kws: ['接口说明', '报文规范', '接口规范', '报文', '接口', '消息格式', 'message', 'api规范', '协议规范', '接口文档'] },
  { type: 'MAPPING', kws: ['数据字典', '表结构', '字段说明', '字段映射', '数据库设计', '数据表', '表字段', '字段清单', 'mapping'] },
  { type: 'QA', kws: ['问答对', '业务问答', '疑问解答', '常见问题', '问答', 'faq', 'qa'] },
  { type: 'RULE', kws: ['实施细则', '业务规则', '规则', '办法', '规定', '细则', '条款', '公告', '指引', '指南', '规范'] },
]

// 内容结构信号（json 键 / csv 表头 / 文本关键词命中计数，取命中最多者）。
const CONTENT_SIGNALS: { type: KnowledgeTypeCode; kws: string[] }[] = [
  { type: 'TESTCASE', kws: ['case_id', '用例编号', '测试步骤', 'step', '预期结果', 'expected', '前置条件', 'precondition', '测试用例', '用例'] },
  { type: 'API', kws: ['msg_type', 'message_type', '报文', '字段标签', 'field_tag', '接口', '消息', 'message', 'api'] },
  { type: 'MAPPING', kws: ['table_name', 'field_name', '字段名', '表名', '字段类型', 'field_type', '字段说明', '数据字典'] },
  { type: 'QA', kws: ['question', 'answer', '问题', '答案', 'faq', '问答'] },
  { type: 'RULE', kws: ['条款', '办法', '规定', '细则', '规则', '公告', '指引', '指南', '规范'] },
]

const PLAINTEXT_EXTS = ['txt', 'md', 'markdown', 'csv', 'tsv', 'json', 'jsonl']

function extOf(name: string): string {
  const i = name.lastIndexOf('.')
  return i >= 0 ? name.slice(i + 1).toLowerCase() : ''
}

/**
 * 按文件名推断知识类型：具体类型最长命中优先；无具体命中时 RULE 兜底（须命中规则类词）。
 * 返回 undefined 表示无足够信号（不强行预填，避免误导）。
 */
export function guessKnowledgeTypeByFilename(name: string): KnowledgeTypeCode | undefined {
  if (!name) return undefined
  const lower = name.toLowerCase()
  let specific: { type: KnowledgeTypeCode; len: number } | null = null
  let ruleHit = false
  for (const g of FILENAME_KEYWORDS) {
    for (const kw of g.kws) {
      if (!kw) continue
      const k = kw.toLowerCase()
      if (!lower.includes(k)) continue
      if (g.type === 'RULE') {
        ruleHit = true
      } else if (!specific || kw.length > specific.len) {
        specific = { type: g.type, len: kw.length }
      }
    }
  }
  if (specific) return specific.type
  if (ruleHit) return 'RULE'
  return undefined
}

function decodeBase64Text(b64: string): string | null {
  try {
    const bin = atob(b64)
    // 粗判可打印：替换字符占比过高则视为二进制误解码
    const txt = decodeURIComponent(escape(bin))
    return txt
  } catch {
    return null
  }
}

function countHits(text: string, kws: string[]): number {
  const lower = text.toLowerCase()
  let n = 0
  for (const kw of kws) {
    if (!kw) continue
    let idx = lower.indexOf(kw.toLowerCase())
    while (idx >= 0) { n++; idx = lower.indexOf(kw.toLowerCase(), idx + kw.length) }
  }
  return n
}

/**
 * 按内容推断（仅纯文本可解码格式）：JSON 键 / CSV 表头 / 文本关键词命中计数取最多者。
 * 二进制格式（docx/pdf/xlsx 等）返回 undefined，交由文件名推断。
 */
export function guessKnowledgeTypeByContent(name: string, base64Content?: string): KnowledgeTypeCode | undefined {
  if (!base64Content) return undefined
  const ext = extOf(name)
  if (!PLAINTEXT_EXTS.includes(ext)) return undefined
  const text = decodeBase64Text(base64Content)
  if (!text) return undefined

  // JSON：解析后取对象键集合做信号匹配
  if (ext === 'json' || ext === 'jsonl') {
    try {
      const data = JSON.parse(text)
      const arr = Array.isArray(data) ? data : [data]
      const keySet = new Set<string>()
      for (const it of arr) {
        if (it && typeof it === 'object') Object.keys(it).forEach((k) => keySet.add(k.toLowerCase()))
      }
      const keys = Array.from(keySet).join('\n')
      return pickBySignalHits(keys)
    } catch {
      // 非合法 JSON，退化为文本关键词扫描
    }
  }

  // CSV/TSV：取首行表头做信号匹配
  if (ext === 'csv' || ext === 'tsv') {
    const firstLine = text.split(/\r?\n/, 1)[0] || ''
    if (firstLine) return pickBySignalHits(firstLine)
  }

  // 通用文本（含 md/txt 及上面退化的 json）：关键词命中计数
  return pickBySignalHits(text)
}

function pickBySignalHits(text: string): KnowledgeTypeCode | undefined {
  let best: { type: KnowledgeTypeCode; hits: number } | null = null
  for (const g of CONTENT_SIGNALS) {
    const hits = countHits(text, g.kws)
    if (hits > 0 && (!best || hits > best.hits)) best = { type: g.type, hits }
  }
  // 至少 2 次命中才采信，降低单关键词误判
  return best && best.hits >= 2 ? best.type : undefined
}

/**
 * 组合推断：内容信号优先（纯文本结构更可靠），无则退回文件名。
 */
export function guessKnowledgeType(name: string, base64Content?: string): KnowledgeTypeCode | undefined {
  return guessKnowledgeTypeByContent(name, base64Content) ?? guessKnowledgeTypeByFilename(name)
}