import { apiClient } from './client'
import type { SearchResponse } from '../types/api'

export interface SearchParams {
  query: string
  mode: 'direct' | 'small_to_big' | 'hybrid' | 'agentic'
  domain: string
  level?: 'chunk' | 'segment' | 'qa'
  top_k?: number
  threshold?: number
  rerank?: boolean
  tags?: string[]
  K?: number
  M?: number
  N?: number
}

export const search = (params: SearchParams) => {
  const body: Record<string, unknown> = {
    query: params.query,
    mode: params.mode,
    domain: params.domain,
    top_k: params.top_k ?? 10,
    threshold: params.threshold ?? 0.6,
    rerank: params.rerank ?? false,
  }
  if (params.level) body.level = params.level
  if (params.tags && params.tags.length) body.filters = { tags: params.tags }
  if (params.K != null) body.K = params.K
  if (params.M != null) body.M = params.M
  if (params.N != null) body.N = params.N
  return apiClient.post<SearchResponse>('/api/v1/knowledge/enquire', body)
}