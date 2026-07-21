import { apiClient } from './client'
import type { RawListData, RawDeleteResult } from '../types/api'

export const listRawFiles = (domain?: string) =>
  apiClient.get<RawListData>(`/api/v1/knowledge/raw/list${domain ? `?domain=${encodeURIComponent(domain)}` : ''}`)

export const deleteRawCascade = (domain: string, doc_id: string) =>
  apiClient.post<RawDeleteResult>('/api/v1/knowledge/raw/delete', { domain, doc_id })

// 下载直链（浏览器直接打开，由后端解密并以 attachment 返回）
export const rawDownloadUrl = (domain: string, doc_id: string) =>
  `${(import.meta.env.VITE_API_BASE || '').replace(/\/$/, '')}/api/v1/knowledge/raw/${encodeURIComponent(domain)}/${encodeURIComponent(doc_id)}`