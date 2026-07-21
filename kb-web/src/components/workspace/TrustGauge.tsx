import { useState } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import type { Turn } from './types'
import TrustRadar from './TrustRadar'

interface Props {
  turn: Turn
}

// 环形信度仪表盘：点击水波纹扩散出雷达面板
export default function TrustGauge({ turn }: Props) {
  const [open, setOpen] = useState(false)
  const score = trust(turn)
  const pct = Math.round(score * 100)
  const r = 26
  const c = 2 * Math.PI * r
  const offset = c * (1 - score)
  const color = pct >= 80 ? '#059669' : pct >= 50 ? '#0891b2' : '#d97706'

  return (
    <div className="relative">
      <button onClick={() => setOpen((v) => !v)} className="relative w-16 h-16 flex items-center justify-center group">
        <svg width="64" height="64" className="-rotate-90">
          <circle cx="32" cy="32" r={r} fill="none" stroke="rgba(148,163,184,0.15)" strokeWidth="4" />
          <motion.circle
            cx="32"
            cy="32"
            r={r}
            fill="none"
            stroke={color}
            strokeWidth="4"
            strokeLinecap="round"
            strokeDasharray={c}
            initial={{ strokeDashoffset: c }}
            animate={{ strokeDashoffset: offset }}
            transition={{ duration: 1, ease: 'easeOut' }}
            style={{ filter: `drop-shadow(0 0 6px ${color}aa)` }}
          />
        </svg>
        <div className="absolute flex flex-col items-center">
          <span className="mono text-[13px] font-bold" style={{ color }}>{pct}</span>
          <span className="mono text-[8px] text-slate-600 -mt-0.5">TRUST</span>
        </div>
        {/* 水波纹扩散触发层 */}
        {open && (
          <>
            <span className="absolute inset-0 rounded-full animate-ripple" style={{ border: `2px solid ${color}` }} />
            <span className="absolute inset-0 rounded-full animate-ripple" style={{ border: `1px solid ${color}`, animationDelay: '0.3s' }} />
          </>
        )}
      </button>

      <AnimatePresence>
        {open && (
          <motion.div
            initial={{ opacity: 0, scale: 0.85, transformOrigin: 'right bottom' }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.85 }}
            transition={{ type: 'spring', stiffness: 260, damping: 22 }}
            className="absolute bottom-16 right-0 w-72 h-52 neon-glass z-50"
          >
            <div className="neon-inner p-3 h-full flex flex-col">
              <div className="mono text-[10px] text-cyan-600 mb-1">AUTHORITY RADAR</div>
              <div className="flex-1 min-h-0">
                <TrustRadar turn={turn} />
              </div>
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
}

function trust(t: Turn): number {
  if (!t.final) return 0
  const a = t.final.audit
  const v = a?.valid_count ?? 0
  const u = a?.unsupported_count ?? 0
  const tot = v + u
  return tot <= 0 ? 0 : Math.max(0, 1 - u / tot)
}