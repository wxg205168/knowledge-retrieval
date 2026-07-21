import { apiClient } from './client'
import type { SimilarData } from '../types/api'

export interface SimilarParams {
  mode: 'filename' | 'content'
  file_name?: string
  content?: string
  is_base64?: boolean
  domains?: string[]
  threshold?: number
  rerank?: boolean
  top_k_per_domain?: number
}

export const detectSimilar = (params: SimilarParams) =>
  apiClient.post<SimilarData>('/api/v1/knowledge/similar', params as unknown as Record<string, unknown>)