import { Card } from 'antd'
import { motion } from 'framer-motion'
import {
  CopyOutlined,
  WarningOutlined,
  ClockCircleOutlined,
  LoadingOutlined,
} from '@ant-design/icons'
import type { StatsData } from '../types/api'
import { tokens } from '../theme/tokens'

interface Props {
  stats: StatsData | null
}

export default function GovernancePanel({ stats }: Props) {
  const gov = stats?.governance

  const items = [
    { icon: <CopyOutlined />, label: '同名重复文件', value: gov?.duplicate_count ?? 0, color: tokens.warning },
    { icon: <WarningOutlined />, label: '异常文件', value: gov?.anomaly_count ?? 0, color: tokens.danger },
    { icon: <ClockCircleOutlined />, label: '排队文件', value: gov?.queued_files ?? 0, color: tokens.primaryLight },
    { icon: <LoadingOutlined />, label: '处理中', value: gov?.processing_files ?? 0, color: tokens.primary },
  ]

  return (
    <Card
      className="glass-card glass-card-aurora"
      title="AI 知识治理"
      style={{ borderRadius: 14, height: '100%', ['--accent' as never]: tokens.warning } as React.CSSProperties}
      headStyle={{ border: 'none' }}
      bodyStyle={{ height: 'calc(100% - 56px)', display: 'flex', flexDirection: 'column', position: 'relative', zIndex: 1 }}
    >
      <div
        style={{
          display: 'grid',
          gridTemplateColumns: 'repeat(2, 1fr)',
          gridTemplateRows: 'repeat(2, 1fr)',
          gap: 14,
          flex: 1,
          placeItems: 'stretch',
        }}
      >
        {items.map((it, i) => (
          <motion.div
            key={it.label}
            initial={{ opacity: 0, scale: 0.85 }}
            animate={{ opacity: 1, scale: 1 }}
            transition={{ delay: i * 0.08, type: 'spring', stiffness: 220, damping: 16 }}
            whileHover={{ y: -4, scale: 1.03 }}
            className={it.label === '处理中' ? 'pulse-ring' : undefined}
            style={
              {
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                justifyContent: 'center',
                padding: '12px 8px',
                borderRadius: 12,
                background: 'rgba(47,107,255,0.04)',
                textAlign: 'center',
                ['--ring' as never]: `${it.color}66`,
              } as React.CSSProperties
            }
          >
            <div style={{ color: it.color, fontSize: 26, marginBottom: 8 }}>{it.icon}</div>
            <div style={{ fontSize: 26, fontWeight: 700, color: tokens.text, lineHeight: '32px' }}>{it.value}</div>
            <div style={{ color: tokens.textSecondary, fontSize: 14 }}>{it.label}</div>
          </motion.div>
        ))}
      </div>
    </Card>
  )
}