import { useMemo, useEffect, useCallback } from 'react'
import ReactFlow, {
  Background,
  Controls,
  MiniMap,
  addEdge,
  useEdgesState,
  type Node,
  type Edge,
  type Connection,
  type NodeProps,
} from 'reactflow'
import 'reactflow/dist/style.css'
import { motion } from 'framer-motion'
import { X } from 'lucide-react'
import type { Session } from './types'
import { sessionQuery, lastTurn } from './types'

interface Props {
  sessions: Session[] // 已 Pin 的
  visible: boolean
  onClose: () => void
  onUnpin: (id: string) => void
}

// 自定义节点：Pin 的卡片
function PinNode({ data }: NodeProps<{ query: string; answer: string; score: number; onUnpin: () => void }>) {
  return (
    <div className="neon-glass w-60">
      <div className="neon-inner p-3">
        <div className="flex justify-between items-center mb-1.5">
          <span className="mono text-[10px] text-cyan-600">PINNED · {(data.score * 100).toFixed(0)}%</span>
          <button onClick={data.onUnpin} className="text-slate-600 hover:text-red-400">
            <X size={12} />
          </button>
        </div>
        <div className="text-xs text-slate-800 font-semibold mb-1 line-clamp-2">{data.query}</div>
        <div className="text-[11px] text-slate-600 line-clamp-3 leading-relaxed">{data.answer || '…'}</div>
      </div>
    </div>
  )
}

const nodeTypes = { pin: PinNode }

const EDGE_STYLE: React.CSSProperties = {
  stroke: '#22d3ee',
  strokeWidth: 2,
  strokeDasharray: '5 4',
  animation: 'flowMove 1.2s linear infinite',
}

export default function CanvasBoard({ sessions, visible, onClose, onUnpin }: Props) {
  const [edges, setEdges, onEdgesChange] = useEdgesState([])

  const onConnect = useCallback((c: Connection) => setEdges((eds) => addEdge({ ...c, animated: true, style: EDGE_STYLE }, eds)), [setEdges])

  const nodes: Node[] = useMemo(() => {
    return sessions.map((s, i) => ({
      id: s.id,
      type: 'pin',
      position: { x: 80 + (i % 3) * 280, y: 60 + Math.floor(i / 3) * 220 },
      data: {
        query: sessionQuery(s),
        answer: (lastTurn(s)?.answer || '').slice(0, 160),
        score: trust(s),
        onUnpin: () => onUnpin(s.id),
      },
    }))
  }, [sessions, onUnpin])

  // 自动给相邻 Pin 卡片连能量线
  useEffect(() => {
    const e: Edge[] = sessions.slice(1).map((s, i) => ({
      id: `e_${sessions[i].id}_${s.id}`,
      source: sessions[i].id,
      target: s.id,
      animated: true,
      style: EDGE_STYLE,
      arrowHeadType: 'arrowclosed',
    }))
    setEdges(e)
  }, [sessions, setEdges])

  if (!visible) return null

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      className="fixed inset-0 z-40 bg-base/95 backdrop-blur-sm"
    >
      <div className="absolute top-3 left-4 z-10 flex items-center gap-3">
        <span className="mono text-xs text-cyan-600">◈ CANVAS MODE · 拖拽节点 / 连线 / 缩放</span>
      </div>
      <button
        onClick={onClose}
        className="absolute top-3 right-4 z-10 flex items-center gap-1.5 text-xs mono text-slate-600 hover:text-cyan-600 border border-slate-200 hover:border-cyan-400/50 rounded-lg px-3 py-1.5 bg-panel/80"
      >
        <X size={14} /> EXIT CANVAS
      </button>
      {sessions.length === 0 ? (
        <div className="h-full flex items-center justify-center text-slate-600 mono text-sm">
          NO PINNED CARDS · 在回答卡点击 PIN 飞入画布
        </div>
      ) : (
        <ReactFlow
          nodes={nodes}
          edges={edges}
          onEdgesChange={onEdgesChange}
          onConnect={onConnect}
          nodeTypes={nodeTypes}
          fitView
          fitViewOptions={{ padding: 0.2 }}
          proOptions={{ hideAttribution: true }}
        >
          <Background color="#1e293b" gap={20} size={1} />
          <Controls className="!bg-panel !border-slate-200" showInteractive={false} />
          <MiniMap
            className="!bg-panel"
            nodeColor={() => '#22d3ee'}
            maskColor="rgba(8,11,16,0.7)"
          />
        </ReactFlow>
      )}
    </motion.div>
  )
}

function trust(s: Session): number {
  const f = lastTurn(s)?.final
  if (!f) return 0
  const a = f.audit
  const v = a?.valid_count ?? 0
  const u = a?.unsupported_count ?? 0
  const t = v + u
  return t <= 0 ? 0 : Math.max(0, 1 - u / t)
}