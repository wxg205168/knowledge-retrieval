import { Card, Empty, Tag, Progress, Button, Tooltip } from 'antd'
import { DeleteOutlined } from '@ant-design/icons'
import type { SimilarMatch } from '../types/api'
import { tokens } from '../theme/tokens'
import { domainLabel } from '../domain-labels'

interface Props {
  byDomain: Record<string, SimilarMatch[]>
  total: number
  onDelete?: (m: SimilarMatch) => void
  loading?: boolean
}

export default function SimilarResultList({ byDomain, total, onDelete, loading }: Props) {
  const domains = Object.keys(byDomain || {})
  if (!total) {
    return (
      <Card className="glass-card" style={{ borderRadius: 14 }}>
        <Empty description={loading ? 'AI 检测中…' : '未发现同类知识文件'} />
      </Card>
    )
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ color: tokens.textSecondary, fontSize: 15 }}>
        AI 发现：<b style={{ color: tokens.primary }}>{total}</b> 个同类知识文件
      </div>
      {domains.map((d) => (
        <Card
          key={d}
          className="glass-card"
          style={{ borderRadius: 14 }}
          headStyle={{ border: 'none', paddingBottom: 0 }}
          title={
            <span>
              <Tag color="blue">{domainLabel(d)}</Tag>
              <span style={{ color: tokens.textSecondary, fontSize: 14 }}>{d}</span>
            </span>
          }
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            {(byDomain[d] || []).map((m, idx) => (
              <div
                key={`${m.file_name}-${idx}`}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 16,
                  padding: '12px 14px',
                  borderRadius: 10,
                  background: 'rgba(47,107,255,0.04)',
                }}
              >
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontWeight: 600, color: tokens.text, marginBottom: 6 }}>📄 {m.file_name}</div>
                  <div style={{ fontSize: 14, color: tokens.textSecondary, marginBottom: 6 }}>{m.reason}</div>
                  {m.matched_content && m.matched_content.length > 0 && (
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                      {m.matched_content.slice(0, 4).map((c, i) => (
                        <Tag key={i} style={{ margin: 0, background: '#f1f5f9', border: '1px solid #cbd5e1' }}>
                          {c}
                        </Tag>
                      ))}
                    </div>
                  )}
                </div>
                <div style={{ width: 160, flexShrink: 0 }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 14, marginBottom: 2 }}>
                    <span style={{ color: tokens.textSecondary }}>相似度</span>
                    <span style={{ color: tokens.primary, fontWeight: 700 }}>
                      {(m.score * 100).toFixed(1)}%
                    </span>
                  </div>
                  <Progress
                    percent={Math.round(m.score * 100)}
                    strokeColor={{ from: tokens.primaryLight, to: tokens.primary }}
                    showInfo={false}
                    size="small"
                  />
                </div>
                {onDelete && (
                  <Tooltip title="从知识库移除该文件">
                    <Button
                      danger
                      type="default"
                      icon={<DeleteOutlined />}
                      onClick={() => onDelete(m)}
                    >
                      删除
                    </Button>
                  </Tooltip>
                )}
              </div>
            ))}
          </div>
        </Card>
      ))}
    </div>
  )
}