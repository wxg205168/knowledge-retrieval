import { useEffect, useState } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { BarChart3, MessageSquarePlus, Pin, Search } from 'lucide-react'

export interface RadialAction {
  key: string
  label: string
  icon: React.ElementType
  color: string
}

interface Props {
  // 显示位置（屏幕坐标）；null 则隐藏
  position: { x: number; y: number; text: string } | null
  actions?: RadialAction[]
  onAction: (key: string, text: string) => void
  onClose: () => void
}

const DEFAULT_ACTIONS: RadialAction[] = [
  { key: 'reask', label: '再问一句', icon: MessageSquarePlus, color: '#0891b2' },
  { key: 'chart', label: '生成对比图表', icon: BarChart3, color: '#059669' },
  { key: 'search', label: '检索该词', icon: Search, color: '#7c3aed' },
  { key: 'pin', label: '收藏到画布', icon: Pin, color: '#d97706' },
]

/**
 * 选中文本时原位淡入的环形悬浮菜单（全息操作盘）。
 * 调用方在 onMouseUp 时通过 window.getSelection() 取选区坐标与文本，传 position。
 */
export default function RadialMenu({ position, actions = DEFAULT_ACTIONS, onAction, onClose }: Props) {
  const [hover, setHover] = useState<string | null>(null)

  useEffect(() => {
    if (!position) return
    const onDown = () => onClose()
    window.addEventListener('mousedown', onDown)
    return () => window.removeEventListener('mousedown', onDown)
  }, [position, onClose])

  const radius = 56
  const n = actions.length
  const angle = (i: number) => (i / n) * Math.PI * 2 - Math.PI / 2

  return (
    <AnimatePresence>
      {position && (
        <motion.div
          className="fixed z-[100] pointer-events-none"
          style={{ left: position.x, top: position.y }}
          initial={{ opacity: 0, scale: 0.4 }}
          animate={{ opacity: 1, scale: 1 }}
          exit={{ opacity: 0, scale: 0.4 }}
          transition={{ type: 'spring', stiffness: 320, damping: 22 }}
        >
          {/* 中心点 */}
          <motion.div
            className="absolute -translate-x-1/2 -translate-y-1/2 w-3 h-3 rounded-full bg-cyan-400 shadow-glow pointer-events-none"
          />
          {/* 环形按钮 */}
          {actions.map((a, i) => {
            const x = Math.cos(angle(i)) * radius
            const y = Math.sin(angle(i)) * radius
            const Icon = a.icon
            const isHover = hover === a.key
            return (
              <motion.button
                key={a.key}
                className="absolute -translate-x-1/2 -translate-y-1/2 pointer-events-auto flex flex-col items-center gap-1 group"
                style={{ left: x, top: y }}
                onMouseEnter={() => setHover(a.key)}
                onMouseLeave={() => setHover(null)}
                onClick={(e) => { e.stopPropagation(); onAction(a.key, position.text); onClose() }}
                animate={{ scale: isHover ? 1.12 : 1 }}
                transition={{ type: 'spring', stiffness: 400, damping: 18 }}
              >
                <span
                  className="flex items-center justify-center w-9 h-9 rounded-full border backdrop-blur-md"
                  style={{
                    background: isHover ? `${a.color}26` : 'rgba(255,255,255,0.85)',
                    borderColor: isHover ? a.color : 'rgba(148,163,184,0.25)',
                    boxShadow: isHover ? `0 0 18px ${a.color}66` : 'none',
                  }}
                >
                  <Icon size={15} className={isHover ? '' : 'text-slate-700'} />
                  <span className="sr-only">{a.label}</span>
                </span>
                <AnimatePresence>
                  {isHover && (
                    <motion.span
                      initial={{ opacity: 0, y: 4 }}
                      animate={{ opacity: 1, y: 0 }}
                      exit={{ opacity: 0, y: 4 }}
                      className="mono text-[10px] whitespace-nowrap mt-0.5"
                      style={{ color: a.color }}
                    >
                      {a.label}
                    </motion.span>
                  )}
                </AnimatePresence>
              </motion.button>
            )
          })}
        </motion.div>
      )}
    </AnimatePresence>
  )
}