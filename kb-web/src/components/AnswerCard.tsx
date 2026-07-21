import { Tooltip, Tag } from 'antd'
import { RobotOutlined } from '@ant-design/icons'
import type { AnswerFinal } from '../types/api'
import { tokens } from '../theme/tokens'

interface Props {
  /** 已流式拼接的回答文本（含行内 [n] 引用标记、### 标题、markdown pipe 表格） */
  text: string
  /** 是否仍在生成中 */
  streaming: boolean
  /** 生成完成后的忠实度审计 */
  final?: AnswerFinal | null
  /** 引用点击回调：跳转高亮对应证据卡 */
  onCitationClick?: (n: number) => void
  /** 检索耗时（ms） */
  retrievalMs?: number
}

const chipStyle: React.CSSProperties = {
  display: 'inline-block',
  margin: '0 2px',
  padding: '0 6px',
  borderRadius: 6,
  background: tokens.primaryBg,
  border: `1px solid ${tokens.primaryBgDeep}`,
  color: tokens.primary,
  fontWeight: 700,
  fontSize: 13,
  cursor: 'pointer',
  lineHeight: 1.5,
}

const tableStyle: React.CSSProperties = {
  borderCollapse: 'collapse',
  width: '100%',
  fontSize: 14,
  color: tokens.text,
}

const thStyle: React.CSSProperties = {
  padding: '7px 10px',
  textAlign: 'left',
  whiteSpace: 'nowrap',
  fontWeight: 700,
  color: tokens.text,
  background: 'rgba(47,107,255,0.06)',
  borderBottom: `1px solid ${tokens.primaryBgDeep}`,
}

const tdStyle: React.CSSProperties = {
  padding: '7px 10px',
  borderTop: '1px solid rgba(47,107,255,0.10)',
  verticalAlign: 'top',
  lineHeight: 1.6,
}

// pipe 表格行：首尾为 | 的单行；分隔行仅含 | :- 空白
const isPipeRow = (s: string) => /^\s*\|.*\|\s*$/.test(s)
const isPipeSep = (s: string) => /^\s*\|[\s:|-]+\|\s*$/.test(s)

// 把一行 '| a | b |' 拆成单元格；转义 \| 还原为 |
function parsePipeRow(row: string): string[] {
  let s = row.replace(/^\s*\|/, '').replace(/\|\s*$/, '')
  const cells: string[] = []
  let cur = ''
  let k = 0
  while (k < s.length) {
    if (s[k] === '\\' && s[k + 1] === '|') { cur += '|'; k += 2; continue }
    if (s[k] === '|') { cells.push(cur.trim()); cur = ''; k++; continue }
    cur += s[k]; k++
  }
  cells.push(cur.trim())
  return cells
}

/**
 * AI 回答卡：流式渲染回答文本。
 * 支持：### 标题 / markdown pipe 表格（渲染为 HTML 表）/ 段落（行内 [n] 渲染为可点 chip）；
 * 生成完成后按 audit.unsupported_sentences 给无引用句标黄下划线。
 */
export default function AnswerCard({ text, streaming, final, onCitationClick, retrievalMs }: Props) {
  const audit = final?.audit
  const unsupportedSet = new Set((audit?.unsupported_sentences || []).map((s) => s.trim()))

  // 行内解析：[n] 引用 → 可点 chip，其余为纯文本节点
  const renderInline = (s: string, keyBase: string) => {
    const nodes: React.ReactNode[] = []
    const re = /\[(\d+)\]/g
    let last = 0
    let k = 0
    let m: RegExpExecArray | null
    while ((m = re.exec(s)) !== null) {
      if (m.index > last) nodes.push(<span key={`${keyBase}-t${k}`}>{s.slice(last, m.index)}</span>)
      const n = Number(m[1])
      nodes.push(
        <Tooltip key={`${keyBase}-c${k}`} title={`点击查看证据 [${n}]`}>
          <span onClick={() => onCitationClick?.(n)} style={chipStyle}>[{n}]</span>
        </Tooltip>,
      )
      last = m.index + m[0].length
      k += 1
    }
    if (last < s.length) nodes.push(<span key={`${keyBase}-t-end`}>{s.slice(last)}</span>)
    return nodes
  }

  const renderParagraph = (para: string, keyBase: string) => {
    // 整段命中 unsupported_sentences 且不含引用 → 标黄
    const isUnsupported = unsupportedSet.has(para.trim()) && !/\[(\d+)\]/.test(para)
    return (
      <p
        key={keyBase}
        style={
          isUnsupported
            ? {
                margin: '0 0 10px',
                lineHeight: 1.75,
                background: 'rgba(245,166,35,0.08)',
                borderBottom: `2px wavy ${tokens.warning}`,
                paddingBottom: 2,
                borderRadius: 4,
              }
            : { margin: '0 0 10px', lineHeight: 1.75 }
        }
      >
        {renderInline(para, keyBase)}
        {isUnsupported && (
          <Tooltip title="该句未直接引用知识库证据，可能为模型概括/过渡语，请注意甄别">
            <span style={{ color: tokens.warning, marginLeft: 6, fontSize: 13 }}>⚠未引用</span>
          </Tooltip>
        )}
      </p>
    )
  }

  const renderCell = (cell: string, keyBase: string) => {
    // 单元格内 <br> 折行（后端把多行步骤/预期转成 <br>，这里按段渲染为块级 span 实现换行）
    const segs = (cell || '').split('<br>')
    return segs.map((seg, si) => (
      <span key={si} style={{ display: segs.length > 1 ? 'block' : 'inline' }}>
        {renderInline(seg, `${keyBase}-${si}`)}
      </span>
    ))
  }

  const renderTable = (tbl: string[], keyBase: string) => {
    const header = parsePipeRow(tbl[0])
    const body = tbl.slice(2).map(parsePipeRow)
    const colCount = header.length
    return (
      <div key={keyBase} style={{ overflowX: 'auto', margin: '0 0 12px' }}>
        <table style={tableStyle}>
          <thead>
            <tr>
              {header.map((h, ci) => (
                <th key={ci} style={thStyle}>{renderInline(h, `${keyBase}-h${ci}`)}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {body.map((row, ri) => (
              <tr key={ri} style={ri % 2 === 1 ? { background: 'rgba(47,107,255,0.03)' } : undefined}>
                {Array.from({ length: colCount }).map((_, ci) => (
                  <td key={ci} style={tdStyle}>{renderCell(row[ci] || '', `${keyBase}-c${ri}-${ci}`)}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    )
  }

  // 按行解析为块：标题 / pipe 表格 / 段落
  const lines = text.split('\n')
  const blocks: React.ReactNode[] = []
  let i = 0
  let key = 0
  while (i < lines.length) {
    const line = lines[i]
    const h = line.match(/^(#{1,6})\s+(.*)$/)
    if (h) {
      blocks.push(
        <div key={`h${key++}`} style={{ margin: '14px 0 6px', fontWeight: 700, fontSize: 16, color: tokens.text }}>
          {renderInline(h[2].trim(), `h${key}`)}
        </div>,
      )
      i++
      continue
    }
    if (isPipeRow(line) && i + 1 < lines.length && isPipeSep(lines[i + 1])) {
      const tbl: string[] = []
      while (i < lines.length && isPipeRow(lines[i])) {
        tbl.push(lines[i].trim())
        i++
      }
      blocks.push(renderTable(tbl, `tbl${key++}`))
      continue
    }
    if (line.trim() === '') {
      i++
      continue
    }
    blocks.push(renderParagraph(line.trim(), `p${key++}`))
    i++
  }

  return (
    <div
      style={{
        border: `1px solid ${tokens.primaryBgDeep}`,
        borderRadius: 12,
        padding: '16px 18px',
        background: 'rgba(47,107,255,0.04)',
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 10 }}>
        <RobotOutlined style={{ color: tokens.primary, fontSize: 18 }} />
        <span style={{ fontWeight: 700, color: tokens.text, fontSize: 16 }}>AI 回答</span>
        {streaming && (
          <span style={{ color: tokens.primary, fontSize: 13 }}>
            生成中…
            <span className="blink-dot" style={{ display: 'inline-block', marginLeft: 4 }}>▍</span>
          </span>
        )}
        {!streaming && final?.error && (
          <Tag color="red" style={{ marginLeft: 4 }}>生成异常</Tag>
        )}
      </div>

      <div style={{ fontSize: 15, color: tokens.text }}>
        {blocks.length === 0 && streaming && (
          <span style={{ color: tokens.textSecondary }}>等待回答流入…</span>
        )}
        {blocks}
        {streaming && blocks.length > 0 && (
          <span className="blink-dot" style={{ color: tokens.primary }}>▍</span>
        )}
      </div>

      {!streaming && audit && (
        <div style={{ display: 'flex', gap: 16, marginTop: 12, paddingTop: 10, borderTop: '1px solid rgba(47,107,255,0.1)', fontSize: 13, color: tokens.textSecondary, flexWrap: 'wrap' }}>
          <span>引用 {audit.cited_indices?.length ?? 0} 条</span>
          <span>忠实度：{audit.unsupported_count === 0 ? '全部句有引用' : `${audit.unsupported_count} 句未直接引用`}</span>
          {final?.generation_ms != null && <span>生成 {final.generation_ms} ms</span>}
          {retrievalMs != null && <span>检索 {retrievalMs} ms</span>}
          {audit.out_of_range_indices && audit.out_of_range_indices.length > 0 && (
            <span style={{ color: tokens.warning }}>越界引用 {audit.out_of_range_indices.length} 处</span>
          )}
        </div>
      )}

      <style>{`
        @keyframes blink-cursor { 0%,100%{opacity:1} 50%{opacity:0} }
        .blink-dot { animation: blink-cursor 1s steps(2) infinite; }
      `}</style>
    </div>
  )
}