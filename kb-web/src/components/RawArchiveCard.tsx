import { Card, Empty, Tag } from 'antd'
import { SafetyCertificateOutlined, DatabaseOutlined } from '@ant-design/icons'
import type { RawStoreStats } from '../types/api'
import { tokens } from '../theme/tokens'
import { domainLabel } from '../domain-labels'

interface Props {
  stats?: RawStoreStats
}

function humanSize(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let v = bytes
  let i = 0
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i += 1
  }
  return `${v.toFixed(i === 0 ? 0 : 1)} ${units[i]}`
}

export default function RawArchiveCard({ stats }: Props) {
  if (!stats || !stats.enabled) {
    return (
      <Card
        className="glass-card glass-card-aurora"
        title={
          <span>
            <SafetyCertificateOutlined style={{ color: tokens.primary, marginRight: 8 }} />
            原始文件归档
          </span>
        }
        style={{ borderRadius: 14, height: '100%' }}
        headStyle={{ border: 'none' }}
      >
        <Empty description={stats?.error ? `未启用：${stats.error}` : '归档未启用'} />
      </Card>
    )
  }

  const byDomain = stats.by_domain || []

  return (
      <Card
        className="glass-card glass-card-aurora"
        title={
          <span>
            <SafetyCertificateOutlined style={{ color: tokens.primary, marginRight: 8 }} />
            原始文件归档
            <Tag color="green" style={{ marginLeft: 8 }}>已启用</Tag>
          </span>
        }
        style={{ borderRadius: 14, height: '100%', ['--accent' as never]: tokens.success } as React.CSSProperties}
        headStyle={{ border: 'none' }}
        bodyStyle={{ height: 'calc(100% - 56px)', display: 'flex', flexDirection: 'column', position: 'relative', zIndex: 1 }}
      >
      <div
        style={{
          display: 'grid',
          gridTemplateColumns: 'repeat(3, 1fr)',
          gap: 14,
        }}
      >
        <div style={{ textAlign: 'center', padding: '10px 4px', borderRadius: 12, background: 'rgba(47,107,255,0.04)' }}>
          <div style={{ fontSize: 24, fontWeight: 700, color: tokens.text }}>{stats.total_files ?? 0}</div>
          <div style={{ color: tokens.textSecondary, fontSize: 13 }}>归档文件数</div>
        </div>
        <div style={{ textAlign: 'center', padding: '10px 4px', borderRadius: 12, background: 'rgba(47,107,255,0.04)' }}>
          <div style={{ fontSize: 24, fontWeight: 700, color: tokens.text }}>{humanSize(stats.total_bytes ?? 0)}</div>
          <div style={{ color: tokens.textSecondary, fontSize: 13 }}>归档总大小</div>
        </div>
        <div style={{ textAlign: 'center', padding: '10px 4px', borderRadius: 12, background: 'rgba(47,107,255,0.04)' }}>
          <div style={{ fontSize: 24, fontWeight: 700, color: tokens.success }}>{stats.today_new ?? 0}</div>
          <div style={{ color: tokens.textSecondary, fontSize: 13 }}>今日新增</div>
        </div>
      </div>

      {byDomain.length > 0 ? (
        <div style={{ marginTop: 56, flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0 }}>
          <div style={{ color: tokens.textSecondary, fontSize: 15, fontWeight: 600, marginBottom: 10 }}>
            <DatabaseOutlined style={{ marginRight: 6 }} />
            分域明细
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6, flex: 1, overflow: 'auto' }}>
            {byDomain.map((d) => (
              <div
                key={d.domain}
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  fontSize: 15,
                  padding: '8px 0',
                  borderBottom: '1px solid rgba(255,255,255,0.04)',
                }}
              >
                <span style={{ color: tokens.text }}>
                  {domainLabel(d.domain)} <span style={{ color: tokens.textSecondary, fontSize: 13 }}>({d.domain})</span>
                </span>
                <span style={{ color: tokens.textSecondary }}>
                  {d.file_count} 个 · {humanSize(d.total_bytes)}
                </span>
              </div>
            ))}
          </div>
        </div>
      ) : (
        <div style={{ flex: 1 }} />
      )}
    </Card>
  )
}