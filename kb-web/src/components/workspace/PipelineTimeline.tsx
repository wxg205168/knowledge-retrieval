import { useEffect, useRef } from 'react'
import { Collapse, Tag } from 'antd'
import { motion } from 'framer-motion'
import { Workflow } from 'lucide-react'
import RagTraceTimeline from '../RagTraceTimeline'
import { tokens } from '../../theme/tokens'
import { domainLabel } from '../../domain-labels'
import type { RagTrace } from '../../types/api'
import type { Turn } from './types'

// 流水线阶段状态
type Status = 'pending' | 'running' | 'done' | 'skipped'

const STATUS_COLOR: Record<Status, string> = {
  pending: tokens.textMuted,
  running: tokens.primary,
  done: tokens.success,
  skipped: '#cbd5e1',
}

function StatusDot({ status }: { status: Status }) {
  const c = STATUS_COLOR[status]
  return (
    <span
      className={status === 'running' ? 'pulse-ring' : undefined}
      style={
        {
          display: 'inline-block',
          width: 10,
          height: 10,
          borderRadius: '50%',
          background: c,
          boxShadow: status === 'skipped' ? 'none' : `0 0 8px ${c}66`,
          ['--ring' as never]: `${c}66`,
        } as React.CSSProperties
      }
    />
  )
}

// 耗时小标签
function MsTag({ ms }: { ms?: number }) {
  if (ms == null) return null
  return (
    <Tag style={{ background: '#f1f5f9', border: '1px solid #cbd5e1', color: '#334155', marginLeft: 6 }}>
      {ms} ms
    </Tag>
  )
}

// 截断长文本（用于出参预览）
function trunc(s: string, n = 40): string {
  const t = s.replace(/\s+/g, ' ').trim()
  return t.length > n ? t.slice(0, n) + '…' : t
}

// 内容片段：去 Markdown 前缀、压缩空白，用于证据/候选预览
function snippet(content?: string, n = 80): string {
  const s = (content || '')
    .replace(/^#+\s*/gm, '')
    .replace(/^\s*[·•\-　、]+\s*/gm, '')
    .replace(/\s+/g, ' ')
    .trim()
  return s ? trunc(s, n) : '(无内容)'
}

// 文件名清理：去扩展名；filename 缺失或为内部 doc id 时改用内容首行片段
function cleanFileName(filename: string, content?: string): string {
  const isDocId = (s: string) => /^doc:[0-9a-f]+(:\d+)?$/i.test((s || '').trim())
  const fn = (filename || '').trim()
  if (fn && !isDocId(fn)) return fn.replace(/\.[^./\\]+$/, '')
  const s = (content || '').replace(/^#+\s*/gm, '').replace(/\s+/g, ' ').trim()
  return s ? trunc(s, 40) : '(未命名)'
}

// 条目列表：每条 标签 + 内容片段，带内滚动（条目多时不撑爆面板）
function DetailList({ items, empty = '无' }: { items: { tag: React.ReactNode; text: string }[]; empty?: string }) {
  if (items.length === 0) return <span style={{ fontSize: 13, color: tokens.textMuted }}>{empty}</span>
  return (
    <div className="scroll-area" style={{ display: 'flex', flexDirection: 'column', gap: 4, maxHeight: 144, overflowY: 'auto', paddingRight: 4 }}>
      {items.map((it, i) => (
        <div key={i} style={{ fontSize: 12, lineHeight: '18px', background: '#f1f5f9', border: '1px solid #eef2f8', borderRadius: 4, padding: '3px 6px' }}>
          <span style={{ fontWeight: 600, color: tokens.text }}>{it.tag}</span>
          <span style={{ color: tokens.textSecondary, marginLeft: 6 }} title={it.text}>{it.text}</span>
        </div>
      ))}
    </div>
  )
}

// 长文本块：完整正文置于可滚动区域（生成/直答出参的"具体内容"）
function TextBlock({ text, empty = '无' }: { text: string; empty?: string }) {
  if (!text) return <span style={{ fontSize: 13, color: tokens.textMuted }}>{empty}</span>
  return (
    <div className="scroll-area" style={{ maxHeight: 160, overflowY: 'auto', fontSize: 12, lineHeight: '18px', color: tokens.textSecondary, background: '#f1f5f9', border: '1px solid #eef2f8', borderRadius: 4, padding: '4px 6px', whiteSpace: 'pre-wrap' }}>
      {text}
    </div>
  )
}

// 入参 / 出参明细：紧凑键值行；第三元素 block=true 时改为「标签在上、值（可为列表）在下」的块布局
type IORow = [string, React.ReactNode, boolean?]
function IO({ inputs, outputs }: { inputs: IORow[]; outputs: IORow[] }) {
  if (inputs.length === 0 && outputs.length === 0) return null
  const Row = ({ k, v, block }: { k: string; v: React.ReactNode; block?: boolean }) => block ? (
    <div style={{ marginBottom: 6, minWidth: 0 }}>
      <div style={{ fontSize: 12, color: tokens.textMuted, marginBottom: 2 }}>{k}</div>
      <div style={{ fontSize: 13, color: tokens.textSecondary, minWidth: 0 }}>{v}</div>
    </div>
  ) : (
    <div style={{ display: 'flex', gap: 6, fontSize: 13, lineHeight: '20px', minWidth: 0, marginBottom: 2 }}>
      <span style={{ color: tokens.textMuted, flexShrink: 0 }}>{k}:</span>
      <span style={{ color: tokens.textSecondary, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{v}</span>
    </div>
  )
  return (
    <div style={{ marginTop: 6, padding: '6px 10px', background: '#f8fafc', border: '1px solid #eef2f8', borderRadius: 6 }}>
      {inputs.length > 0 && (
        <div style={{ marginBottom: outputs.length > 0 ? 6 : 0 }}>
          <div style={{ fontSize: 11, color: tokens.primary, fontWeight: 700, marginBottom: 2 }}>入参</div>
          {inputs.map(([k, v, b]) => <Row key={k} k={k} v={v} block={b} />)}
        </div>
      )}
      {outputs.length > 0 && (
        <div>
          <div style={{ fontSize: 11, color: tokens.emerald, fontWeight: 700, marginBottom: 2 }}>出参</div>
          {outputs.map(([k, v, b]) => <Row key={k} k={k} v={v} block={b} />)}
        </div>
      )}
    </div>
  )
}

// 阶段行：状态点 + 标题 + 元信息 + 内容
function Stage({ status, title, meta, children }: {
  status: Status
  title: string
  meta?: React.ReactNode
  children?: React.ReactNode
}) {
  return (
    <motion.div
      initial={{ opacity: 0, x: -10 }}
      animate={{ opacity: 1, x: 0 }}
      transition={{ type: 'spring', stiffness: 200, damping: 22 }}
      style={{ display: 'flex', gap: 10, paddingBottom: 14 }}
    >
      <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', paddingTop: 2 }}>
        <StatusDot status={status} />
        <div style={{ width: 2, flex: 1, background: tokens.line, marginTop: 4, minHeight: 8 }} />
      </div>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 6 }}>
          <span style={{ fontSize: 14, fontWeight: 600, color: status === 'skipped' ? tokens.textMuted : tokens.text }}>{title}</span>
          {meta}
        </div>
        {children && <div style={{ marginTop: 6 }}>{children}</div>}
      </div>
    </motion.div>
  )
}

interface Props {
  turn: Turn
  fetched: Record<string, RagTrace | null>
}

// 完整流水线时间线：从用户提问到最终结果展示，8 个阶段依次呈现。
// 每阶段展示状态 + 入参/出参明细；阶段 4（逐域检索）复用 RagTraceTimeline，逐轮实时。
export default function PipelineTimeline({ turn, fetched }: Props) {
  const reform = turn.reformulate
  const noEvidence = !!turn.no_evidence
  const isCount = !!turn.count_shortcut
  const retrievalDone = turn.citations.length > 0 || !!turn.answer || !!turn.final
  const genDone = !!turn.final
  const directStarted = turn.directStreaming || !!turn.directAnswer || !!turn.directError

  // 逐域 trace 派生：优先 liveTraces（逐轮实时），缺失则 fetched 兜底回拉
  const ids = turn.trace_ids ?? turn.trace?.trace_ids ?? []
  const live = turn.liveTraces ?? {}
  const turnTraces = ids.map((raw) => {
    const i = raw.indexOf('::')
    const domain = i > 0 ? raw.slice(0, i) : raw
    const tid = i > 0 ? raw.slice(i + 2) : ''
    const liveTrace = live[domain]
    const fb = tid ? fetched[tid] : undefined
    return { domain, trace_id: tid, trace: liveTrace ?? fb ?? null, loading: !liveTrace && fb === undefined }
  })

  // 各域最终保留数之和（阶段⑤入参计数）
  const keptTotal = turnTraces.reduce((n, t) => n + (t.trace?.final_count ?? 0), 0)

  // 阶段⑤入参：各域最后一轮的 kept_items（合并前的具体候选条目）
  const keptItems: { tag: React.ReactNode; text: string }[] = []
  turnTraces.forEach((t) => {
    const rounds = t.trace?.rounds ?? []
    const last = rounds[rounds.length - 1]
    const items = last?.kept_items ?? []
    items.forEach((it, i) => keptItems.push({
      tag: <><span style={{ color: tokens.primary }}>{domainLabel(t.domain)}</span> · {it.title || `候选${i + 1}`}</>,
      text: snippet(it.content, 80),
    }))
  })

  // 阶段⑤出参：合并去重后的证据条目（具体内容）
  const citationItems: { tag: React.ReactNode; text: string }[] = turn.citations.map((c) => ({
    tag: <><span style={{ color: tokens.emerald }}>[{c.n}]</span> {domainLabel(c.domain)} · {cleanFileName(c.filename, c.content)}</>,
    text: snippet(c.content, 80),
  }))

  // 贴底自动滚动：按实际进度跟随到内容最底。
  // 进度开始（streaming/direct 由 false→true）时恢复贴底；用户主动上滑则取消跟随，回到底部附近再恢复。
  const scrollRef = useRef<HTMLDivElement>(null)
  const stickRef = useRef<boolean>(true)
  const prevActiveRef = useRef<boolean>(false)
  const active = turn.streaming || turn.directStreaming
  const onScroll = () => {
    const el = scrollRef.current
    if (!el) return
    stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 60
  }
  useEffect(() => {
    const el = scrollRef.current
    if (!el) return
    if (active && !prevActiveRef.current) stickRef.current = true
    prevActiveRef.current = active
    if (stickRef.current) el.scrollTop = el.scrollHeight
  }, [turn, active])

  // 阶段 3 领域决策文案
  let domainDecision: React.ReactNode
  if (turn.user_selected_domains && turn.user_selected_domains.length > 0) {
    domainDecision = <span style={{ color: tokens.textSecondary }}>用户指定 <b style={{ color: tokens.text }}>{turn.user_selected_domains.length}</b> 域</span>
  } else if (turn.auto_narrow) {
    domainDecision = <span style={{ color: tokens.textSecondary }}>高置信自动收窄至 <b style={{ color: tokens.text }}>{domainLabel(turn.auto_narrow.domain)}</b></span>
  } else {
    const n = turn.effective_domains?.length ?? 0
    domainDecision = <span style={{ color: tokens.textSecondary }}>全领域检索（<b style={{ color: tokens.text }}>{n}</b> 域，低置信/跨域，检测域作加权）</span>
  }

  const rewritten = reform && reform.effective_query && reform.effective_query !== turn.query
  const rp = turn.retrieval_params
  const audit = turn.final?.audit
  const unsupported = audit?.unsupported_sentences ?? []

  return (
    <div className="h-full flex flex-col">
      {/* 标题行 */}
      <div className="flex items-center gap-2 mono text-[12px] text-cyan-700 mb-3 flex-shrink-0">
        <Workflow size={13} />
        <span className="px-1.5 py-0.5 rounded bg-cyan-400/15 border border-cyan-400/40 font-semibold">完整链路</span>
        <span className="text-slate-600 text-[11px]">
          {turn.streaming ? '逐轮检索中' : genDone || directStarted ? '已完成' : 'Agentic RAG'}
        </span>
        {turn.streaming && <span className="ml-auto inline-block w-1.5 h-1.5 rounded-full bg-cyan-500 animate-pulse" />}
      </div>

      <div ref={scrollRef} onScroll={onScroll} className="flex-1 min-h-0 overflow-y-auto pr-1 scroll-area">
        {/* 1. 提问提交 */}
        <Stage status="done" title="① 提问提交">
          <IO
            inputs={[]}
            outputs={[['原问题', <span title={turn.query}>{turn.query}</span>]]}
          />
        </Stage>

        {/* 2. 追问改写 + 领域检测 */}
        <Stage
          status={reform ? 'done' : retrievalDone || turn.streaming ? 'done' : 'running'}
          title="② 追问改写 + 领域检测"
          meta={<MsTag ms={reform?.ms} />}
        >
          {reform ? (
            <IO
              inputs={[
                ['原问题', <span title={turn.query}>{trunc(turn.query)}</span>],
                ['上文', reform.is_followup ? '最近1轮' : '无'],
              ]}
              outputs={[
                ['改写后', <span title={reform.effective_query}>{rewritten ? trunc(reform.effective_query) : '同原问题'}</span>],
                ['承接上文', reform.is_followup ? '是' : '否'],
                ['检测域', reform.detected_domain ? domainLabel(reform.detected_domain) : '拿不准/跨域'],
                ['置信度', reform.domain_confidence ?? '—'],
              ]}
            />
          ) : (
            <div style={{ fontSize: 14, color: tokens.textMuted }}>改写检测中…</div>
          )}
        </Stage>

        {/* 3. 领域决策 */}
        <Stage status={turn.effective_domains?.length ? 'done' : reform ? 'done' : 'running'} title="③ 领域决策">
          <IO
            inputs={[
              ['用户选域', (turn.user_selected_domains?.length ?? 0) > 0 ? turn.user_selected_domains!.map(domainLabel).join('，') : '—'],
              ['检测域', reform?.detected_domain ? domainLabel(reform.detected_domain) : '—'],
              ['置信度', reform?.domain_confidence ?? '—'],
            ]}
            outputs={[
              ['检索域', (turn.effective_domains ?? []).map(domainLabel).join('，') || '—'],
              ['自动收窄', turn.auto_narrow ? domainLabel(turn.auto_narrow.domain) : '否'],
              ['加权域', turn.retrieval_params?.boost_domain ? domainLabel(turn.retrieval_params.boost_domain) : '—'],
            ]}
          />
          <div style={{ fontSize: 14, marginTop: 4 }}>{domainDecision}</div>
        </Stage>

        {/* 4. 检索（逐域 Agentic RAG） */}
        <Stage
          status={retrievalDone ? 'done' : 'running'}
          title="④ 检索（逐域 Agentic RAG）"
          meta={turnTraces.length > 0 ? <Tag color="cyan" style={{ marginLeft: 6 }}>{turnTraces.length} 域</Tag> : undefined}
        >
          <IO
            inputs={[
              ['level', rp?.level ?? '—'],
              ['top_k', String(rp?.top_k ?? '—')],
              ['threshold', String(rp?.threshold ?? '—')],
              ['boost_domain', rp?.boost_domain ? domainLabel(rp.boost_domain) : '—'],
              ['域数', String(turnTraces.length)],
            ]}
            outputs={[
              ['各域保留合计', String(keptTotal)],
              ['证据数', String(turn.citations.length)],
            ]}
          />
          {turnTraces.length > 0 ? (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginTop: 8 }}>
              {turnTraces.map((t, i) => (
                <motion.div
                  key={t.domain + t.trace_id + i}
                  initial={{ opacity: 0, y: 6 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ delay: i * 0.05 }}
                  className="rounded-xl p-3 bg-slate-50/60 border border-slate-200"
                >
                  <Collapse
                    ghost
                    defaultActiveKey={turn.streaming ? [t.domain] : []}
                    items={[{
                      key: t.domain,
                      label: <span style={{ fontSize: 14, fontWeight: 600, color: tokens.text }}>{domainLabel(t.domain)}</span>,
                      children: <RagTraceTimeline trace={t.trace} loading={t.loading} domain={t.domain} />,
                    }]}
                  />
                </motion.div>
              ))}
            </div>
          ) : (
            <div style={{ fontSize: 14, color: tokens.textMuted, marginTop: 6 }}>
              {turn.streaming ? '逐轮检索链路实时构建中…' : '暂无检索链路'}
            </div>
          )}
        </Stage>

        {/* 5. 证据合并 */}
        <Stage
          status={noEvidence ? 'skipped' : turn.citations.length > 0 ? 'done' : retrievalDone ? 'running' : 'pending'}
          title="⑤ 证据合并"
        >
          <IO
            inputs={
              noEvidence
                ? [['各域候选', '无']]
                : keptItems.length > 0
                  ? [[`各域候选（${keptTotal}）`, <DetailList items={keptItems} empty="无候选条目" />, true]]
                  : [[`各域候选（${keptTotal}）`, <span style={{ color: tokens.textMuted }}>{turn.streaming ? '检索中…' : '无候选条目'}</span>]]
            }
            outputs={
              noEvidence
                ? [['结果', <span style={{ color: tokens.warning }}>未命中</span>]]
                : turn.citations.length > 0
                  ? [[`合并证据（${turn.citations.length}）`, <DetailList items={citationItems} empty="无" />, true]]
                  : [['结果', '待检索完成']]
            }
          />
        </Stage>

        {/* 6. 生成（RAG） */}
        <Stage
          status={noEvidence ? 'skipped' : genDone ? 'done' : turn.streaming ? 'running' : 'pending'}
          title="⑥ 生成（RAG）"
          meta={<MsTag ms={turn.final?.generation_ms} />}
        >
          <IO
            inputs={[['证据数(上下文)', String(turn.citations.length)]]}
            outputs={
              noEvidence
                ? [['结果', <span style={{ color: tokens.textMuted }}>跳过（无证据）</span>]]
                : turn.answer
                  ? [
                      ['答案字数', String(turn.answer.length)],
                      ['正文', <TextBlock text={turn.answer} empty="（生成中）" />, true],
                      ['耗时', turn.final?.generation_ms != null ? `${turn.final.generation_ms} ms` : '流式中'],
                    ]
                  : [['结果', turn.streaming ? '等待证据/生成中' : '待检索完成']]
            }
          />
        </Stage>

        {/* 7. 信度评估 */}
        <Stage
          status={noEvidence || isCount ? 'skipped' : turn.final ? 'done' : 'pending'}
          title="⑦ 信度评估"
        >
          <IO
            inputs={[['答案句数', String((audit?.cited_indices?.length ?? 0) + (audit?.unsupported_count ?? 0))]]}
            outputs={
              noEvidence || isCount
                ? [['结果', <span style={{ color: tokens.textMuted }}>跳过（无审计）</span>]]
                : audit
                  ? [
                      ['支持', String(audit.valid_count ?? 0)],
                      ['未支持', String(audit.unsupported_count ?? 0)],
                      ['未支持句', <DetailList items={unsupported.map((s, i) => ({ tag: `句${i + 1}`, text: s }))} empty="无" />, true],
                    ]
                  : [['结果', '待生成完成']]
            }
          />
        </Stage>

        {/* 8. 大模型直答（无检索） */}
        <Stage
          status={isCount ? 'skipped' : turn.directStreaming ? 'running' : directStarted ? 'done' : 'pending'}
          title="⑧ 大模型直答（无检索）"
          meta={<MsTag ms={turn.directMs} />}
        >
          <IO
            inputs={[['问题', <span title={turn.effective_query || turn.query}>{trunc(turn.effective_query || turn.query)}</span>]]}
            outputs={
              isCount
                ? [['结果', <span style={{ color: tokens.textMuted }}>跳过（计数类不触发）</span>]]
                : turn.directError
                  ? [['结果', <span style={{ color: tokens.danger }}>{turn.directError}</span>]]
                  : turn.directAnswer
                    ? [
                        ['答案字数', String(turn.directAnswer.length)],
                        ['正文', <TextBlock text={turn.directAnswer} empty="（生成中）" />, true],
                        ['耗时', turn.directMs != null ? `${turn.directMs} ms` : '流式中'],
                      ]
                    : [['结果', turn.directStreaming ? '生成中' : noEvidence ? '待触发（无证据后顺序直答）' : '待 RAG 完成后触发']]
            }
          />
        </Stage>
      </div>
    </div>
  )
}