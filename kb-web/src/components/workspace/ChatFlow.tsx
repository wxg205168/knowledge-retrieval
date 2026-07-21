import { useEffect, useRef, useState } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { Pin, User, Sparkles, FileText, ChevronDown, ChevronRight } from 'lucide-react'
import type { Session, Turn } from './types'
import PipelineTimeline from './PipelineTimeline'
import { fetchRagTrace } from '../../api/rag'
import type { RagTrace } from '../../types/api'
import { domainLabel } from '../../domain-labels'
import { TestcaseTable } from '../TestcaseTable'

interface Props {
  session: Session | null
  onPin: (id: string) => void
  onTextSelect: (e: React.MouseEvent) => void
  onCitationClick: (n: number) => void
  // 最新一轮问题元素的外框 ref，供 Workspace 在新一轮提问时滚到该问题
  lastQuestionRef?: React.RefObject<HTMLDivElement>
  // “改为全领域重检”：在原轮上以全领域重新检索/生成
  onRedoAllDomains?: (turnId: string) => void
}

// 行内解析：[n] 引用徽标 + **加粗** + `行内代码`
function renderInline(text: string, onCitationClick: (n: number) => void) {
  const out: React.ReactNode[] = []
  const re = /(\[\d+\])|(\*\*[^*]+\*\*)|(`[^`]+`)/g
  let last = 0
  let key = 0
  let m: RegExpExecArray | null
  while ((m = re.exec(text))) {
    if (m.index > last) out.push(<span key={key++}>{text.slice(last, m.index)}</span>)
    const tok = m[0]
    if (/^\[\d+\]$/.test(tok)) {
      const n = Number(tok.slice(1, -1))
      out.push(
        <button
          key={key++}
          onClick={() => onCitationClick(n)}
          className="inline-flex items-center justify-center min-w-[20px] h-[20px] px-1 mx-0.5 rounded mono text-[11px] align-middle text-cyan-600 border border-cyan-400/40 bg-cyan-400/10 hover:bg-cyan-400/25 transition-colors"
        >
          {n}
        </button>,
      )
    } else if (tok.startsWith('**')) {
      out.push(<strong key={key++} className="font-semibold text-slate-900">{tok.slice(2, -2)}</strong>)
    } else if (tok.startsWith('`')) {
      out.push(
        <code key={key++} className="mono text-[12px] px-1 py-0.5 rounded bg-slate-100 text-cyan-700 border border-slate-200">
          {tok.slice(1, -1)}
        </code>,
      )
    }
    last = re.lastIndex
  }
  if (last < text.length) out.push(<span key={key++}>{text.slice(last)}</span>)
  return out
}

// 结构化渲染：标题 / 有序·无序列表 / 段落，行内保留引用徽标与加粗
function renderAnswer(text: string, onCitationClick: (n: number) => void) {
  if (!text) return null
  const lines = text.split('\n')
  const out: React.ReactNode[] = []
  let key = 0
  let para: string[] = []
  const flushPara = () => {
    if (!para.length) return
    const joined = para.join(' ').trim()
    para = []
    if (!joined) return
    out.push(
      <p key={key++} className="text-sm text-slate-700 leading-relaxed tracking-wide mb-3 last:mb-0">
        {renderInline(joined, onCitationClick)}
      </p>,
    )
  }

  let i = 0
  while (i < lines.length) {
    const line = lines[i]
    const h = line.match(/^(#{1,6})\s+(.*)$/)
    const ul = line.match(/^\s*[-*·•、]\s+(.*)$/)
    const ol = line.match(/^\s*\d+[.)、]\s+(.*)$/)
    // markdown pipe 表格：首行 |...|，次行 | --- | 分隔，连续 |...| 行整体解析为 HTML 表格
    // （表头取首行，跳过分隔行；单元格内 \| 还原为 |，行内引用/加粗/代码经 renderInline 保留）
    const isPipeRow = (s: string) => /^\s*\|.*\|\s*$/.test(s)
    const isPipeSep = (s: string) => /^\s*\|[\s:|-]+\|\s*$/.test(s)
    if (isPipeRow(line) && i + 1 < lines.length && isPipeSep(lines[i + 1])) {
      flushPara()
      const tbl: string[] = []
      while (i < lines.length && isPipeRow(lines[i])) {
        tbl.push(lines[i].trim())
        i++
      }
      const parseRow = (row: string): string[] => {
        let s = row.replace(/^\s*\|/, '').replace(/\|\s*$/, '')
        const cells: string[] = []
        let cur = ''
        let k = 0
        while (k < s.length) {
          if (s[k] === '\\' && s[k + 1] === '|') { cur += '|'; k += 2; continue }
          if (s[k] === '|') { cells.push(cur.trim()); cur = ''; k++; continue }
          cur += s[k]; k++
        }
        cells.push(cur.trim())
        return cells
      }
      const headerCells = parseRow(tbl[0])
      const bodyRows = tbl.slice(2).map(parseRow)
      const colCount = headerCells.length
      // 单元格内 <br> 折行（后端把多行步骤/预期转成 <br>，这里按段渲染为块级 span 实现换行）
      const renderCell = (cell: string, keyBase: string) => {
        const segs = (cell || '').split('<br>')
        return segs.map((seg, si) => (
          <span key={si} style={{ display: segs.length > 1 ? 'block' : 'inline' }}>
            {renderInline(seg, onCitationClick)}
          </span>
        ))
      }
      out.push(
        <div
          key={key++}
          className="mb-3 last:mb-0 overflow-x-auto rounded-lg border border-slate-200 bg-slate-50/80"
        >
          <table className="w-full text-[12px] leading-relaxed border-collapse text-slate-700">
            <thead>
              <tr className="bg-slate-100/80 text-slate-900 font-semibold">
                {headerCells.map((h, ci) => (
                  <th
                    key={ci}
                    className="px-2.5 py-1.5 text-left whitespace-nowrap border-b border-slate-200"
                  >
                    {renderInline(h, onCitationClick)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {bodyRows.map((row, ri) => (
                <tr key={ri} className="even:bg-slate-50/40">
                  {Array.from({ length: colCount }).map((_, ci) => (
                    <td key={ci} className="px-2.5 py-1.5 border-t border-slate-200 align-top">
                      {renderCell(row[ci] || '', `c${ri}-${ci}`)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      )
      continue
    }

    if (h) {
      flushPara()
      const level = h[1].length
      const sizeCls = ['text-base', 'text-base', 'text-[15px]', 'text-sm', 'text-sm', 'text-sm'][Math.min(level, 5)]
      out.push(
        <div key={key++} className={`mt-4 mb-2 first:mt-0 font-semibold text-slate-900 ${sizeCls}`}>
          {renderInline(h[2].trim(), onCitationClick)}
        </div>,
      )
      i++
    } else if (ul || ol) {
      flushPara()
      const isUl = !!ul
      const items: string[] = []
      while (i < lines.length) {
        const m = isUl
          ? lines[i].match(/^\s*[-*·•、]\s+(.*)$/)
          : lines[i].match(/^\s*\d+[.)、]\s+(.*)$/)
        if (!m) break
        items.push(m[1].trim())
        i++
      }
      const ListTag = isUl ? 'ul' : 'ol'
      out.push(
        <ListTag
          key={key++}
          className={`mb-3 last:mb-0 pl-5 space-y-1.5 text-sm text-slate-700 leading-relaxed ${
            isUl ? 'list-disc' : 'list-decimal'
          } marker:text-cyan-600 marker:font-semibold`}
        >
          {items.map((it, idx) => <li key={idx}>{renderInline(it, onCitationClick)}</li>)}
        </ListTag>,
      )
    } else if (line.trim() === '') {
      flushPara()
      i++
    } else {
      para.push(line.trim())
      i++
    }
  }
  flushPara()
  return out
}

function trustPct(t: Turn): number {
  if (!t.final) return 0
  const a = t.final.audit
  const v = a?.valid_count ?? 0
  const u = a?.unsupported_count ?? 0
  const tot = v + u
  return tot <= 0 ? 0 : Math.max(0, 1 - u / tot)
}

export default function ChatFlow({ session, onPin, onTextSelect, onCitationClick, lastQuestionRef, onRedoAllDomains }: Props) {
  // 检索链路（Agentic RAG · 逐轮实时）：
  // 优先取 turn.liveTraces（/answer stream 的 "trace" 事件逐轮增量下发，检索过程中即更新）；
  // 对尚未下发 trace 的域（旧后端 / 事件缺失 / trace_ids 已就绪但首轮 trace 未到），按 trace_id 回拉兜底。
  // fetched: trace_id → 回拉结果（null=已回拉但无内容；undefined=尚未回拉，视为 loading）
  const [fetched, setFetched] = useState<Record<string, RagTrace | null>>({})
  // 左右分栏拖拽：右栏（检索链路）宽度按占比存储，默认占 1/4，最大 1/2，最小 1/5（不致过小）
  // 所有问答卡共享同一占比，拖动任一分隔线同步调整；容器尺寸变化时按占比自适应
  const [rightRatio, setRightRatio] = useState(0.25)
  const [rowWidth, setRowWidth] = useState(0)
  const rowRef = useRef<HTMLDivElement>(null)
  // EVIDENCE 区默认折叠：按 turn.id 记忆展开状态，未记录即折叠
  const [evidenceOpen, setEvidenceOpen] = useState<Record<string, boolean>>({})

  useEffect(() => {
    const el = rowRef.current
    if (!el) return
    setRowWidth(el.getBoundingClientRect().width)
    const ro = new ResizeObserver((entries) => {
      for (const en of entries) setRowWidth(en.contentRect.width)
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [session?.turns.length])

  const rightWidth = rowWidth > 0 ? rowWidth * rightRatio : 340

  const onDividerMouseDown = (e: React.MouseEvent) => {
    e.preventDefault()
    const row = rowRef.current
    if (!row) return
    const rect = row.getBoundingClientRect()
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'
    const onMove = (ev: MouseEvent) => {
      // 右栏贴在行右边缘：其宽度 = 行右边界 − 鼠标 x；换算为占比并夹取到 [1/5, 1/2]
      const newRightW = rect.right - ev.clientX
      setRightRatio(Math.min(0.5, Math.max(0.2, newRightW / rect.width)))
    }
    const onUp = () => {
      document.body.style.cursor = ''
      document.body.style.userSelect = ''
      window.removeEventListener('mousemove', onMove)
      window.removeEventListener('mouseup', onUp)
    }
    window.addEventListener('mousemove', onMove)
    window.addEventListener('mouseup', onUp)
  }

  // 兜底回拉：遍历当前所有轮的 trace_ids，对 liveTraces 未覆盖的域按 trace_id 回拉一次（已回拉的不重复）
  useEffect(() => {
    const turns = session?.turns ?? []
    if (!session || turns.length === 0) {
      setFetched({})
      return
    }
    const seen = new Set<string>()
    turns.forEach((t) => {
      const ids = t.trace_ids ?? t.trace?.trace_ids ?? []
      const live = t.liveTraces ?? {}
      ids.forEach((raw) => {
        const idx = raw.indexOf('::')
        if (idx <= 0) return
        const domain = raw.slice(0, idx)
        const tid = raw.slice(idx + 2)
        if (live[domain]) return        // 已有实时快照，无需回拉
        if (seen.has(tid)) return
        seen.add(tid)
        setFetched((prev) => (prev[tid] !== undefined ? prev : { ...prev, [tid]: null }))
        fetchRagTrace(tid)
          .then((tr) => setFetched((prev) => ({ ...prev, [tid]: tr ?? null })))
          .catch(() => setFetched((prev) => ({ ...prev, [tid]: null })))
      })
    })
  }, [session?.id, session?.turns])

  if (!session) {
    return (
      <div className="min-h-full flex items-center justify-center text-slate-600 mono text-sm">
        AWAITING QUERY
      </div>
    )
  }

  // 空白会话（无任何轮次）：渲染新会话占位，不显示问答卡
  if (session.turns.length === 0) {
    return (
      <div className="min-h-full flex flex-col items-center justify-center text-center px-6 py-5">
        <div className="neon-glass w-full max-w-[520px]">
          <div className="neon-inner p-8 flex flex-col items-center gap-3">
            <Sparkles size={28} className="text-cyan-600" />
            <div className="text-base font-semibold text-slate-800">新的智能问答会话已就绪</div>
            <div className="text-sm text-slate-600 leading-relaxed">
              在下方输入框提出你的行业问题，按回车发送即可开始检索
            </div>
          </div>
        </div>
      </div>
    )
  }

  // pb-28：为 fixed 底部输入框留出避让空间，避免最后一轮内容（含折叠的检索链路）被遮挡、点不到
  return (
    <div className="min-h-full px-6 pt-5 pb-28">
      <div className="flex flex-col gap-5">
        {session.turns.map((turn, idx) => {
          const isLast = idx === session.turns.length - 1
          return (
            <div key={turn.id}>
              {/* 用户问题 */}
              <motion.div
                ref={isLast ? lastQuestionRef : undefined}
                initial={{ opacity: 0, y: 12 }}
                animate={{ opacity: 1, y: 0 }}
                className="flex justify-end mb-4"
              >
                <div className="flex items-start gap-2 max-w-[85%]">
                  <div className="neon-glass">
                    <div className="neon-inner px-4 py-2.5">
                      <div className="text-slate-900 text-sm leading-relaxed tracking-wide">{turn.query}</div>
                    </div>
                  </div>
                  <div className="w-7 h-7 rounded-lg bg-slate-200/60 border border-slate-300 flex items-center justify-center flex-shrink-0">
                    <User size={14} className="text-slate-700" />
                  </div>
                </div>
              </motion.div>

              {/* AI 回答 */}
              <AnimatePresence>
                <motion.div
                  key={turn.id}
                  initial={{ opacity: 0, y: 12 }}
                  animate={{ opacity: 1, y: 0 }}
                  className="neon-glass"
                >
                  <div className="neon-inner p-5" onMouseUp={onTextSelect}>
                    {/* 状态栏 */}
                    <div className="flex justify-between items-center mb-3 border-b border-slate-200 pb-2 mono text-[11px] text-cyan-600">
                      <div className="flex items-center gap-2">
                        <Sparkles size={12} />
                        <span className="px-1.5 py-0.5 rounded bg-cyan-400/15 border border-cyan-400/40 text-cyan-600">智能问答</span>
                        <span>SYS_STATUS: {turn.streaming ? 'GENERATING' : turn.final ? 'RESOLVED' : 'PENDING'}</span>
                      </div>
                      <div className="flex items-center gap-3">
                        {turn.final && (
                          <span className="text-emerald-600">CONFIDENCE: {(trustPct(turn) * 100).toFixed(1)}%</span>
                        )}
                        {isLast && (
                          <button
                            onClick={() => onPin(session.id)}
                            className={`flex items-center gap-1 px-2 py-0.5 rounded border transition-all ${
                              session.pinned
                                ? 'text-emerald-600 border-emerald-400/50 bg-emerald-400/10'
                                : 'text-slate-600 border-slate-200 hover:text-cyan-600 hover:border-cyan-400/40'
                            }`}
                            title="飞入画布"
                          >
                            <Pin size={11} /> {session.pinned ? 'PINNED' : 'PIN'}
                          </button>
                        )}
                      </div>
                    </div>

                    {/* 自动收窄标注：默认全领域 + 高置信单领域时，仅在该领域检索，可一键改为全领域重检 */}
                    {turn.auto_narrow && (
                      <div className="mb-3 flex items-center justify-between gap-2 px-3 py-2 rounded-lg bg-cyan-400/8 border border-cyan-400/30">
                        <span className="text-[12px] text-cyan-700 leading-relaxed">
                          本次仅在「{domainLabel(turn.auto_narrow.domain)}」领域检索（问题与之高度相关）
                        </span>
                        <button
                          onClick={() => onRedoAllDomains?.(turn.id)}
                          disabled={turn.streaming}
                          className="mono text-[11px] text-cyan-700 border border-cyan-400/40 hover:bg-cyan-400/15 rounded px-2 py-0.5 transition-colors disabled:opacity-50 disabled:cursor-not-allowed flex-shrink-0"
                          title="以全领域重新检索该问题"
                        >
                          改为全领域重检
                        </button>
                      </div>
                    )}

                    {/* 左右分栏：左 = 生成结果（in-flow，决定行高），右 = 完整链路（absolute 贴右边缘，高度跟随左栏，内部滚动） */}
                    <div ref={rowRef} className="relative flex">
                      {/* 左：生成结果（两段：检索增强生成 / 大模型直答）；paddingRight 为分隔线+右栏预留空间 */}
                      <div className="flex-1 min-w-0 pr-4" style={{ paddingRight: rightWidth + 8 }}>
                        {/* 段落标题：检索增强生成（RAG，青色）——醒目大标题 */}
                        <div className="flex items-center gap-2 mb-3">
                          <span className="inline-flex items-center justify-center w-7 h-7 rounded-lg bg-cyan-400/15 border border-cyan-400/40 text-cyan-700">
                            <Sparkles size={15} />
                          </span>
                          <h4 className="text-[17px] font-bold text-cyan-700 tracking-wide leading-tight">智能检索结果（LLM）</h4>
                          <span className="mono text-xs text-slate-500 font-medium">基于知识库证据生成</span>
                        </div>
                        {/* 正文 */}
                        <div
                          className="text-sm text-slate-700 leading-relaxed tracking-wide min-h-[2rem]"
                          onMouseUp={onTextSelect}
                        >
                          {turn.answer ? renderAnswer(turn.answer, onCitationClick) : (
                            <span className="text-slate-600 mono text-xs">{turn.streaming ? '◈ 智能问答检索中…' : ''}</span>
                          )}
                          {turn.streaming && <span className="inline-block w-2 h-4 bg-cyan-400 ml-0.5 animate-pulse align-middle" />}
                        </div>

                        {/* 引用证据 */}
                        {turn.citations.length > 0 && (() => {
                          // citation.score 是后端原始召回分（BM25/rerank，可 >1，无界，且 boost_domain 会额外加分），
                          // 不能直接 ×100 当百分比。这里按本轮证据内最高分归一为"相对相关度%"：最高条=100%，其余按比例。
                          const maxScore = Math.max(...turn.citations.map((c) => c.score || 0))
                          return (
                          <div className="mt-4 pt-3 border-t border-slate-200">
                            <button
                              type="button"
                              onClick={() => setEvidenceOpen((prev) => ({ ...prev, [turn.id]: !prev[turn.id] }))}
                              className="flex items-center gap-1 mono text-[10px] text-slate-600 hover:text-slate-800 select-none"
                            >
                              {evidenceOpen[turn.id] ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                              智能检索结果（RAG） · {turn.citations.length}
                            </button>
                            {evidenceOpen[turn.id] && (
                            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 mt-2">
                              {turn.citations.map((c) => {
                                const pct = maxScore > 0 ? Math.round((c.score / maxScore) * 100) : 0
                                // 测试用例：source_type=TESTCASE 且带 tc_fields → 渲染「字段/内容」表格
                                const tcFields = Array.isArray(c.tc_fields) ? c.tc_fields : undefined
                                const isTc = c.source_type === 'TESTCASE' && tcFields && tcFields.length > 0
                                if (isTc) {
                                  return (
                                  <motion.div
                                    key={c.n}
                                    initial={{ opacity: 0, x: -8 }}
                                    animate={{ opacity: 1, x: 0 }}
                                    transition={{ delay: c.n * 0.04 }}
                                    className="p-2 rounded-lg bg-slate-50/80 border border-slate-200 hover:border-cyan-400/30 transition-colors sm:col-span-2"
                                  >
                                    <div className="flex items-center gap-2 mb-1.5 min-w-0">
                                      <span className="mono text-[10px] text-cyan-600 flex-shrink-0">[{c.n}]</span>
                                      <FileText size={13} className="text-slate-600 flex-shrink-0" />
                                      <div className="text-[12px] text-slate-700 truncate" title={contentSnippet(c.content)}>
                                        {cleanFileName(c.filename, c.content)}
                                      </div>
                                      <div className="mono text-[10px] text-slate-600 ml-auto flex-shrink-0">
                                        {domainLabel(c.domain)}{c.score > 0 ? ` · 相关度 ${pct}%` : ''}
                                      </div>
                                    </div>
                                    <TestcaseTable fields={tcFields!} />
                                  </motion.div>
                                  )
                                }
                                return (
                                <motion.div
                                  key={c.n}
                                  initial={{ opacity: 0, x: -8 }}
                                  animate={{ opacity: 1, x: 0 }}
                                  transition={{ delay: c.n * 0.04 }}
                                  className="flex items-start gap-2 p-2 rounded-lg bg-slate-50/80 border border-slate-200 hover:border-cyan-400/30 transition-colors"
                                >
                                  <span className="mono text-[10px] text-cyan-600 mt-0.5">[{c.n}]</span>
                                  <FileText size={13} className="text-slate-600 mt-0.5 flex-shrink-0" />
                                  <div className="min-w-0">
                                    <div className="text-[12px] text-slate-700 truncate" title={contentSnippet(c.content)}>
                                      {cleanFileName(c.filename, c.content)}
                                    </div>
                                    <div className="mono text-[10px] text-slate-600 truncate">
                                      {domainLabel(c.domain)}{c.score > 0 ? ` · 相关度 ${pct}%` : ''}
                                    </div>
                                  </div>
                                </motion.div>
                                )
                              })}
                            </div>
                            )}
                          </div>
                          )
                        })()}

                        {/* 段落分隔 + 大模型直答：仅当直答已启动/有产出/出错时显示，避免 RAG 进行中空块 */}
                        {(turn.directStreaming || !!turn.directAnswer || !!turn.directError) && (
                          <>
                            {/* 段落分隔：检索增强生成 ↑ / 大模型直答 ↓ */}
                            <div className="my-4 flex items-center gap-3">
                              <div className="flex-1 h-px bg-slate-200" />
                              <span className="mono text-[10px] text-slate-400">DIRECT LLM</span>
                              <div className="flex-1 h-px bg-slate-200" />
                            </div>

                            {/* 段落标题：大模型直答（无检索，紫色，与 RAG 青色明显区分）——醒目大标题 */}
                            <div className="flex items-center gap-2 mb-3 flex-wrap">
                              <span className="inline-flex items-center justify-center w-7 h-7 rounded-lg bg-violet-400/15 border border-violet-400/40 text-violet-700">
                                <Sparkles size={15} />
                              </span>
                              <h4 className="text-[17px] font-bold text-violet-700 tracking-wide leading-tight">大模型直答 · 无检索</h4>
                              <span className="mono text-xs text-slate-500 font-medium">LLM 直接处理用户问题</span>
                              {turn.directStreaming && (
                                <span className="ml-auto inline-flex items-center gap-1 mono text-[11px] text-violet-600 font-semibold">
                                  <span className="inline-block w-1.5 h-1.5 rounded-full bg-violet-500 animate-pulse" /> 生成中
                                </span>
                              )}
                            </div>
                            {/* 直答正文 */}
                            <div
                              className="text-sm text-slate-700 leading-relaxed tracking-wide min-h-[2rem]"
                              onMouseUp={onTextSelect}
                            >
                              {turn.directAnswer
                                ? renderAnswer(turn.directAnswer, onCitationClick)
                                : (turn.directStreaming
                                    ? <span className="text-slate-600 mono text-xs">◈ 大模型直答生成中…</span>
                                    : (turn.directError
                                        ? <span className="text-rose-600 mono text-xs">直答失败：{turn.directError}</span>
                                        : ''))}
                              {turn.directStreaming && <span className="inline-block w-2 h-4 bg-violet-400 ml-0.5 animate-pulse align-middle" />}
                            </div>
                          </>
                        )}
                      </div>

                      {/* 可拖动分隔线：absolute 定位在左栏内容与右栏交界（right = 右栏宽），高度跟随行高 */}
                      <div
                        onMouseDown={onDividerMouseDown}
                        title="拖动调整左右栏宽度"
                        className="absolute top-0 bottom-0 cursor-col-resize group"
                        style={{ right: rightWidth, width: 8 }}
                      >
                        <div className="absolute top-0 bottom-0 left-1/2 -translate-x-1/2 w-px bg-slate-300 group-hover:bg-cyan-400 transition-colors" />
                        <div className="absolute top-1/2 left-1/2 -translate-x-1/2 -translate-y-1/2 w-3.5 h-9 rounded bg-slate-300 group-hover:bg-cyan-500 group-active:bg-cyan-600 transition-colors flex items-center justify-center shadow-sm">
                          <div className="flex flex-col gap-0.5">
                            <div className="w-0.5 h-2.5 bg-white/90 rounded-full" />
                            <div className="w-0.5 h-2.5 bg-white/90 rounded-full" />
                          </div>
                        </div>
                      </div>

                      {/* 右：完整链路（absolute 贴右边缘，高度 = 行高 = 左栏高度，内部滚动 + 贴底自动跟随） */}
                      <div className="absolute top-0 right-0 bottom-0 pl-4" style={{ width: rightWidth }}>
                        <PipelineTimeline turn={turn} fetched={fetched} />
                      </div>
                    </div>
                  </div>
                </motion.div>
              </AnimatePresence>
            </div>
          )
        })}
      </div>
    </div>
  )
}

// 证据悬停 tooltip：返回语料内容片段（比标题展示更长，去 Markdown 前缀）
function contentSnippet(content?: string): string {
  const s = (content || '')
    .replace(/^#+\s*/gm, '')
    .replace(/^\s*[·•\-　、]+\s*/gm, '')
    .replace(/\s+/g, ' ')
    .trim()
  return s ? s.slice(0, 200) + (s.length > 200 ? '…' : '') : '(无内容预览)'
}

// 文件名清理：
// - 正常文件名：去掉扩展名后返回
// - filename 缺失或为内部 doc ID（doc:hex 或 doc:hex:nnn）：不显示哈希，改用证据内容首行片段作标题
function cleanFileName(filename: string, content?: string): string {
  const isDocId = (s: string) => /^doc:[0-9a-f]+(:\d+)?$/i.test((s || '').trim())
  const fn = (filename || '').trim()
  if (fn && !isDocId(fn)) {
    return fn.replace(/\.[^./\\]+$/, '')
  }
  const snippet = (content || '')
    .replace(/^#+\s*/gm, '')
    .replace(/^\s*[·•\-　、]+\s*/gm, '')
    .replace(/\s+/g, ' ')
    .trim()
  return snippet ? snippet.slice(0, 40) + (snippet.length > 40 ? '…' : '') : '(未命名)'
}