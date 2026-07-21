import { motion } from 'framer-motion'
import { FileInput, Boxes, Database, Sparkles } from 'lucide-react'
import { tokens } from '../theme/tokens'

// 知识处理流程：输入源 → 向量化 → 知识库 → RAG 输出
// 四节点发光链 + 流光连线 + 节点浮动与脉冲
const NODES = [
  { icon: FileInput, label: '输入源', sub: '行业语料', color: tokens.primary },
  { icon: Boxes, label: '向量化', sub: 'Embedding', color: '#5688FF' },
  { icon: Database, label: '知识库', sub: '多领域融合', color: tokens.success },
  { icon: Sparkles, label: 'RAG 输出', sub: '智能问答', color: '#9B7BFF' },
]

export default function KnowledgeFlow() {
  return (
    <div
      style={{
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'space-between',
        gap: 8,
        padding: '14px 20px',
        flexWrap: 'wrap',
      }}
    >
      {NODES.map((n, i) => {
        const Icon = n.icon
        return (
          <div key={n.label} style={{ display: 'flex', alignItems: 'center', flex: '1 1 auto', minWidth: 0 }}>
            <motion.div
              initial={{ opacity: 0, y: 14 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ delay: i * 0.12, type: 'spring', stiffness: 200, damping: 18 }}
              whileHover={{ scale: 1.06, y: -2 }}
              style={{ display: 'flex', alignItems: 'center', gap: 12, minWidth: 0 }}
            >
              <div className="float-y" style={{ animationDelay: `${i * 0.4}s` }}>
                <div
                  className="pulse-ring"
                  style={
                    {
                      width: 52,
                      height: 52,
                      borderRadius: 14,
                      background: `linear-gradient(135deg, ${n.color}, ${tokens.primaryLight})`,
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      color: '#fff',
                      boxShadow: `0 8px 22px ${n.color}40`,
                      ['--ring' as never]: `${n.color}66`,
                    } as React.CSSProperties
                  }
                >
                  <Icon size={24} strokeWidth={2.2} />
                </div>
              </div>
              <div style={{ lineHeight: 1.25 }}>
                <div style={{ fontWeight: 700, color: tokens.text, fontSize: 16 }}>{n.label}</div>
                <div style={{ color: tokens.textSecondary, fontSize: 13 }}>{n.sub}</div>
              </div>
            </motion.div>

            {i < NODES.length - 1 && (
              <div
                style={{
                  flex: '0 1 90px',
                  minWidth: 24,
                  height: 3,
                  borderRadius: 3,
                  margin: '0 8px',
                  overflow: 'hidden',
                  background: 'rgba(47,107,255,0.08)',
                }}
              >
                <div className="rag-flow-line" style={{ height: '100%', width: '100%' }} />
              </div>
            )}
          </div>
        )
      })}
    </div>
  )
}