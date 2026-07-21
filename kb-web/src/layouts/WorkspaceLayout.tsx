import { Outlet, Link } from 'react-router-dom'
import { LayoutIcon, LayoutGrid } from 'lucide-react'
import { motion } from 'framer-motion'
import IconStream from '../components/workspace/IconStream'
import TimelineRail from '../components/workspace/TimelineRail'
import { WorkspaceProvider, useWorkspace } from '../components/workspace/store'

function Shell() {
  const { sessions, activeId, setActive, removeSession, clearAll } = useWorkspace()
  return (
    <div className="flex flex-col h-full bg-base text-slate-800">
      {/* 顶栏 */}
      <header className="flex items-center justify-between px-6 h-16 border-b border-cyan-400/12 bg-panel/80 backdrop-blur-xl flex-shrink-0">
        <div className="flex items-center gap-3">
          <div
            className="w-10 h-10 rounded-xl bg-gradient-to-br from-cyan-600 to-emerald-600 flex items-center justify-center"
            style={{ boxShadow: '0 8px 22px rgba(8,145,178,0.33)' }}
          >
            <LayoutIcon size={22} className="text-slate-900" />
          </div>
          <div style={{ fontSize: 22, fontWeight: 700, lineHeight: 1 }}>
            <span className="shimmer">行业语料数字孪生工作台</span>
          </div>
        </div>
        <div className="flex items-center gap-3">
          <Link
            to="/admin"
            className="flex items-center gap-1.5 text-xs mono text-slate-600 hover:text-cyan-600 border border-slate-200 hover:border-cyan-400/50 rounded-lg px-3 py-1.5 transition-colors"
          >
            <LayoutGrid size={14} /> ADMIN
          </Link>
        </div>
      </header>

      <div className="flex flex-1 min-h-0">
        {/* 时间轴轨道（最左） */}
        <TimelineRail sessions={sessions} onSelect={setActive} />
        {/* 图标历史流 */}
        {/* relative z-30：让本列及其悬停微缩卡（z-50）绘制在右侧聊天流（z-10）之上。
            backdrop-blur-sm 会建立独立层叠上下文，把内部 z-50 困住；不给列定 z 时，
            按文档顺序后绘制的聊天区会盖住悬停卡，故需抬升整列层级。 */}
        <div className="relative z-30 w-14 border-r border-slate-200 bg-panel/40 backdrop-blur-sm flex-shrink-0">
          <IconStream
            sessions={sessions}
            activeId={activeId ?? undefined}
            onSelect={setActive}
            onRemove={removeSession}
            onClearAll={clearAll}
          />
        </div>
        {/* 工作台主体 */}
        <motion.main initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="flex-1 min-w-0 relative">
          <Outlet />
        </motion.main>
      </div>
    </div>
  )
}

export default function WorkspaceLayout() {
  return (
    <WorkspaceProvider>
      <Shell />
    </WorkspaceProvider>
  )
}