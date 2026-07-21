import { apiClient } from './client'
import type { DomainFile, DomainMeta } from '../types/api'

// 领域列表：返回元数据对象数组（code/name/desc），权威中文显示名来源
export const listDomains = () => apiClient.get<DomainMeta[]>('/api/v1/knowledge/domains')

export interface CreateDomainParams {
  code: string        // 领域代码（^[a-z0-9]+$，ES 索引/PG 表前缀）
  name: string        // 中文显示名
  desc?: string       // 领域描述（选填）
}

// 创建领域：把中文名/描述一起发后端持久化（旧 {domain} 字段后端仍兼容，但前端改用 {code,name,desc}）
export const createDomain = (params: CreateDomainParams) =>
  apiClient.post<{
    domain: string  // 旧字段，= code，保留兼容
    code: string
    name: string
    desc: string
    vector_store_initialized: boolean
    es_store_initialized: boolean
  }>('/api/v1/knowledge/domains/create', {
    code: params.code,
    name: params.name,
    desc: params.desc ?? '',
  })

// deleteDomain / listDomainFiles 不变（仍传 domain=code）
export const deleteDomain = (domain: string) =>
  apiClient.post<{ domain: string; vector_collections_dropped: string[] }>('/api/v1/knowledge/domains/delete', {
    domain,
  })

export const listDomainFiles = (domain: string) =>
  apiClient.post<DomainFile[]>('/api/v1/knowledge/domains/files', { domain })