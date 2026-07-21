import { useEffect, useRef, useState, useCallback } from 'react'
import { message } from 'antd'
import { motion, AnimatePresence } from 'framer-motion'
import { Sparkles, PanelRightOpen, PanelRightClose } from 'lucide-react'
import SpotlightInput from '../components/workspace/SpotlightInput'
import ChatFlow from '../components/workspace/ChatFlow'
import DataDashboard from '../components/workspace/DataDashboard'
import ThinkingTopology from '../components/workspace/ThinkingTopology'
import RadialMenu from '../components/workspace/RadialMenu'
import { useWorkspace } from '../components/workspace/store'
import { askAnswer, fetchAnswerStream, fetchAnswerTrace, reformulateQuery, askDirectAnswer } from '../api/answer'
import { getStats } from '../api/stats'
import type { DomainStat } from '../types/api'
import type { Session } from '../components/workspace/types'

// 检索时思考动画左侧的阶段标签：与右栏完整链路 8 阶段一致
const STAGES = ['提问提交', '改写检测', '领域决策', '检索', '证据合并', '生成', '信度评估', '大模型直答']

export default function Workspace() {
  const { sessions, activeId, newSession, appendTurn, updateTurn, togglePin } = useWorkspace()
  const [query, setQuery] = useState('')
  const [loading, setLoading] = useState(false)
  const [stage, setStage] = useState(-1)
  const [domains, setDomains] = useState<DomainStat[]>([])
  // 选中的领域；空 = 跨领域全搜（默认）
  const [selectedDomains, setSelectedDomains] = useState<string[]>([])
  // 右侧 3D 数据看板：默认向右自动隐藏，点击可展开
  const [twinOpen, setTwinOpen] = useState(false)
  const [radial, setRadial] = useState<{ x: number; y: number; text: string } | null>(null)
  const stageTimer = useRef<ReturnType<typeof setInterval> | null>(null)
  const scrollRef = useRef<HTMLDivElement>(null)

  // 拉取领域数据驱动 3D 看板
  useEffect(() => {
    getStats()
      .then((d) => setDomains(d.domains || []))
      .catch(() => {})
    const t = setInterval(() => {
      getStats().then((d) => setDomains(d.domains || [])).catch(() => {})
    }, 20000)
    return () => clearInterval(t)
  }, [])

  const active = sessions.find((s) => s.id === activeId) || null
  const isChatting = sessions.length > 0
  const activeTurns = active?.turns ?? []
  const activeLast = activeTurns[activeTurns.length - 1]

  // 滚动行为（类主流大模型问答站点）：
  // 1) 新一轮提问 → 把当前问题滚到可视区顶部，让用户看到自己刚问的问题
  // 2) 回答/证据增长 → 若处于“贴底跟随”态则跟随到底部
  // 3) 用户手动上滑查看历史 → 自动取消贴底跟随，不被流式增长强行拉回；回到底部附近再恢复
  const stickRef = useRef(true)
  const lastQuestionRef = useRef<HTMLDivElement>(null)
  const scrollState = useRef<{ id: string | null; turnCount: number }>({ id: null, turnCount: -1 })

  const onScroll = useCallback(() => {
    const el = scrollRef.current
    if (!el) return
    // 距底 80px 内视为“贴底跟随”，否则视为用户主动上滑
    stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80
  }, [])

  useEffect(() => {
    const el = scrollRef.current
    if (!el) return
    const id = active?.id ?? null
    const tc = activeTurns.length
    const prev = scrollState.current
    if (tc > prev.turnCount) {
      // 新一轮提问：贴底跟随，让用户看到正在生成的回答底部（问题作为当前唯一内容亦可见）
      el.scrollTop = el.scrollHeight
      stickRef.current = true
    } else if (id !== prev.id) {
      // 切换会话：滚到该会话底部（显示最新一轮）
      el.scrollTop = el.scrollHeight
      stickRef.current = true
    } else if (stickRef.current) {
      // 同一轮回答/证据/直答增长：贴底跟随到文字内容最底
      el.scrollTop = el.scrollHeight
    }
    scrollState.current = { id, turnCount: tc }
  }, [active?.id, activeTurns.length, activeLast?.answer, activeLast?.citations.length, activeLast?.directAnswer, activeLast?.final])

  const runStageAnimation = useCallback(() => {
    let i = 0
    if (stageTimer.current) clearInterval(stageTimer.current)
    setStage(0)
    stageTimer.current = setInterval(() => {
      i = (i + 1) % STAGES.length
      setStage(i)
    }, 1400)
  }, [])

  const stopStageAnimation = useCallback(() => {
    if (stageTimer.current) { clearInterval(stageTimer.current); stageTimer.current = null }
    setStage(-1)
  }, [])

  // 大模型直答（不检索知识库）：RAG 完成后顺序触发，用改写后的独立完整问题直答。
  // onDone：直答真正结束（完成/失败/服务不可用）时回调，用于在"⑧大模型直答"是最后一步时才收尾动画与 loading。
  const runDirectAnswer = useCallback(async (sessionId: string, turnId: string, query: string, onDone?: () => void) => {
    const t0 = Date.now()
    updateTurn(sessionId, turnId, { directStreaming: true, directAnswer: '', directError: undefined, directSessionId: undefined, directMs: undefined })
    try {
      const start = await askDirectAnswer(query)
      const sid = start.session_id
      updateTurn(sessionId, turnId, { directSessionId: sid })
      let off = 0
      let acc = ''
      const poll = async () => {
        try {
          const d = await fetchAnswerStream(sid, off)
          if (d.chunks.length) {
            acc += d.chunks.map((c) => c.text || '').join('')
            updateTurn(sessionId, turnId, { directAnswer: acc })
            off = d.next_offset
          }
          if (d.finished) {
            updateTurn(sessionId, turnId, { directStreaming: false, directMs: Date.now() - t0 })
            onDone?.()
            return
          }
          setTimeout(poll, 1500)
        } catch {
          updateTurn(sessionId, turnId, { directStreaming: false, directError: '直答拉取失败', directMs: Date.now() - t0 })
          onDone?.()
        }
      }
      poll()
    } catch {
      updateTurn(sessionId, turnId, { directStreaming: false, directError: '直答服务不可用', directMs: Date.now() - t0 })
      onDone?.()
    }
  }, [updateTurn])

  // 检索+流式生成的公共流程，供 onSubmit（新提问）与 redoAllDomains（改为全领域重检）复用
  const runAnswer = useCallback(async (opts: {
    sessionId: string
    turnId: string
    query: string
    domains: string[]
    autoNarrow: { domain: string } | null
    boostDomain?: string
  }) => {
    const { sessionId, turnId, query: qtext, domains: tdoms, autoNarrow, boostDomain } = opts
    runStageAnimation()
    try {
      const start = await askAnswer({ query: qtext, domains: tdoms, level: 'qa', top_k: 10, threshold: 0.6, boost_domain: boostDomain })
      // trace_ids 即时就绪（retrieving 态）→ 右栏可立即凭此渲染各域占位并逐轮更新
      updateTurn(sessionId, turnId, {
        citations: start.citations || [],
        streaming: true,
        effective_domains: tdoms,
        auto_narrow: autoNarrow,
        trace_ids: start.trace_ids || [],
        liveTraces: {},
        count_shortcut: start.status === 'count',
        retrieval_params: { level: 'qa', top_k: 10, threshold: 0.6, boost_domain: boostDomain },
      })
      // 计数短路（status==='count'）非问答语义，不触发大模型直答
      const isCount = start.status === 'count'
      // 直答为最后一步：直答结束（onDone）才真正收尾动画与 loading。
      // 仅计数短路/无直答路径在 RAG 结束时立即收尾。
      const finishAll = () => { stopStageAnimation(); setLoading(false) }
      // 旧后端兼容：no_evidence 时 session_id 为空
      if (!start.session_id) {
        updateTurn(sessionId, turnId, { streaming: false, answer: '知识库未命中相关证据，无生成回答。', final: null, no_evidence: true })
        runDirectAnswer(sessionId, turnId, qtext, finishAll)
        return
      }
      // 流式拉取（按 event 分发：trace 逐轮实时 / citations 证据下发 / no_evidence / token）
      const sid = start.session_id
      let off = 0
      let acc = ''
      const liveTraces: Record<string, import('../types/api').RagTrace> = {}
      const poll = async () => {
        try {
          const d = await fetchAnswerStream(sid, off)
          off = d.next_offset
          for (const c of d.chunks) {
            const ev = c.event
            if (ev === 'trace' && c.domain && c.trace) {
              liveTraces[c.domain] = c.trace
              updateTurn(sessionId, turnId, { liveTraces: { ...liveTraces } })
            } else if (ev === 'citations') {
              updateTurn(sessionId, turnId, { citations: c.citations || [] })
            } else if (ev === 'no_evidence') {
              updateTurn(sessionId, turnId, { streaming: false, answer: '知识库未命中相关证据，无生成回答。', final: null, no_evidence: true })
              runDirectAnswer(sessionId, turnId, qtext, finishAll)
              return
            } else if (c.text) {
              // token（无 event 或 event='token'）
              acc += c.text
              updateTurn(sessionId, turnId, { answer: acc })
            }
          }
          if (d.finished) {
            updateTurn(sessionId, turnId, { streaming: false, final: d.final || null })
            fetchAnswerTrace(sid).then((t) => updateTurn(sessionId, turnId, { trace: t })).catch(() => {})
            if (isCount) {
              // 计数短路：无直答，立即收尾
              finishAll()
            } else {
              // ⑧大模型直答为最后一步：动画/loading 延续至直答结束
              runDirectAnswer(sessionId, turnId, qtext, finishAll)
            }
            return
          }
          setTimeout(poll, 1500)
        } catch {
          updateTurn(sessionId, turnId, { streaming: false })
          finishAll()
        }
      }
      poll()
    } catch {
      updateTurn(sessionId, turnId, { streaming: false, answer: '检索失败，请检查后端服务。' })
      stopStageAnimation()
      setLoading(false)
    }
  }, [runStageAnimation, stopStageAnimation, updateTurn, runDirectAnswer])

  const onSubmit = useCallback(async () => {
    const q = query.trim()
    if (!q || loading) return
    const allDomains = domains.map((d) => d.domain)
    const availableDomains = selectedDomains.length > 0 ? selectedDomains : allDomains
    if (availableDomains.length === 0) {
      message.warning('暂无可用领域，请先在管理台入库语料后再提问')
      return
    }
    setQuery('')
    setLoading(true)
    // 续问策略：当前有活动会话则追加一轮；否则新建空白会话再追加首轮。只有“新建会话”按钮会另起新会话。
    let session: Session
    let turnId: string
    if (active && !activeLast?.streaming) {
      session = active
      turnId = appendTurn(active.id, q)
    } else {
      const freshId = newSession()
      turnId = appendTurn(freshId, q)
      session = { id: freshId, ts: Date.now(), turns: [], pinned: false }
    }

    // 追问改写 + 领域检测：每次都调，复用同一次 LLM 调用（不增加额外往返）。
    // 历史只带最近一轮（完成态）；首轮或无上文则空历史。拿不准时 detected_domain=null。
    let effectiveQuery = q
    let detectedDomain: string | null = null
    let domainConfidence: 'high' | 'low' | null = null
    let isFollowup = false
    const prevTurn = session.turns[session.turns.length - 1]
    const history = prevTurn && prevTurn.answer && !prevTurn.streaming
      ? [{ query: prevTurn.query, answer: prevTurn.answer.length > 600 ? prevTurn.answer.slice(0, 600) + '…' : prevTurn.answer }]
      : []
    const reformT0 = Date.now()
    const reform = await reformulateQuery({ query: q, history })
    const reformulateMs = Date.now() - reformT0
    if (reform) {
      if (reform.query && reform.query.trim()) effectiveQuery = reform.query.trim()
      detectedDomain = reform.detected_domain ?? null
      domainConfidence = reform.domain_confidence ?? null
      isFollowup = !!reform.is_followup
    }

    // 领域决策（优先级）：用户显式选择 > 高置信单领域自动收窄 > 低置信全领域加权
    let targetDomains: string[]
    let autoNarrow: { domain: string } | null = null
    let boostDomain: string | undefined
    if (selectedDomains.length > 0) {
      // 用户显式选了领域：永远尊重，绝不覆盖
      targetDomains = selectedDomains
    } else if (detectedDomain && domainConfidence === 'high' && allDomains.includes(detectedDomain)) {
      // 默认全领域 + 高置信单领域：自动收窄到该领域
      targetDomains = [detectedDomain]
      autoNarrow = { domain: detectedDomain }
    } else {
      // 默认全领域 + 低置信/可能跨域：全领域检索，检测到的领域作重排加权（后端可选，未实现时等价于普通全领域）
      targetDomains = allDomains
      boostDomain = detectedDomain && domainConfidence === 'low' && allDomains.includes(detectedDomain) ? detectedDomain : undefined
    }

    // 记录本轮的领域决策与改写信息，供“改为全领域重检”与检索链路面板（完整流水线）追溯
    updateTurn(session.id, turnId, {
      effective_query: effectiveQuery,
      effective_domains: targetDomains,
      auto_narrow: autoNarrow,
      user_selected_domains: selectedDomains,
      reformulate: {
        effective_query: effectiveQuery,
        is_followup: isFollowup,
        detected_domain: detectedDomain,
        domain_confidence: domainConfidence,
        ms: reformulateMs,
      },
    })

    runAnswer({ sessionId: session.id, turnId, query: effectiveQuery, domains: targetDomains, autoNarrow, boostDomain })
  }, [query, loading, domains, selectedDomains, active, activeLast, appendTurn, updateTurn, newSession, runAnswer])

  // “改为全领域重检”：在原轮上重置并以全领域重新检索/生成（取消自动收窄标注）
  const redoAllDomains = useCallback(async (turnId: string) => {
    if (!active || loading) return
    const turn = active.turns.find((t) => t.id === turnId)
    if (!turn) return
    const allDomains = domains.map((d) => d.domain)
    if (allDomains.length === 0) {
      message.warning('暂无可用领域')
      return
    }
    setLoading(true)
    updateTurn(active.id, turnId, {
      answer: '', citations: [], final: null, trace: null,
      streaming: true, auto_narrow: null, effective_domains: allDomains,
      directAnswer: '', directStreaming: false, directError: undefined, directSessionId: undefined,
    })
    const queryText = turn.effective_query || turn.query
    runAnswer({ sessionId: active.id, turnId, query: queryText, domains: allDomains, autoNarrow: null })
  }, [active, loading, domains, updateTurn, runAnswer])

  const onTextSelect = useCallback((e: React.MouseEvent) => {
    const sel = window.getSelection()
    const text = sel?.toString().trim()
    if (text && text.length > 0) {
      setRadial({ x: e.clientX, y: e.clientY, text })
    }
  }, [])

  const onRadialAction = useCallback((key: string, text: string) => {
    if (key === 'reask' || key === 'search') {
      setQuery(text)
    } else if (key === 'pin' && active) {
      togglePin(active.id)
    }
    // 'chart'：右侧 3D 看板已常驻，此处仅提示
  }, [active, togglePin])

  return (
    <div ref={scrollRef} onScroll={onScroll} className="relative h-full w-full overflow-y-auto scroll-area">
      {/* 背景星点层（fixed：随视口常驻，不随内容滚动） */}
      <div
        className="fixed inset-0 pointer-events-none opacity-40 z-0"
        style={{
          background:
            'radial-gradient(circle at 20% 30%, rgba(34,211,238,0.10), transparent 40%), radial-gradient(circle at 80% 70%, rgba(52,211,153,0.10), transparent 40%)',
        }}
      />

      {/* 双翼布局：左文本流 + 右 3D 看板（in-flow，内容超出时由根容器纵向滚动） */}
      <div className="relative z-10 flex w-full min-h-full">
        {/* 左翼：文本流（看板展开时收窄至 1/2，自动隐藏时铺满全宽） */}
        <div className={`min-h-full transition-all duration-500 ${isChatting && twinOpen ? 'w-1/2 border-r border-slate-200' : 'w-full'}`}>
          {isChatting ? (
            <ChatFlow
              session={active}
              onPin={togglePin}
              onTextSelect={onTextSelect}
              onCitationClick={() => {}}
              lastQuestionRef={lastQuestionRef}
              onRedoAllDomains={redoAllDomains}
            />
          ) : (
            <div className="min-h-full" />
          )}
        </div>
        {/* 右翼：3D 数据看板（默认向右自动隐藏；twinOpen 时展开常驻） */}
        <div className={`transition-all duration-500 self-start ${isChatting && twinOpen ? 'w-1/2 sticky top-0 h-[calc(100vh-4rem)]' : 'w-0 overflow-hidden'}`}>
          <div className="h-full p-4">
            <div className="h-full neon-glass">
              <div className="neon-inner h-full flex flex-col">
                <div className="flex items-center justify-between px-4 py-2 border-b border-slate-200">
                  <span className="mono text-[13px] text-cyan-600">3D DATA TWIN · 领域文件分布</span>
                  <div className="flex items-center gap-2">
                    <span className="mono text-xs text-slate-600">{domains.length} DOMAINS</span>
                    <button
                      onClick={() => setTwinOpen(false)}
                      title="收起看板"
                      className="flex items-center justify-center w-6 h-6 rounded text-slate-500 hover:text-cyan-600 hover:bg-cyan-400/10 transition-colors"
                    >
                      <PanelRightClose size={15} />
                    </button>
                  </div>
                </div>
                <div className="flex-1 min-h-0">
                  <DataDashboard domains={domains} onNodeClick={() => {}} />
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* 看板自动隐藏时的右侧展开把手（fixed：常驻视口右边缘，点击展开） */}
      <AnimatePresence>
        {isChatting && !twinOpen && (
          <motion.button
            initial={{ opacity: 0, x: 20 }}
            animate={{ opacity: 1, x: 0 }}
            exit={{ opacity: 0, x: 20 }}
            transition={{ duration: 0.3 }}
            onClick={() => setTwinOpen(true)}
            title="展开 3D 数据看板"
            className="fixed top-1/2 right-0 -translate-y-1/2 z-30 flex flex-col items-center gap-2 neon-glass rounded-l-lg rounded-r-none px-1.5 py-3 group"
          >
            <PanelRightOpen size={16} className="text-cyan-600" />
            <span className="mono text-[10px] text-slate-600 [writing-mode:vertical-rl] tracking-widest">领域文件分布</span>
          </motion.button>
        )}
      </AnimatePresence>

      {/* 液体过渡输入框（fixed：始终贴视口，不随内容滚走） */}
      <SpotlightInput
        isChatting={isChatting}
        value={query}
        onChange={setQuery}
        onSubmit={onSubmit}
        loading={loading}
        domains={domains.map((d) => d.domain)}
        selectedDomains={selectedDomains}
        onSelectedDomainsChange={setSelectedDomains}
        onNewSession={newSession}
        twinOpen={twinOpen}
      />

      {/* 思考拓扑 3D（loading 时浮现）：居中于结果区+链路区整体（左翼 ChatFlow 宽度的中心） */}
      <AnimatePresence>
        {loading && isChatting && (
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            // twinOpen 时左翼占 1/2 视口（中心 25%）；否则铺满（中心 50%）
            className="fixed top-1/2 -translate-x-1/2 -translate-y-1/2 w-[680px] h-[460px] pointer-events-none z-20"
            style={{ left: twinOpen ? '25%' : '50%' }}
          >
            <ThinkingTopology active={loading} stage={stage} />
          </motion.div>
        )}
      </AnimatePresence>

      {/* 选中文本环形菜单 */}
      <RadialMenu position={radial} onAction={onRadialAction} onClose={() => setRadial(null)} />

      {/* 空状态引导（未对话时） */}
      {!isChatting && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          transition={{ delay: 0.5 }}
          className="fixed bottom-20 left-1/2 -translate-x-1/2 flex items-center gap-2 mono text-[11px] text-slate-600 z-30"
        >
          <Sparkles size={13} className="text-cyan-700" />
          输入问题开启智能问答 · 选中文字唤起快捷环 · 实时回放检索链路
        </motion.div>
      )}
    </div>
  )
}