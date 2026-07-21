import { apiClient } from './client'
import type { RagTrace } from '../types/api'

// 凭 trace_id 取 Agentic RAG 闭环的结构化链路（plan_history / rounds / final_count / elapsed_ms）
export const fetchRagTrace = (traceId: string) =>
  apiClient.post<RagTrace | null>('/plugin/rag/trace', { trace_id: traceId })