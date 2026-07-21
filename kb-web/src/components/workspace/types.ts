import type { AnswerCitation, AnswerFinal, AnswerTrace, RagTrace } from '../../types/api'

// 一轮问答：用户问题 + AI 回答 + 证据 + 信度 + 链路
export interface Turn {
  id: string
  query: string               // 用户原始输入（UI 展示用）
  ts: number
  answer: string
  streaming: boolean
  citations: AnswerCitation[]
  final?: AnswerFinal | null
  trace?: AnswerTrace | null
  // —— 领域自动收窄相关（内部用，不展示给用户原文）——
  effective_query?: string            // 实际发给后端检索的问题（追问改写后；首轮≈query）
  effective_domains?: string[]        // 实际检索的领域（可追溯：检索链路面板/重检用）
  auto_narrow?: { domain: string } | null  // 非空=本次被自动收窄到该领域（默认全领域+高置信单领域时）
  user_selected_domains?: string[]    // 用户当时显式选中的领域（空=默认全领域）
  // —— 大模型直答（不检索知识库，RAG 完成后顺序触发）——
  directAnswer: string                // 直答正文（流式累加）
  directStreaming: boolean            // 直答是否进行中
  directSessionId?: string            // 直答独立 session_id（轮询 /answer/stream 用）
  directError?: string                // 直答失败信息
  // —— 检索链路逐轮实时（/answer 返回 trace_ids 即就绪，trace 事件逐轮回填 liveTraces）——
  trace_ids?: string[]                // 各域 trace_id（"domain::tid"），即时就绪
  liveTraces?: Record<string, RagTrace>  // 各域当前 trace 快照（按 domain 索引，逐轮更新）
  // —— 完整流水线时间线（提问→最终展示）所需的外层步骤记录 ——
  reformulate?: {
    effective_query: string            // 改写后的独立完整问题（与 query 一致时=未改写）
    is_followup: boolean               // 是否判定为承接上文的追问
    detected_domain: string | null     // 检测到的最相关领域；null=拿不准/可能跨域
    domain_confidence: 'high' | 'low' | null  // 领域检测置信度
    ms?: number                        // 改写+检测 LLM 调用耗时
  }
  directMs?: number                    // 大模型直答耗时（流式起止差）
  count_shortcut?: boolean             // 计数短路（非问答语义，不触发直答，信度段无审计）
  no_evidence?: boolean                // 知识库未命中（无生成回答，跳过生成/信度，仍触发直答）
  retrieval_params?: {                 // 检索入参（阶段④展示用）
    level: string
    top_k: number
    threshold: number
    boost_domain?: string
  }
}

// 会话（多轮对话），驱动 IconStream / TimelineRail / ChatFlow / CanvasBoard
export interface Session {
  id: string
  ts: number
  turns: Turn[]
  pinned: boolean
}

// 最近一轮（预览/当前焦点用）；无轮次时返回 undefined
export function lastTurn(s: Session): Turn | undefined {
  return s.turns[s.turns.length - 1]
}

// 会话预览文案：取最近一轮的问题，空会话返回空串
export function sessionQuery(s: Session): string {
  return lastTurn(s)?.query ?? ''
}

// 全部引用数（跨轮累加）
export function sessionCitationCount(s: Session): number {
  return s.turns.reduce((n, t) => n + t.citations.length, 0)
}

// 画布节点（Pin 的卡片）
export interface CanvasNodeData {
  sessionId: string
  query: string
  answer: string
  score: number
}

export const LS_KEY = 'kb-workspace-sessions-v1'

// localStorage 持久化（仅存完成态，省略 streaming）
export function loadSessions(): Session[] {
  try {
    const raw = localStorage.getItem(LS_KEY)
    if (!raw) return []
    const arr = JSON.parse(raw) as Session[]
    // 旧结构（单轮顶层 query/answer/...）迁移为多轮 turns
    const migrated = arr.map((s: any) => {
      if (Array.isArray(s.turns)) {
        return {
          ...s,
          turns: s.turns.map((t: any) => ({
            ...t,
            streaming: false,
            directStreaming: false,
            trace_ids: t.trace_ids ?? (t.trace?.trace_ids ?? []),
            liveTraces: t.liveTraces ?? {},
          })),
        }
      }
      const turn: Turn = {
        id: `t_${(s.id || '').replace('s_', 't_')}`,
        query: s.query ?? '',
        ts: s.ts ?? Date.now(),
        answer: s.answer ?? '',
        streaming: false,
        citations: s.citations ?? [],
        final: s.final ?? null,
        trace: s.trace ?? null,
        directAnswer: s.directAnswer ?? '',
        directStreaming: false,
        trace_ids: s.trace?.trace_ids ?? [],
        liveTraces: {},
      }
      return {
        id: s.id,
        ts: s.ts ?? Date.now(),
        turns: s.query || s.answer ? [turn] : [],
        pinned: !!s.pinned,
      }
    })
    return migrated
  } catch {
    return []
  }
}

export function saveSessions(s: Session[]) {
  try {
    const slim = s.map((x) => ({
      ...x,
      turns: x.turns.map((t) => ({
        ...t,
        streaming: false,
        directStreaming: false,
        // liveTraces 体积较大且可凭 trace_ids 重新拉取，持久化时丢弃以保持 localStorage 精简
        liveTraces: {},
      })),
    }))
    localStorage.setItem(LS_KEY, JSON.stringify(slim))
  } catch {
    /* ignore */
  }
}

// 信度综合评分：未引用句越少越高
export function trustScore(final?: AnswerFinal | null): number {
  if (!final) return 0
  const audit = final.audit
  const valid = audit?.valid_count ?? 0
  const unsupported = audit?.unsupported_count ?? 0
  const total = valid + unsupported
  if (total <= 0) return 0
  return Math.max(0, Math.min(1, 1 - unsupported / total))
}