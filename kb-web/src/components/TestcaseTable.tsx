import type { TcField } from '../types/api'

/**
 * 把测试用例结构化字段渲染成横向 markdown 表格文本（字段名做列头、值做数据行）：
 *   | 场景 | 前置条件 | 步骤 | ... |
 *   | --- | --- | --- | ... |
 *   | ... | ... | ... | ... |
 * 多行单元格用 <br> 折行（pipe 表格单元格内不能含换行）；单元格内的 | 转义。
 */
export function testcaseMarkdownTable(fields: TcField[]): string {
  const esc = (s: string) => s.replace(/\|/g, '\\|').replace(/\r?\n/g, '<br>')
  const header = fields.map((f) => f.label).join(' | ')
  const sep = fields.map(() => '---').join(' | ')
  const row = fields.map((f) => esc(String(f.value || ''))).join(' | ')
  return `| ${header} |\n| ${sep} |\n| ${row} |`
}

/**
 * 测试用例表格展示：第一行为字段名（列头），第二行为该用例的具体内容。
 * 用真实 <table> 渲染，支持多行单元格、长内容自动换行与横向滚动。
 */
export function TestcaseTable({ fields }: { fields: TcField[] }) {
  if (!fields || fields.length === 0) return null
  const cellStyle: React.CSSProperties = {
    padding: '6px 10px',
    fontSize: 12,
    lineHeight: 1.6,
    whiteSpace: 'pre-wrap',
    wordBreak: 'break-word',
    verticalAlign: 'top',
    borderTop: '1px solid #e2e8f0',
  }
  return (
    <div style={{ overflowX: 'auto', marginTop: 4 }}>
      <table
        style={{
          borderCollapse: 'collapse',
          width: '100%',
          tableLayout: 'auto',
          background: 'rgba(241,245,249,0.6)',
          border: '1px solid #e2e8f0',
          borderRadius: 6,
          fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
          color: '#334155',
        }}
      >
        <thead>
          <tr>
            {fields.map((f, i) => (
              <th
                key={i}
                style={{
                  ...cellStyle,
                  fontWeight: 600,
                  color: '#0f172a',
                  background: '#f1f5f9',
                  whiteSpace: 'nowrap',
                  borderTop: 'none',
                }}
              >
                {f.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          <tr>
            {fields.map((f, i) => (
              <td key={i} style={cellStyle}>
                {String(f.value || '')}
              </td>
            ))}
          </tr>
        </tbody>
      </table>
    </div>
  )
}