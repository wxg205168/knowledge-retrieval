import { apiClient } from './client'
import type { AnswerStart, AnswerStream, AnswerTrace, DirectAnswerStart } from '../types/api'

export interface AnswerParams {
  query: string
  domains: string[]
  level?: 'chunk' | 'segment' | 'qa'
  top_k?: number
  threshold?: number
  // 低置信/可能跨域时，把检测到的领域作重排加权（非硬过滤）；后端未实现时忽略该字段，等价于普通全领域检索
  boost_domain?: string
}

// 发起智能问答：同步检索返回 citations + session_id，回答随后经 stream 流式拉取
export const askAnswer = (params: AnswerParams) =>
  apiClient.post<AnswerStart>('/api/v1/knowledge/answer', {
    query: params.query,
    domains: params.domains,
    level: params.level ?? 'qa',
    top_k: params.top_k ?? 10,
    threshold: params.threshold ?? 0.6,
    ...(params.boost_domain ? { boost_domain: params.boost_domain } : {}),
  })

// 追问改写 + 领域检测：判断当前问题是否承接上文（是则补全为独立完整问题），
// 并顺带检测问题最相关的业务领域（拿不准返回 null）。两者复用同一次 LLM 调用，不增加额外往返。
// 接口未实现/出错时前端静默回退到原始问题、不收窄，不报错、不阻塞。
export interface ReformulateParams {
  query: string
  history?: { query: string; answer: string }[]
}

export interface ReformulateResponse {
  query: string                 // 改写后的独立完整问题（独立问题时与原始 query 一致）
  is_followup: boolean          // 是否判定为承接上文
  detected_domain?: string | null   // 检测到的问题最相关领域；null=拿不准/可能跨域
  domain_confidence?: 'high' | 'low' | null  // 领域检测置信度：high=明显单领域；low=弱倾向；null=未判定
}

export const reformulateQuery = (params: ReformulateParams) =>
  apiClient.postSilent<ReformulateResponse | null>('/api/v1/knowledge/answer/reformulate', {
    query: params.query,
    history: params.history ?? [],
  })

// 增量拉取回答流（token 片段 + finished + final）
export const fetchAnswerStream = (sessionId: string, offset: number) =>
  apiClient.get<AnswerStream>(
    `/api/v1/knowledge/answer/stream?session_id=${encodeURIComponent(sessionId)}&offset=${offset}`,
  )

// 取智能问答合并 trace（各域 trace_ids + generation 段），生成完成后才持久化，故需在流式结束后取
export const fetchAnswerTrace = (sessionId: string) =>
  apiClient.get<AnswerTrace | null>(
    `/api/v1/knowledge/answer/trace?session_id=${encodeURIComponent(sessionId)}`,
  )

// 大模型直答：不检索知识库，由 LLM 直接处理用户问题。返回独立 session_id，
// 随后用同一 fetchAnswerStream 轮询拉取 token 片段（与 RAG 复用 /answer/stream）
export const askDirectAnswer = (query: string) =>
  apiClient.post<DirectAnswerStart>('/api/v1/knowledge/answer/direct', { query })