import { useState, useRef } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { MessageSquare, Pin, X, Trash2 } from 'lucide-react'
import type { Session } from './types'
import { sessionQuery, sessionCitationCount } from './types'

interface Props {
  sessions: Session[]
  activeId?: string
  onSelect: (id: string) => void
  onRemove?: (id: string) => void
  onClearAll?: () => void
}

// 极简图标历史流：hover 展开摘要微缩卡（含删除单条）；底部"清空全部"
// 鼠标从图标斜向移向卡片右上角的删除按钮时会短暂离开图标包裹元素，
// 因此用 leave-delay 保活：离开后延迟 220ms 才收起，进入卡片即取消计时。
export default function IconStream({ sessions, activeId, onSelect, onRemove, onClearAll }: Props) {
  const [hover, setHover] = useState<string | null>(null)
  const leaveTimer = useRef<number | null>(null)
  const cancelLeave = () => {
    if (leaveTimer.current) {
      clearTimeout(leaveTimer.current)
      leaveTimer.current = null
    }
  }
  const enter = (id: string) => {
    cancelLeave()
    setHover(id)
  }
  const scheduleLeave = () => {
    cancelLeave()
    leaveTimer.current = window.setTimeout(() => setHover(null), 400)
  }
  // 仅展示最近 12 条，倒序
  const list = sessions.slice(-12).reverse()

  return (
    <div className="relative flex flex-col items-center gap-3 py-4 h-full">
      {list.length === 0 && (
        <div className="text-[11px] mono text-slate-600 writing-mode-vertical" style={{ writingMode: 'vertical-rl' }}>
          NO HISTORY
        </div>
      )}
      {list.map((s) => {
        const active = s.id === activeId
        return (
          <div
            key={s.id}
            className="relative"
            onMouseEnter={() => enter(s.id)}
            onMouseLeave={scheduleLeave}
          >
            <button
              onClick={() => onSelect(s.id)}
              className={`flex items-center justify-center rounded-xl transition-all duration-300 ${
                active
                  ? 'w-10 h-10 bg-cyan-400/20 border border-cyan-400/50 shadow-glow'
                  : 'w-9 h-9 bg-white/70 border border-slate-200 hover:border-cyan-400/40 hover:bg-white/80'
              }`}
            >
              {s.pinned ? (
                <Pin size={16} className="text-emerald-600" />
              ) : (
                <MessageSquare size={15} className={active ? 'text-cyan-600' : 'text-slate-600'} />
              )}
            </button>

            {/* 角标删除按钮：悬停时出现在图标右上角，无需移到微缩卡即可点 */}
            {onRemove && hover === s.id && (
              <button
                onClick={(e) => { e.stopPropagation(); onRemove(s.id) }}
                onMouseEnter={cancelLeave}
                onMouseLeave={scheduleLeave}
                title="删除该会话"
                className="absolute -top-1.5 -right-1.5 z-[60] w-5 h-5 rounded-full bg-white border border-rose-300 text-rose-500 hover:bg-rose-500 hover:text-white hover:border-rose-500 shadow flex items-center justify-center transition-colors"
              >
                <X size={12} />
              </button>
            )}

            {/* 悬停摘要微缩卡 */}
            <AnimatePresence>
              {hover === s.id && (
                <motion.div
                  initial={{ opacity: 0, x: -8, scale: 0.96 }}
                  animate={{ opacity: 1, x: 0, scale: 1 }}
                  exit={{ opacity: 0, x: -8, scale: 0.96 }}
                  transition={{ type: 'spring', stiffness: 300, damping: 24 }}
                  className="absolute left-full top-1/2 -translate-y-1/2 z-50 w-60 neon-glass"
                  onMouseEnter={cancelLeave}
                  onMouseLeave={scheduleLeave}
                >
                  <div className="neon-inner p-3">
                    <div className="flex items-center justify-between mb-1">
                      <div className="mono text-[10px] text-cyan-600">
                        {new Date(s.ts).toLocaleString('zh-CN')}
                      </div>
                      {onRemove && (
                        <button
                          onClick={(e) => { e.stopPropagation(); onRemove(s.id) }}
                          className="text-slate-600 hover:text-rose-400 transition-colors"
                          title="删除该会话"
                        >
                          <X size={13} />
                        </button>
                      )}
                    </div>
                    <div className="text-xs text-slate-800 line-clamp-2 leading-relaxed">{sessionQuery(s) || '新会话'}</div>
                    {sessionCitationCount(s) > 0 && (
                      <div className="mono text-[10px] text-emerald-600 mt-1.5">REF {sessionCitationCount(s)}</div>
                    )}
                  </div>
                </motion.div>
              )}
            </AnimatePresence>

            {active && (
              <motion.div
                layoutId="iconStreamActive"
                className="absolute -left-1.5 top-1/2 -translate-y-1/2 w-1 h-6 rounded-full bg-cyan-400 shadow-glow"
              />
            )}
          </div>
        )
      })}

      {/* 清空全部历史（至少 1 条且未全部在可视列表时也显示） */}
      {onClearAll && sessions.length > 0 && (
        <button
          onClick={() => {
            if (window.confirm(`确定清空全部 ${sessions.length} 条历史会话？此操作不可撤销。`)) onClearAll()
          }}
          className="mt-auto mb-1 flex items-center justify-center w-9 h-9 rounded-xl bg-slate-50/80 border border-slate-200 text-slate-600 hover:text-rose-400 hover:border-rose-400/40 transition-colors"
          title="清空全部历史会话"
        >
          <Trash2 size={15} />
        </button>
      )}
    </div>
  )
}