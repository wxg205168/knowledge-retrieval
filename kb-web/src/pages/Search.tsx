import { useEffect, useRef, useState } from 'react'
import {
  Card,
  Input,
  Radio,
  Select,
  Button,
  Switch,
  Empty,
  Spin,
  Tag,
  Progress,
  Tooltip,
  message,
} from 'antd'
import { motion } from 'framer-motion'
import { SearchOutlined, DeleteOutlined, ClearOutlined } from '@ant-design/icons'
import { listDomains, listDomainFiles } from '../api/domains'
import { search as searchApi } from '../api/search'
import { fetchRagTrace } from '../api/rag'
import { askAnswer, fetchAnswerStream, fetchAnswerTrace } from '../api/answer'
import { deleteKnowledge } from '../api/ingest'
import type {
  SearchItem,
  DomainFile,
  DomainMeta,
  AgenticSearchResponse,
  RagTrace,
  HybridTrace,
  DirectSearchResponse,
  AnswerCitation,
  AnswerFinal,
  AnswerTrace,
  TcField,
} from '../types/api'
import DeleteConfirmModal from '../components/DeleteConfirmModal'
import { TestcaseTable } from '../components/TestcaseTable'
import RagTraceTimeline from '../components/RagTraceTimeline'
import HybridTracePanel from '../components/HybridTracePanel'
import AnswerCard from '../components/AnswerCard'
import { tokens } from '../theme/tokens'
import { domainLabel } from '../domain-labels'

  type Mode = 'filename' | 'content' | 'hybrid' | 'agentic' | 'answer'

// 机构/交易所简称 → 全称，用于文件名检索时的别名展开（如"上交所规则"匹配"上海证券交易所交易规则"）
const NAME_ALIASES: Record<string, string> = {
  上交所: '上海证券交易所',
  深交所: '深圳证券交易所',
  中金所: '中国金融期货交易所',
  上期所: '上海期货交易所',
  大商所: '大连商品交易所',
  郑商所: '郑州商品交易所',
  上能源: '上海能源中心',
  证监会: '中国证券监督管理委员会',
  证券业协会: '中国证券业协会',
  基金业协会: '中国证券投资基金业协会',
}

/** 文件名匹配：支持子串命中、简称别名展开、别名+剩余关键词同时命中 */
function filenameMatch(query: string, fileName: string): boolean {
  const q = query.trim().toLowerCase()
  if (!q) return true
  const fn = (fileName || '').toLowerCase().replace(/\.[a-z0-9]+$/, '')
  if (!fn) return false
  if (fn.includes(q)) return true
  for (const [alias, full] of Object.entries(NAME_ALIASES)) {
    const a = alias.toLowerCase()
    if (q.includes(a)) {
      const fullL = full.toLowerCase()
      // 用全称替换简称后整串命中
      if (fn.includes(q.replace(a, fullL))) return true
      // 全称命中 + 剩余关键词命中
      const remainder = q.replace(a, '').trim()
      if (fn.includes(fullL) && (!remainder || fn.includes(remainder))) return true
    }
  }
  return false
}

interface FileGroup {
  domain: string
  file_name: string
  items: SearchItem[]
  best: number
}

// 测试用例结构化字段表：source_type=TESTCASE 且带 tc_fields 时按 markdown pipe 表格展示，
// 否则回退到原始 content 明文（其他知识类型与旧记录不受影响）。
function isTcFields(v: unknown): v is TcField[] {
  return Array.isArray(v) && v.length > 0 && v.every((x) => x && typeof (x as TcField).label === 'string' && typeof (x as TcField).value === 'string')
}

function ItemContent({ it }: { it: SearchItem }) {
  const st = String(it.metadata?.source_type || '')
  if (st === 'TESTCASE' && isTcFields(it.metadata?.tc_fields)) {
    return <TestcaseTable fields={it.metadata.tc_fields as TcField[]} />
  }
  return <>{it.content}</>
}

interface DomainFileWithDomain extends DomainFile {
  domain: string
}

export default function SearchPage() {
  const [mode, setMode] = useState<Mode>('agentic')
  const [query, setQuery] = useState('')
  const [domain, setDomain] = useState<string>()
  const [domains, setDomains] = useState<DomainMeta[]>([])

  const [crossDomain, setCrossDomain] = useState(false)
  const [level, setLevel] = useState<'chunk' | 'segment' | 'qa'>('segment')
  const [modeSearch, setModeSearch] = useState<'direct' | 'small_to_big'>('direct')
  const [topK, setTopK] = useState(10)
  const [threshold, setThreshold] = useState(0.6)

  const [loading, setLoading] = useState(false)
  const [results, setResults] = useState<SearchItem[]>([])
  const [elapsed, setElapsed] = useState<number>()
  const [traceId, setTraceId] = useState('')
  // Agentic RAG 链路：按领域收集 trace_id，逐个拉取结构化 trace 回放检索过程
  const [traces, setTraces] = useState<{ domain: string; trace_id: string; trace: RagTrace | null; loading: boolean }[]>([])
  // Hybrid（向量+ES RRF）链路：trace 内联随响应返回，无需回拉
  const [hybridTraces, setHybridTraces] = useState<{ domain: string; trace: HybridTrace }[]>([])
  const [delTarget, setDelTarget] = useState<{ domain: string; file_name: string } | null>(null)
  const [deleting, setDeleting] = useState(false)

  // 智能问答（answer 模式）：流式回答 + 引用联动
  const [answerText, setAnswerText] = useState('')
  const [answerCitations, setAnswerCitations] = useState<AnswerCitation[]>([])
  const [answerStreaming, setAnswerStreaming] = useState(false)
  const [answerFinal, setAnswerFinal] = useState<AnswerFinal | null>(null)
  const [answerRetrievalMs, setAnswerRetrievalMs] = useState<number>()
  // 智能问答合并 trace（各域 trace_ids + generation 段），生成完成后取回
  const [answerTrace, setAnswerTrace] = useState<AnswerTrace | null>(null)
  // 证据卡 ref：引用号 → DOM，供点击 [n] 跳转高亮
  const evidenceRefs = useRef<Record<number, HTMLDivElement | null>>({})
  const [highlightN, setHighlightN] = useState<number | null>(null)

  useEffect(() => {
    listDomains().then(setDomains).catch(() => {})
  }, [])

  const doSearch = async () => {
    if (!query.trim() && mode !== 'filename') {
      message.warning('请输入搜索内容')
      return
    }
    const targetDomains = crossDomain ? domains.map((m) => m.code) : domain ? [domain] : []
    if (!targetDomains.length) {
      message.warning(crossDomain ? '暂无可检索的领域' : '请选择领域或开启跨领域检索')
      return
    }
    setLoading(true)
    setResults([])
    setTraceId('')
    setTraces([])
    setHybridTraces([])
    // 重置智能问答状态
    setAnswerText('')
    setAnswerCitations([])
    setAnswerStreaming(false)
    setAnswerFinal(null)
    setAnswerRetrievalMs(undefined)
    setAnswerTrace(null)
    setHighlightN(null)
    try {
      // ---- 智能问答：Agentic RAG 检索 → 流式生成带引用回答 ----
      if (mode === 'answer') {
        const start = await askAnswer({
          query,
          domains: targetDomains,
          level,
          top_k: topK,
          threshold,
        })
        setAnswerRetrievalMs(start.retrieval_ms ?? undefined)
        if (start.status === 'no_evidence' || !start.citations.length) {
          setAnswerCitations([])
          setAnswerFinal(null)
          setAnswerStreaming(false)
          setAnswerText('')
          message.info('知识库未命中相关证据，无生成回答')
          return
        }
        const citations = start.citations
        setAnswerCitations(citations)
        // 同时把 citations 作为 evidence 卡片渲染（复用下方 groups 逻辑）
        const items: SearchItem[] = citations.map((c) => ({
          id: c.chunk_id || c.filename || `${c.n}`,
          collection: 'chunk',
          score: c.score || 1 - c.n * 0.001,
          content: c.content,
          summary: null,
          metadata: {
            filename: c.filename,
            match_type: `引用 [${c.n}]`,
            domain: c.domain,
            cite_n: c.n,
            source_type: c.source_type,
            tc_fields: c.tc_fields as TcField[] | undefined,
          },
        }))
        setResults(items)
        setElapsed(start.retrieval_ms ?? undefined)

        // 接检索链路 trace：各域 trace_id 形如 "{domain}::{tid}"，立即拉取（检索阶段已持久化）
        const traceSeed: { domain: string; trace_id: string }[] = (start.trace_ids || [])
          .map((raw) => {
            const idx = raw.indexOf('::')
            if (idx < 0) return null
            return { domain: raw.slice(0, idx), trace_id: raw.slice(idx + 2) }
          })
          .filter((x): x is { domain: string; trace_id: string } => !!x)
        setTraces(traceSeed.map((s) => ({ ...s, trace: null, loading: true })))
        traceSeed.forEach((s, i) => {
          fetchRagTrace(s.trace_id)
            .then((t) => setTraces((prev) => prev.map((p, j) => (j === i ? { ...p, trace: t ?? null, loading: false } : p))))
            .catch(() => setTraces((prev) => prev.map((p, j) => (j === i ? { ...p, trace: null, loading: false } : p))))
        })

        // 启动流式轮询
        const sid = start.session_id
        setAnswerText('')
        setAnswerFinal(null)
        setAnswerTrace(null)
        setAnswerStreaming(true)
        let off = 0
        let acc = ''
        const poll = async () => {
          try {
            const d = await fetchAnswerStream(sid, off)
            if (d.chunks.length) {
              acc += d.chunks.map((c) => c.text || '').join('')
              setAnswerText(acc)
              off = d.next_offset
            }
            if (d.finished) {
              setAnswerStreaming(false)
              setAnswerFinal(d.final || d.chunks.find((c) => c.done)?.final || null)
              // 合并 trace 在生成线程末尾持久化，此处回拉 generation 段
              fetchAnswerTrace(sid)
                .then((t) => setAnswerTrace(t ?? null))
                .catch(() => {})
              return
            }
            setTimeout(poll, 1500)
          } catch {
            setAnswerStreaming(false)
          }
        }
        poll()
        return
      }

      // ---- 文件名检索：直接拉各目标域文件清单，前端按名匹配（支持简称别名展开） ----
      if (mode === 'filename') {
        const kw = query.trim()
        const lists = await Promise.all(
          targetDomains.map(async (d) => {
            const fs = await listDomainFiles(d).catch(() => [] as DomainFile[])
            return (fs || []).map((f) => ({ ...f, domain: d }))
          }),
        )
        const matched = lists.flat().filter((f) => filenameMatch(kw, f.file_name || ''))
        const items: SearchItem[] = matched.map((f, i) => ({
          id: f.doc_id,
          collection: 'chunk',
          score: 1 - i * 0.001,
          content: f.file_name,
          summary: null,
          metadata: { filename: f.file_name, match_type: '文件名匹配', domain: f.domain },
        }))
        setResults(items)
        setElapsed(undefined)
        return
      }

      // ---- 混合检索 = 向量 + ES 关键词 后端 RRF 融合 ----
      if (mode === 'hybrid') {
        const resps = await Promise.all(
          targetDomains.map((d) =>
            searchApi({
              query,
              mode: 'hybrid',
              domain: d,
              level,
              top_k: topK,
              threshold,
            }),
          ),
        )
        let all: SearchItem[] = []
        let ms = 0
        const hTraces: { domain: string; trace: HybridTrace }[] = []
        resps.forEach((resp, idx) => {
          const d = targetDomains[idx]
          const dr = resp as DirectSearchResponse
          const items =
            resp.mode === 'small_to_big'
              ? [...(resp.chunk_results || []), ...(resp.segment_results || []), ...(resp.qa_results || [])]
              : resp.results || []
          all.push(
            ...items.map((it) => ({ ...it, metadata: { ...it.metadata, match_type: '向量+ES融合', domain: d } })),
          )
          ms = Math.max(ms, resp.elapsed_ms || 0)
          if (dr.mode === 'hybrid' && dr.trace) {
            hTraces.push({ domain: d, trace: dr.trace })
          }
        })
        setResults(all)
        setElapsed(ms)
        setHybridTraces(hTraces)
        return
      }

      // ---- Agentic RAG：调 /api/v1/knowledge/enquire mode=agentic（规划+双通道+LLM评估+改写重试+option A 兜底） ----
      if (mode === 'agentic') {
        const resps = await Promise.all(
          targetDomains.map((d) =>
            searchApi({
              query,
              mode: 'agentic',
              domain: d,
              level,
              top_k: topK,
              threshold,
            }),
          ),
        )
        let all: SearchItem[] = []
        let ms = 0
        let tid = ''
        const traceSeed: { domain: string; trace_id: string }[] = []
        resps.forEach((resp, idx) => {
          const d = targetDomains[idx]
          if (resp.mode !== 'agentic') return
          const a = resp as AgenticSearchResponse
          const items = a.results || []
          all.push(...items.map((it) => ({ ...it, metadata: { ...it.metadata, domain: d } })))
          ms = Math.max(ms, a.elapsed_ms || 0)
          if (a.trace_id) {
            tid = a.trace_id
            traceSeed.push({ domain: d, trace_id: a.trace_id })
          }
        })
        setResults(all)
        setElapsed(ms)
        setTraceId(tid)
        // 拉取每个领域的结构化链路 trace，回放检索过程
        setTraces(traceSeed.map((s) => ({ ...s, trace: null, loading: true })))
        traceSeed.forEach((s, i) => {
          fetchRagTrace(s.trace_id)
            .then((t) => setTraces((prev) => prev.map((p, j) => (j === i ? { ...p, trace: t ?? null, loading: false } : p))))
            .catch(() => setTraces((prev) => prev.map((p, j) => (j === i ? { ...p, trace: null, loading: false } : p))))
        })
        return
      }

      // ---- 内容语义：跨域 fan-out 后合并 ----
      const resps = await Promise.all(
        targetDomains.map((d) =>
          searchApi({
            query,
            mode: modeSearch,
            domain: d,
            level: modeSearch === 'direct' ? level : undefined,
            top_k: topK,
            threshold,
          }),
        ),
      )
      let all: SearchItem[] = []
      let ms = 0
      resps.forEach((resp, idx) => {
        const d = targetDomains[idx]
        const items =
          resp.mode === 'small_to_big'
            ? [...(resp.chunk_results || []), ...(resp.segment_results || []), ...(resp.qa_results || [])]
            : resp.results || []
        all.push(...items.map((it) => ({ ...it, metadata: { ...it.metadata, domain: d } })))
        ms = Math.max(ms, resp.elapsed_ms || 0)
      })
      setResults(all)
      setElapsed(ms)
    } catch {
      /* ignore */
    } finally {
      setLoading(false)
    }
  }

  // 按 (领域, 源文件) 分组
  const groups: FileGroup[] = (() => {
    const map = new Map<string, FileGroup>()
    for (const it of results) {
      const fn = it.metadata?.filename || it.metadata?.file_name || '(未知来源)'
      const dn = String(it.metadata?.domain || domain || '')
      const key = `${dn}::${fn}`
      if (!map.has(key)) map.set(key, { domain: dn, file_name: fn, items: [], best: 0 })
      const g = map.get(key)!
      g.items.push(it)
      if (it.score > g.best) g.best = it.score
    }
    return Array.from(map.values()).sort((a, b) => b.best - a.best)
  })()

  const clearResults = () => {
    setResults([])
    setElapsed(undefined)
    setTraceId('')
    setTraces([])
    setHybridTraces([])
    setAnswerText('')
    setAnswerCitations([])
    setAnswerStreaming(false)
    setAnswerFinal(null)
    setAnswerRetrievalMs(undefined)
    setAnswerTrace(null)
    setHighlightN(null)
  }

  // 点击回答里的 [n] 引用 → 滚动到对应证据卡并高亮
  const onCitationClick = (n: number) => {
    const el = evidenceRefs.current[n]
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' })
      setHighlightN(n)
      setTimeout(() => setHighlightN((cur) => (cur === n ? null : cur)), 2000)
    }
  }

  const confirmDelete = async () => {
    if (!delTarget) return
    setDeleting(true)
    try {
      await deleteKnowledge(delTarget.domain, [delTarget.file_name])
      message.success(`已删除 ${delTarget.file_name}`)
      setResults((prev) =>
        prev.filter(
          (it) =>
            !(
              String(it.metadata?.domain || domain || '') === delTarget.domain &&
              (it.metadata?.filename || it.metadata?.file_name) === delTarget.file_name
            ),
        ),
      )
      setDelTarget(null)
    } catch {
      /* ignore */
    } finally {
      setDeleting(false)
    }
  }

  return (
    <div>
      <Card className="glass-card glass-card-aurora" style={{ borderRadius: 14, marginBottom: 16, ['--accent' as never]: tokens.primary } as React.CSSProperties}>
        <div style={{ fontSize: 18, fontWeight: 700, marginBottom: 16 }}>
          <SearchOutlined style={{ color: tokens.primary, marginRight: 8 }} />
          AI 知识检索
        </div>
        <Input.TextArea
          rows={2}
          size="large"
          placeholder="输入搜索内容，如：证券交易异常处理规则"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onPressEnter={(e) => {
            if (!e.shiftKey) doSearch()
          }}
        />
        <div style={{ marginTop: 12, display: 'flex', flexWrap: 'wrap', gap: 12, alignItems: 'center' }}>
          <Radio.Group value={mode} onChange={(e) => { setMode(e.target.value as Mode); clearResults() }}>
            <Radio.Button value="answer">智能问答 · Answer</Radio.Button>
            <Radio.Button value="agentic">智能体检索 · Agentic</Radio.Button>
            <Radio.Button value="filename">名称检索 · Name</Radio.Button>
          </Radio.Group>
          <Select
            style={{ width: 220 }}
            placeholder="选择领域"
            value={crossDomain ? undefined : domain}
            disabled={crossDomain}
            onChange={setDomain}
            options={domains.map((m) => ({ label: `${m.name || domainLabel(m.code)} (${m.code})`, value: m.code }))}
          />
          <Tooltip title={crossDomain ? '已开启跨领域检索' : '开启后将同时对全部领域检索'}>
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, color: tokens.textSecondary, fontSize: 15 }}>
              跨领域
              <Switch size="small" checked={crossDomain} onChange={setCrossDomain} />
            </span>
          </Tooltip>
          <Button type="primary" size="large" icon={<SearchOutlined />} loading={loading} onClick={doSearch}>
            检索
          </Button>
          <Button size="large" icon={<ClearOutlined />} disabled={!results.length} onClick={clearResults}>
            清除
          </Button>
          {elapsed != null && (
            <span style={{ color: tokens.textSecondary, fontSize: 14 }}>耗时 {elapsed} ms</span>
          )}
          {traceId && (
            <Tooltip title={`Agentic RAG 链路 trace_id，可用 POST /plugin/rag/trace 凭此取结构化链路`}>
              <Tag color="geekblue" style={{ marginLeft: 4 }}>链路 {traceId}</Tag>
            </Tooltip>
          )}
        </div>
      </Card>

      {mode === 'answer' && (answerText || answerStreaming || answerCitations.length > 0) && (
        <Card className="glass-card glass-card-aurora" style={{ borderRadius: 14, marginTop: 16, ['--accent' as never]: '#9B7BFF' } as React.CSSProperties}>
          {answerCitations.length === 0 && !answerStreaming ? (
            <Empty description="知识库未命中相关证据，无生成回答" />
          ) : (
            <AnswerCard
              text={answerText}
              streaming={answerStreaming}
              final={answerFinal}
              onCitationClick={onCitationClick}
              retrievalMs={answerRetrievalMs}
            />
          )}
        </Card>
      )}

      <Card className="glass-card glass-card-aurora" style={{ borderRadius: 14, ['--accent' as never]: tokens.primary } as React.CSSProperties}>
        <Spin spinning={loading}>
          {results.length === 0 ? (
            <Empty description={loading ? '检索中…' : '输入关键词开始智能检索'} />
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
              {groups.map((g, gi) => {
                // answer 模式：取该组内所有引用号，用于 [n] 徽标 + ref 跳转高亮
                const citeNs = (g.items
                  .map((it) => it.metadata?.cite_n)
                  .filter((n): n is number => typeof n === 'number') as number[])
                const firstN = citeNs[0]
                const highlighted = highlightN != null && citeNs.includes(highlightN)
                return (
                <motion.div
                  key={`${g.domain}::${g.file_name}`}
                  initial={{ opacity: 0, y: 16 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ delay: gi * 0.06, type: 'spring', stiffness: 200, damping: 20 }}
                  ref={(el) => { if (firstN != null) evidenceRefs.current[firstN] = el }}
                  className={highlighted ? 'pulse-ring' : undefined}
                  style={
                    {
                      border: highlighted ? `2px solid ${tokens.primary}` : '1px solid #e2e8f0',
                      borderRadius: 12,
                      padding: '14px 16px',
                      background: highlighted ? 'rgba(47,107,255,0.08)' : 'rgba(47,107,255,0.03)',
                      transition: 'all 0.3s',
                      boxShadow: highlighted ? `0 0 0 4px ${tokens.primaryBg}` : 'none',
                      ['--ring' as never]: `${tokens.primary}55`,
                    } as React.CSSProperties
                  }
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
                    <div style={{ fontWeight: 700, color: tokens.text, display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                      📄 {g.file_name} <Tag color="blue">{domainLabel(g.domain)}</Tag>
                      {citeNs.map((n) => (
                        <Tag key={n} color="geekblue" style={{ fontWeight: 700 }}>引用 [{n}]</Tag>
                      ))}
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                      <div style={{ width: 140, position: 'relative' }}>
                        <div style={{ fontSize: 14, color: tokens.textSecondary, display: 'flex', justifyContent: 'space-between' }}>
                          <span>匹配度</span>
                          <span style={{ color: tokens.primary, fontWeight: 700 }}>
                            {(g.best * 100).toFixed(1)}%
                          </span>
                        </div>
                        <Progress
                          percent={Math.round(g.best * 100)}
                          strokeColor={{ from: tokens.primaryLight, to: tokens.primary }}
                          showInfo={false}
                          size="small"
                        />
                        <div
                          className="rag-flow-line"
                          style={{ position: 'absolute', left: 0, bottom: 6, height: 6, width: `${Math.round(g.best * 100)}%`, borderRadius: 100, opacity: 0.55, pointerEvents: 'none' }}
                        />
                      </div>
                      <Tooltip title="从知识库移除该文件">
                        <Button
                          danger
                          size="small"
                          icon={<DeleteOutlined />}
                          onClick={() => setDelTarget({ domain: g.domain, file_name: g.file_name })}
                        >
                          删除
                        </Button>
                      </Tooltip>
                    </div>
                  </div>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                    {g.items.slice(0, 3).map((it, i) => (
                      <div
                        key={it.id + i}
                        style={{
                          padding: '10px 12px',
                          background: '#f1f5f9',
                          borderRadius: 8,
                          fontSize: 15,
                          color: tokens.text,
                          lineHeight: 1.6,
                        }}
                      >
                        {it.summary && (
                          <div style={{ color: tokens.primary, marginBottom: 4, fontSize: 14 }}>摘要：{it.summary}</div>
                        )}
                        {it.metadata?.match_type ? (
                          <Tag style={{ marginRight: 6, background: '#f1f5f9', border: '1px solid #cbd5e1' }}>
                            {String(it.metadata.match_type)}
                          </Tag>
                        ) : null}
                        <ItemContent it={it} />
                        {it.combined_scores && (
                          <span style={{ marginLeft: 8, color: tokens.textSecondary, fontSize: 13 }}>
                            (向 {it.combined_scores.first_score.toFixed(3)} · 文 {it.combined_scores.second_score.toFixed(3)} · 合 {it.combined_scores.combined_score.toFixed(3)})
                          </span>
                        )}
                      </div>
                    ))}
                  </div>
                </motion.div>
                )
              })}
            </div>
          )}
        </Spin>
      </Card>

      {(mode === 'agentic' || mode === 'answer') && traces.length > 0 && (
        <Card
          className="glass-card glass-card-aurora"
          style={{ borderRadius: 14, marginTop: 16, ['--accent' as never]: tokens.primary } as React.CSSProperties}
          title={<span style={{ fontSize: 16, fontWeight: 700 }}>检索链路（{mode === 'answer' ? '智能问答 · Agentic RAG' : 'Agentic RAG'}）</span>}
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            {traces.map((t, i) => (
              <motion.div
                key={t.domain + t.trace_id + i}
                initial={{ opacity: 0, y: 12 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ delay: i * 0.08, type: 'spring', stiffness: 200, damping: 20 }}
                style={{
                  border: '1px solid #e2e8f0',
                  borderRadius: 12,
                  padding: '12px 16px',
                  background: 'rgba(47,107,255,0.03)',
                }}
              >
                <RagTraceTimeline trace={t.trace} loading={t.loading} domain={t.domain} />
              </motion.div>
            ))}

            {/* 智能问答：生成阶段 trace（合并 trace 的 generation 段，回答完成后取回） */}
            {mode === 'answer' && answerTrace && (
              <div
                style={{
                  border: '1px solid #e2e8f0',
                  borderRadius: 12,
                  padding: '12px 16px',
                  background: 'rgba(47,107,255,0.03)',
                }}
              >
                <div style={{ fontWeight: 700, marginBottom: 8 }}>生成（Generation）</div>
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 16, fontSize: 13, color: tokens.textSecondary }}>
                  <span>引用 {answerTrace.generation.citations_count} 条</span>
                  <span>
                    忠实度：
                    {answerTrace.generation.audit?.unsupported_count === 0
                      ? '全部句有引用'
                      : `${answerTrace.generation.audit?.unsupported_count ?? 0} 句未直接引用`}
                  </span>
                  {typeof answerTrace.generation.generation_ms === 'number' && (
                    <span>生成 {answerTrace.generation.generation_ms} ms</span>
                  )}
                  <span>检索 {answerTrace.retrieval_ms} ms</span>
                  {typeof answerTrace.generation.total_ms === 'number' && (
                    <span>总 {answerTrace.generation.total_ms} ms</span>
                  )}
                  {answerTrace.generation.audit?.out_of_range_indices && answerTrace.generation.audit.out_of_range_indices.length > 0 && (
                    <span style={{ color: tokens.warning }}>
                      越界引用 {answerTrace.generation.audit.out_of_range_indices.length} 处
                    </span>
                  )}
                  {answerTrace.generation.error && (
                    <span style={{ color: tokens.danger }}>生成异常：{answerTrace.generation.error}</span>
                  )}
                </div>
              </div>
            )}
          </div>
        </Card>
      )}

      {mode === 'hybrid' && hybridTraces.length > 0 && (
        <Card
          className="glass-card glass-card-aurora"
          style={{ borderRadius: 14, marginTop: 16, ['--accent' as never]: tokens.success } as React.CSSProperties}
          title={<span style={{ fontSize: 16, fontWeight: 700 }}>检索链路（Hybrid · 向量+ES RRF）</span>}
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            {hybridTraces.map((t, i) => (
              <motion.div
                key={t.domain + i}
                initial={{ opacity: 0, y: 12 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ delay: i * 0.08, type: 'spring', stiffness: 200, damping: 20 }}
                style={{
                  border: '1px solid #e2e8f0',
                  borderRadius: 12,
                  padding: '12px 16px',
                  background: 'rgba(47,107,255,0.03)',
                }}
              >
                <HybridTracePanel trace={t.trace} domain={t.domain} />
              </motion.div>
            ))}
          </div>
        </Card>
      )}

      <DeleteConfirmModal
        open={!!delTarget}
        fileName={delTarget?.file_name || ''}
        domain={delTarget?.domain}
        loading={deleting}
        onConfirm={confirmDelete}
        onCancel={() => setDelTarget(null)}
      />
    </div>
  )
}