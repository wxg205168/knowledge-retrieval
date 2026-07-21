import { Collapse, Tag, Timeline, Spin, Empty } from 'antd'
import { motion } from 'framer-motion'
import { tokens } from '../theme/tokens'
import { domainLabel } from '../domain-labels'
import type { RagTrace, RetrievalPlan, RagTraceRound } from '../types/api'

// 规划来源 / 通道模式的标签配色
const SOURCE_COLOR: Record<string, string> = {
  rule: 'blue',
  llm: 'purple',
  cache: 'cyan',
  default: 'default',
}
const MODE_COLOR: Record<string, string> = {
  vector: 'geekblue',
  keyword: 'orange',
  hybrid: 'green',
}

function PlanTag({ p }: { p: RetrievalPlan }) {
  return (
    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
      <Tag color={MODE_COLOR[p.mode]}>{p.mode}</Tag>
      {p.vector_enable && <Tag color="geekblue">向量 top{p.vector_topk}</Tag>}
      {p.keyword_enable && <Tag color="orange">关键词 top{p.keyword_topk}</Tag>}
      <Tag color={SOURCE_COLOR[p.source] ?? 'default'}>规划来源：{p.source}</Tag>
      {typeof p.ms === 'number' && <Tag color="default">{p.ms} ms</Tag>}
      {p.reasoning && (
        <span style={{ color: '#334155', fontSize: 14 }}>{p.reasoning}</span>
      )}
    </div>
  )
}

// 阶段耗时小标签
function StageBadge({ label, ms }: { label: string; ms?: number }) {
  if (ms == null) return null
  return (
    <Tag style={{ background: '#f1f5f9', border: '1px solid #cbd5e1', color: '#334155' }}>
      {label} {ms} ms
    </Tag>
  )
}

function RoundDetail({ r }: { r: RagTraceRound }) {
  const dotColor = r.sufficient
    ? tokens.success
    : r.need_retry
      ? tokens.warning
      : tokens.primary
  const dropped = r.dropped ?? []
  const keptItems = r.kept_items ?? []
  const recallTitles = r.recall_titles ?? []
  const rewrite = r.rewrite
  // 通用折叠列表（标题+内容片段）
  const itemCollapse = (key: string, label: string, items: { title: string; content: string }[]) =>
    items.length > 0 ? (
      <Collapse
        ghost
       
        style={{ marginTop: 6 }}
        items={[
          {
            key,
            label: `${label}（${items.length}）`,
            children: (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                {items.map((d, i) => (
                  <div
                    key={i}
                    style={{
                      fontSize: 14,
                      color: '#334155',
                      background: '#f1f5f9',
                      border: '1px solid #EEF2F8',
                      borderRadius: 6,
                      padding: '6px 8px',
                    }}
                  >
                    {d.title && <div style={{ fontWeight: 600, color: '#0f172a' }}>{d.title}</div>}
                    <div style={{ whiteSpace: 'pre-wrap', opacity: 1 }}>{d.content}</div>
                  </div>
                ))}
              </div>
            ),
          },
        ]}
      />
    ) : null

  return (
    <motion.div
      initial={{ opacity: 0, x: -12 }}
      animate={{ opacity: 1, x: 0 }}
      transition={{ type: 'spring', stiffness: 200, damping: 20 }}
    >
      <div style={{ fontWeight: 700, marginBottom: 6, display: 'flex', alignItems: 'center', gap: 8 }}>
        <span
          className="pulse-ring"
          style={
            {
              display: 'inline-block',
              width: 10,
              height: 10,
              borderRadius: '50%',
              background: dotColor,
              boxShadow: `0 0 8px ${dotColor}`,
              ['--ring' as never]: `${dotColor}66`,
            } as React.CSSProperties
          }
        />
        第 {r.attempt} 轮{' '}
        {r.sufficient
          ? '✓ 评估充分，结束'
          : r.need_retry
            ? '↻ 评估不足，需改写重试'
            : '— 停止重试'}
      </div>
      <div style={{ marginBottom: 6 }}>
        <span style={{ color: '#334155', fontSize: 14, marginRight: 6 }}>
          改写后查询：
        </span>
        {r.queries.map((q, i) => (
          <Tag key={i} style={{ marginBottom: 4 }}>
            {q}
          </Tag>
        ))}
      </div>
      <div style={{ fontSize: 14, color: '#334155', marginBottom: 6 }}>
        召回{' '}
        <Tag color="geekblue" style={{ marginRight: 4 }}>向量 {r.vector_count ?? '-'}</Tag>
        <Tag color="orange" style={{ marginRight: 4 }}>关键词 {r.keyword_count ?? '-'}</Tag>
        <Tag color="green" style={{ marginRight: 4 }}>合并 {r.merged_count ?? '-'}</Tag>
        <span style={{ margin: '0 4px' }}>→ 预筛后候选</span>
        <b style={{ color: '#0f172a' }}>{r.candidates}</b>
        <span style={{ margin: '0 4px' }}>→ LLM 评估保留</span>
        <b style={{ color: '#0f172a' }}>{r.kept}</b> 条
        {dropped.length > 0 && (
          <span style={{ marginLeft: 6 }}>（剔除 {dropped.length} 条）</span>
        )}
      </div>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginBottom: 6 }}>
        <StageBadge label="召回" ms={r.stages?.retrieve_ms} />
        <StageBadge label="评估" ms={r.stages?.evaluate_ms} />
      </div>
      <PlanTag p={r.plan} />

      {/* 召回候选标题 */}
      {recallTitles.length > 0 && (
        <Collapse
          ghost
         
          style={{ marginTop: 6 }}
          items={[
            {
              key: 'recall',
              label: `召回候选（${recallTitles.length}）`,
              children: (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                  {recallTitles.map((t, i) => (
                    <div
                      key={i}
                      style={{
                        fontSize: 14,
                        color: '#334155',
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
      )}

      {/* 幸存条目（LLM 保留） */}
      {itemCollapse('kept', '保留条目', keptItems)}

      {/* 剔除条目 */}
      {itemCollapse('dropped', '剔除条目', dropped)}

      {/* 改写结果 */}
      {rewrite && (
        <div
          style={{
            marginTop: 6,
            padding: '8px 10px',
            background: rewrite.ok ? 'rgba(22,199,132,0.06)' : 'rgba(246,70,93,0.06)',
            border: `1px solid ${rewrite.ok ? 'rgba(22,199,132,0.2)' : 'rgba(246,70,93,0.2)'}`,
            borderRadius: 6,
          }}
        >
          <div style={{ fontSize: 14, fontWeight: 600, color: '#0f172a', marginBottom: 4 }}>
            改写 {rewrite.ok ? '✓ 成功' : '✗ 为空，停止重试'}
            {typeof rewrite.ms === 'number' && (
              <span style={{ marginLeft: 8, color: '#334155', fontWeight: 400 }}>
                {rewrite.ms} ms
              </span>
            )}
          </div>
          {rewrite.alts.length > 0 && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
              {rewrite.alts.map((a, i) => (
                <Tag key={i} color="green" style={{ marginBottom: 4 }}>
                  {a}
                </Tag>
              ))}
            </div>
          )}
        </div>
      )}
    </motion.div>
  )
}

interface Props {
  trace: RagTrace | null
  loading: boolean
  domain?: string
}

// Agentic RAG 检索链路面板：渲染规划历史 + 每轮（改写查询 / 分通道召回 / LLM 评估保留剔除 / 阶段耗时 / 是否充分重试）
export default function RagTraceTimeline({ trace, loading, domain }: Props) {
  if (loading) {
    return (
      <div style={{ padding: 20, textAlign: 'center' }}>
        <Spin tip="加载检索链路…" />
      </div>
    )
  }
  if (!trace) {
    return <Empty description="暂无链路数据（trace 可能已过期或未持久化）" />
  }

  const st = trace.stages
  const stageBadges = st
    ? [
        { label: '规划', ms: st.plan_ms },
        { label: '召回', ms: st.retrieve_ms },
        { label: '评估', ms: st.evaluate_ms },
        { label: '改写', ms: st.rewrite_ms },
        { label: '装配', ms: st.assemble_ms },
      ].filter((x) => x.ms != null)
    : []

  return (
    <div>
      <div style={{ marginBottom: 12, fontSize: 15, color: '#334155' }}>
        {domain && (
          <>
            领域：<b style={{ color: '#0f172a' }}>{domainLabel(domain)}</b>
            <span style={{ margin: '0 12px', color: 'rgba(148,163,184,0.6)' }}>|</span>
          </>
        )}
        原问题：<b style={{ color: '#0f172a' }}>{trace.query}</b>
        <span style={{ marginLeft: 16 }}>总耗时 {trace.elapsed_ms} ms</span>
        <span style={{ marginLeft: 12 }}>最终保留 {trace.final_count} 条</span>
        <span style={{ marginLeft: 12 }}>共 {trace.rounds.length} 轮</span>
      </div>

      {stageBadges.length > 0 && (
        <div style={{ marginBottom: 12, display: 'flex', flexWrap: 'wrap', gap: 6 }}>
          <span style={{ color: '#334155', fontSize: 14, marginRight: 4 }}>阶段耗时：</span>
          {stageBadges.map((s) => (
            <StageBadge key={s.label} label={s.label} ms={s.ms} />
          ))}
        </div>
      )}

      {/* tracking beam：阶段流光轨道 */}
      <div style={{ position: 'relative', height: 3, borderRadius: 3, overflow: 'hidden', background: 'rgba(47,107,255,0.06)', marginBottom: 14 }}>
        <div className="rag-flow-line" style={{ height: '100%', width: '100%' }} />
      </div>

      <Collapse
        ghost
        defaultActiveKey={['rounds']}
        style={{ marginTop: 4 }}
        items={[
          {
            key: 'rounds',
            label: `检索轮次（${trace.rounds.length} 轮）`,
            children: (
              <Timeline
                items={trace.rounds.map((r) => {
                  const dotColor = r.sufficient
                    ? tokens.success
                    : r.need_retry
                      ? tokens.warning
                      : tokens.primary
                  return {
                    dot: (
                      <span
                        className="pulse-ring"
                        style={
                          {
                            display: 'inline-block',
                            width: 10,
                            height: 10,
                            borderRadius: '50%',
                            background: dotColor,
                            boxShadow: `0 0 8px ${dotColor}`,
                            ['--ring' as never]: `${dotColor}66`,
                          } as React.CSSProperties
                        }
                      />
                    ),
                    children: <RoundDetail r={r} />,
                  }
                })}
              />
            ),
          },
          {
            key: 'plan',
            label: `规划历史（${trace.plan_history.length} 次规划）`,
            children: (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {trace.plan_history.map((p, i) => (
                  <div
                    key={i}
                    style={{ background: tokens.primaryBg, borderRadius: 8, padding: '8px 12px' }}
                  >
                    <div style={{ fontSize: 13, color: '#334155', marginBottom: 4 }}>
                      规划 #{i + 1}
                    </div>
                    <PlanTag p={p} />
                  </div>
                ))}
              </div>
            ),
          },
        ]}
      />
    </div>
  )
}