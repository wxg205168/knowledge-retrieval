import { useRef, useState } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { sessionQuery, type Session } from './types'

interface Props {
  sessions: Session[]
  onSelect?: (id: string) => void
}

// 左边缘 2px 暗光时间轴：hover 激活，滚轮驱动发光刻度起伏 + 弹出历史微缩卡
export default function TimelineRail({ sessions, onSelect }: Props) {
  const [active, setActive] = useState(false)
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)
  const railRef = useRef<HTMLDivElement>(null)

  const list = sessions.slice(-20).reverse()
  // 刻度位置（0~1）
  const tickPos = (i: number) => (list.length <= 1 ? 0.5 : i / (list.length - 1))

  const onWheel = (e: React.WheelEvent) => {
    // 滚轮驱动 hover 刻度起伏（视觉反馈）
    if (hoverIdx == null) return
    const dir = e.deltaY > 0 ? 1 : -1
    setHoverIdx((cur) => Math.max(0, Math.min(list.length - 1, (cur ?? 0) + dir)))
  }

  return (
    <div
      ref={railRef}
      className="relative w-6 h-full flex-shrink-0"
      onMouseEnter={() => setActive(true)}
      onMouseLeave={() => { setActive(false); setHoverIdx(null) }}
      onWheel={onWheel}
    >
      {/* 主暗光线 */}
      <div className="absolute left-1/2 -translate-x-1/2 top-0 bottom-0 w-[2px] bg-white/80" />
      {/* 发光刻度 */}
      {list.map((s, i) => {
        const top = `${tickPos(i) * 100}%`
        const isHover = hoverIdx === i
        return (
          <div
            key={s.id}
            className="absolute left-1/2 -translate-x-1/2"
            style={{ top, transform: 'translate(-50%, -50%)' }}
            onMouseEnter={() => setHoverIdx(i)}
          >
            <div
              className={`rounded-full transition-all duration-300 ${
                active
                  ? isHover
                    ? 'w-2.5 h-2.5 bg-cyan-400 shadow-glow'
                    : 'w-1.5 h-1.5 bg-cyan-400/60'
                  : 'w-1 h-1 bg-slate-300'
              }`}
            />
          </div>
        )
      })}

      {/* 历史微缩卡弹出 */}
      <AnimatePresence>
        {active && hoverIdx != null && list[hoverIdx] && (
          <motion.div
            initial={{ opacity: 0, x: -10 }}
            animate={{ opacity: 1, x: 0 }}
            exit={{ opacity: 0, x: -10 }}
            transition={{ type: 'spring', stiffness: 300, damping: 26 }}
            className="absolute left-7 z-50 w-56 neon-glass"
            style={{ top: `${tickPos(hoverIdx) * 100}%`, transform: 'translateY(-50%)' }}
          >
            <div
              className="neon-inner p-3 cursor-pointer"
              onClick={() => onSelect?.(list[hoverIdx].id)}
            >
              <div className="mono text-[10px] text-cyan-600 mb-1">
                {new Date(list[hoverIdx].ts).toLocaleString('zh-CN')}
              </div>
              <div className="text-xs text-slate-800 line-clamp-3 leading-relaxed">
                {sessionQuery(list[hoverIdx]) || '新会话'}
              </div>
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
}