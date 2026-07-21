import { useState } from 'react'
import { Select } from 'antd'
import { motion } from 'framer-motion'
import { Search, Sparkles, CornerDownLeft, Plus } from 'lucide-react'
import { domainLabel } from '../../domain-labels'

interface Props {
  isChatting: boolean
  value: string
  onChange: (v: string) => void
  onSubmit: () => void
  loading: boolean
  domains: string[]
  // 选中的领域；空 = 跨领域全搜
  selectedDomains: string[]
  onSelectedDomainsChange: (v: string[]) => void
  // 新建会话（仅对话态显示，置于输入框内右侧，避免侵入右翼 3D 看板区域）
  onNewSession?: () => void
  // 右侧 3D 看板是否展开：展开时文本流占 1/2，输入框收窄与之对齐；收起时文本流铺满，输入框同宽
  twinOpen?: boolean
}

/**
 * 液体过渡输入框：
 * - 未对话（Spotlight 模式）：屏幕约 1/3 处居中大输入框 + 提示语
 * - 对话中：底部贴边，宽度收窄为左侧文本流腾出空间
 * 用 framer-motion layoutId 实现像素级丝滑过渡
 */
export default function SpotlightInput({
  isChatting,
  value,
  onChange,
  onSubmit,
  loading,
  domains,
  selectedDomains,
  onSelectedDomainsChange,
  onNewSession,
  twinOpen,
}: Props) {
  const [focused, setFocused] = useState(false)
  return (
    <motion.div
      layout
      layoutId="searchBar"
      transition={{ type: 'spring', stiffness: 120, damping: 20 }}
      className={isChatting
        ? `fixed bottom-5 left-[6.5rem] z-30 ${twinOpen ? 'w-[calc(50%-5.5rem)]' : 'w-[calc(100%-8rem)]'}`
        : 'fixed top-[26%] left-1/2 -translate-x-1/2 w-[720px] max-w-[94vw] z-30'
      }
    >
      <motion.div
        layout="position"
        className="neon-glass"
        animate={{ boxShadow: focused ? '0 0 40px rgba(8,145,178,0.22)' : '0 8px 30px rgba(15,23,42,0.08)' }}
        transition={{ duration: 0.4 }}
      >
        <div className="neon-inner flex items-center gap-3 px-5 py-2">
          {isChatting ? <Sparkles size={22} className="text-cyan-600 flex-shrink-0" /> : <Search size={24} className="text-cyan-600 flex-shrink-0" />}
          {/* 领域选择器：默认空=跨领域全搜；可勾选具体领域收窄 */}
          <Select
            size="large"
            mode="multiple"
            maxTagCount="responsive"
            placeholder="全部领域"
            value={selectedDomains}
            onChange={onSelectedDomainsChange}
            style={{ minWidth: 140, maxWidth: 240, flexShrink: 0 }}
            popupMatchSelectWidth={false}
            options={domains.map((d) => ({ value: d, label: domainLabel(d) }))}
            suffixIcon={<span className="mono text-[11px] text-cyan-600/70">{selectedDomains.length > 0 ? `${selectedDomains.length} 域` : '全域'}</span>}
          />
          <input
            type="text"
            value={value}
            onChange={(e) => onChange(e.target.value)}
            onFocus={() => setFocused(true)}
            onBlur={() => setFocused(false)}
            onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); onSubmit() } }}
            placeholder={isChatting ? '继续追问，或拖拽语料文件…' : '输入行业问题，开启数字孪生探索…'}
            className="flex-1 min-w-0 h-10 px-3 bg-white border border-[rgba(148,163,184,0.25)] rounded-[10px] outline-none text-slate-900 text-lg placeholder:text-base placeholder:text-[rgba(0,0,0,0.25)] focus:border-cyan-600 tracking-wide transition-colors"
          />
          {/* 新建会话：仅对话态、置于输入框内右侧，与输入框同高，不侵入右翼 3D 看板 */}
          {isChatting && onNewSession && (
            <button
              onClick={onNewSession}
              title="新建会话"
              className="flex items-center gap-1.5 h-10 px-3 rounded-[10px] border border-cyan-400/40 bg-cyan-400/10 hover:bg-cyan-400/20 active:scale-95 transition-all flex-shrink-0"
            >
              <Plus size={16} className="text-cyan-600" />
              <span className="mono text-xs text-cyan-700">新建会话</span>
            </button>
          )}
          {loading ? (
            <span className="mono text-sm text-cyan-600 animate-pulse flex-shrink-0">思考中…</span>
          ) : (
            <kbd className="mono text-sm text-slate-700 border border-slate-300 rounded px-2.5 py-1.5 flex items-center gap-1 flex-shrink-0 bg-slate-50">
              <CornerDownLeft size={14} /> 回车
            </kbd>
          )}
        </div>
      </motion.div>

      {/* Spotlight 模式提示 */}
      {!isChatting && (
        <motion.div
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ delay: 0.2 }}
          className="mt-6 text-center"
        >
          <div className="text-slate-600 text-sm tracking-wide">
            AI 驱动 · 多领域知识融合 · 可信度可溯
          </div>
          <div className="mono text-[11px] text-slate-600 mt-2">
            {domains.length > 0
              ? `${selectedDomains.length > 0 ? selectedDomains.length + '/' + domains.length + ' 域选定 · ' : ''}${domains.length} DOMAINS READY · VECTOR + ES + LLM AUDIT`
              : 'LOADING DOMAINS…'}
          </div>
        </motion.div>
      )}
    </motion.div>
  )
}