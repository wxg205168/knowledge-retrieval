import { Card } from 'antd'
import { motion } from 'framer-motion'
import type { ReactNode } from 'react'
import { tokens } from '../theme/tokens'
import NumberTicker from './NumberTicker'

interface Props {
  icon: ReactNode
  label: string
  value: string | number
  suffix?: string
  sub?: ReactNode
  accent?: string
}

export default function StatCard({ icon, label, value, suffix, sub, accent }: Props) {
  const color = accent || tokens.primary
  const numeric = typeof value === 'number'
  return (
    <motion.div
      whileHover={{ y: -6, scale: 1.02 }}
      transition={{ type: 'spring', stiffness: 300, damping: 18 }}
      style={{ height: '100%' }}
    >
      <Card
        className="glass-card glass-card-aurora"
        style={{ borderRadius: 14, height: '100%', ['--accent' as never]: color } as React.CSSProperties}
        bodyStyle={{ padding: 20, position: 'relative', zIndex: 1 }}
      >
        <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between' }}>
          <div>
            <div style={{ color: tokens.textSecondary, fontSize: 15, marginBottom: 8 }}>{label}</div>
            <div style={{ fontSize: 32, fontWeight: 800, color: tokens.text, lineHeight: 1.1 }}>
              {numeric ? <NumberTicker value={value as number} /> : (value as string)}
              {suffix && <span style={{ fontSize: 16, color: tokens.textSecondary, marginLeft: 4 }}>{suffix}</span>}
            </div>
            {sub && (
              <div
                className="pulse-ring"
                style={
                  {
                    marginTop: 10,
                    fontSize: 14,
                    color: tokens.textSecondary,
                    display: 'inline-block',
                    borderRadius: 12,
                    ['--ring' as never]: `${tokens.success}55`,
                  } as React.CSSProperties
                }
              >
                {sub}
              </div>
            )}
          </div>
          <motion.div
            initial={{ rotate: -8, opacity: 0.6 }}
            animate={{ rotate: 0, opacity: 1 }}
            transition={{ type: 'spring', stiffness: 200, damping: 12 }}
            style={{
              width: 48,
              height: 48,
              borderRadius: 12,
              background: `linear-gradient(135deg, ${color}, ${tokens.primaryLight})`,
              color: '#fff',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              fontSize: 24,
              boxShadow: `0 8px 20px ${color}33`,
            }}
          >
            {icon}
          </motion.div>
        </div>
      </Card>
    </motion.div>
  )
}