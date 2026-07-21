import { Collapse, Tag, Empty } from 'antd'
import { motion } from 'framer-motion'
import { tokens } from '../theme/tokens'
import { domainLabel } from '../domain-labels'
import type { HybridTrace } from '../types/api'

// 阶段耗时小标签（与 RagTraceTimeline 保持一致风格）
function StageBadge({ label, ms }: { label: string; ms?: number }) {
  if (ms == null) return null
  return (
    <Tag style={{ background: '#f1f5f9', border: '1px solid #cbd5e1', color: tokens.textSecondary }}>
      {label} {ms} ms
    </Tag>
  )
}

// 命中通道标签：双通道高亮绿色，仅向量 geekblue，仅 ES orange
function ChannelsTag({ channels }: { channels: ('vector' | 'es')[] }) {
  const both = channels.includes('vector') && channels.includes('es')
  if (both) return <Tag color="green">双通道</Tag>
  if (channels.includes('vector')) return <Tag color="geekblue">向量</Tag>
  if (channels.includes('es')) return <Tag color="orange">ES</Tag>
  return <Tag>未知</Tag>
}

interface Props {
  trace: HybridTrace | null
  domain?: string
}

// Hybrid（向量 + ES RRF 融合）检索链路面板：
// 两路独立召回 → RRF 融合 → 去重 → 输出；每条命中标注来自哪条通道（双通道=两路都命中，RRF 得分更高）
export default function HybridTracePanel({ trace, domain }: Props) {
  if (!trace) {
    return <Empty description="暂无链路数据" />
  }

  const st = trace.stages
  const fusedItems = trace.fused.items || []

  return (
    <div>
      <div style={{ marginBottom: 12, fontSize: 14, color: tokens.textSecondary }}>
        {domain && (
          <>
            领域：<b style={{ color: tokens.text }}>{domainLabel(domain)}</b>
            <span style={{ margin: '0 12px', color: 'rgba(34,211,238,0.25)' }}>|</span>
          </>
        )}
        层级：<b style={{ color: tokens.text }}>{trace.level}</b>
        <span style={{ margin: '0 12px', color: 'rgba(34,211,238,0.25)' }}>|</span>
        查询：<b style={{ color: tokens.text }}>{trace.query}</b>
        <span style={{ marginLeft: 16 }}>总耗时 {trace.elapsed_ms} ms</span>
      </div>

      <div style={{ marginBottom: 12, display: 'flex', flexWrap: 'wrap', gap: 6 }}>
        <span style={{ color: tokens.textSecondary, fontSize: 13, marginRight: 4 }}>阶段耗时：</span>
        <StageBadge label="向量召回" ms={st.vector_ms} />
        <StageBadge label="ES 召回" ms={st.es_ms} />
        <StageBadge label="RRF 融合" ms={st.fuse_ms} />
      </div>

      {/* 双通道召回概览 */}
      <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', marginBottom: 8, alignItems: 'stretch' }}>
        <motion.div
          initial={{ opacity: 0, x: -12 }}
          animate={{ opacity: 1, x: 0 }}
          transition={{ type: 'spring', stiffness: 200, damping: 20 }}
          style={{
            flex: '1 1 280px',
            border: '1px solid #cbd5e1',
            borderRadius: 8,
            padding: '8px 12px',
            background: 'rgba(47,107,255,0.03)',
          }}
        >
          <div style={{ fontWeight: 700, color: tokens.text, marginBottom: 6 }}>
            <Tag color="geekblue">向量</Tag> 向量语义召回
            <span style={{ marginLeft: 8, fontWeight: 400, color: tokens.textSecondary, fontSize: 13 }}>
              {trace.vector.count} 条 · top{trace.vector.top_k}
              {trace.vector.threshold != null && ` · 阈值 ${Math.round(trace.vector.threshold * 100)}%`}
            </span>
          </div>
          {trace.vector.titles.length > 0 ? (
            <Collapse
              ghost
              size="small"
              items={[
                {
                  key: 'vt',
                  label: `召回候选（${trace.vector.titles.length}）`,
                  children: (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                      {trace.vector.titles.map((t, i) => (
                        <div
                          key={i}
                          style={{
                            fontSize: 13,
                            color: tokens.textSecondary,
                            padding: '2px 8px',
                            background: '#f1f5f9',
                            border: '1px solid #EEF2F8',
                            borderRadius: 6,
                          }}
                        >
                          {t || '(无标题)'}
                        </div>
                      ))}
                    </div>
                  ),
                },
              ]}
            />
          ) : (
            <div style={{ fontSize: 13, color: tokens.textSecondary }}>无召回</div>
          )}
        </motion.div>

        {/* 双通道融合流光连接 */}
        <div style={{ display: 'flex', alignItems: 'center', flex: '0 0 28px' }}>
          <div style={{ width: 28, height: 3, borderRadius: 3, overflow: 'hidden', background: 'rgba(47,107,255,0.06)' }}>
            <div className="rag-flow-line" style={{ height: '100%', width: '100%' }} />
          </div>
        </div>

        <motion.div
          initial={{ opacity: 0, x: 12 }}
          animate={{ opacity: 1, x: 0 }}
          transition={{ type: 'spring', stiffness: 200, damping: 20, delay: 0.08 }}
          style={{
            flex: '1 1 280px',
            border: '1px solid #FFE0B2',
            borderRadius: 8,
            padding: '8px 12px',
            background: 'rgba(255,160,0,0.03)',
          }}
        >
          <div style={{ fontWeight: 700, color: tokens.text, marginBottom: 6 }}>
            <Tag color="orange">ES</Tag> ES 关键词召回
            <span style={{ marginLeft: 8, fontWeight: 400, color: tokens.textSecondary, fontSize: 13 }}>
              {trace.es.count} 条 · top{trace.es.top_k}
            </span>
          </div>
          {trace.es.titles.length > 0 ? (
            <Collapse
              ghost
              size="small"
              items={[
                {
                  key: 'et',
                  label: `召回候选（${trace.es.titles.length}）`,
                  children: (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                      {trace.es.titles.map((t, i) => (
                        <div
                          key={i}
                          style={{
                            fontSize: 13,
                            color: tokens.textSecondary,
                            padding: '2px 8px',
                            background: '#f1f5f9',
                            border: '1px solid #EEF2F8',
                            borderRadius: 6,
                          }}
                        >
                          {t || '(无标题)'}
                        </div>
                      ))}
                    </div>
                  ),
                },
              ]}
            />
          ) : (
            <div style={{ fontSize: 13, color: tokens.textSecondary }}>无召回</div>
          )}
        </motion.div>
      </div>

      {/* RRF 融合摘要 */}
      <motion.div
        initial={{ opacity: 0, y: 8 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ type: 'spring', stiffness: 200, damping: 20, delay: 0.16 }}
        className="glass-card-aurora"
        style={
          {
            marginBottom: 8,
            padding: '8px 12px',
            background: 'rgba(22,199,132,0.05)',
            border: '1px solid rgba(22,199,132,0.2)',
            borderRadius: 8,
            fontSize: 14,
            ['--accent' as never]: tokens.success,
          } as React.CSSProperties
        }
      >
        <Tag color="green">RRF</Tag>
        算法 {trace.fused.algorithm}（k={trace.fused.k}）：
        原始 <b>{trace.fused.before_dedup}</b> 条 → 去重后 <b>{trace.fused.unique_count}</b> 条 →
        最终输出 <b style={{ color: tokens.primary }}>{trace.fused.final_count}</b> 条
        <span style={{ marginLeft: 8, fontSize: 13, color: tokens.textSecondary }}>
          （双通道命中=两路都召回到，RRF 累加得分更高）
        </span>
      </motion.div>

      {/* 融合输出条目 */}
      {fusedItems.length > 0 && (
        <Collapse
          ghost
          defaultActiveKey={['fused']}
          items={[
            {
              key: 'fused',
              label: `融合输出（${fusedItems.length} 条，按 RRF 得分降序）`,
              children: (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                  {fusedItems.map((it, i) => (
                    <motion.div
                      key={it.id + i}
                      initial={{ opacity: 0, y: 8 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{ delay: i * 0.05, type: 'spring', stiffness: 220, damping: 18 }}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 8,
                        fontSize: 13,
                        padding: '6px 10px',
                        background: '#f1f5f9',
                        border: '1px solid #EEF2F8',
                        borderRadius: 6,
                      }}
                    >
                      <span style={{ color: tokens.textSecondary, width: 28 }}>#{i + 1}</span>
                      <span style={{ color: tokens.primary, fontWeight: 700, minWidth: 48 }}>
                        {it.score.toFixed(4)}
                      </span>
                      <ChannelsTag channels={it.channels} />
                      <span style={{ color: tokens.text, flex: 1 }}>{it.title || '(无标题)'}</span>
                    </motion.div>
                  ))}
                </div>
              ),
            },
          ]}
        />
      )}
    </div>
  )
}