import { message } from 'antd'
import type { ApiResult } from '../types/api'

const BASE = (import.meta.env.VITE_API_BASE || '').replace(/\/$/, '')

export class ApiError extends Error {
  status?: number
  constructor(msg: string, status?: number) {
    super(msg)
    this.status = status
  }
}

function parseBody(raw: unknown): ApiResult<unknown> {
  if (raw && typeof raw === 'object' && 'status' in raw) {
    return raw as ApiResult<unknown>
  }
  return { request_id: '', status: 0, message: '响应格式异常', data: raw }
}

export async function request<T>(path: string, opts: { method?: 'GET' | 'POST'; body?: unknown; silent?: boolean } = {}): Promise<T> {
  const url = `${BASE}${path}`
  const method = opts.method || 'GET'
  const silent = opts.silent ?? false
  const init: RequestInit = { method }
  // 仅在有 body 时设置 Content-Type，避免 GET 也触发 CORS 预检
  if (opts.body !== undefined) {
    init.headers = { 'Content-Type': 'application/json' }
    init.body = JSON.stringify(opts.body)
  }

  let resp: Response
  try {
    resp = await fetch(url, init)
  } catch (e) {
    const msg = `网络请求失败：${(e as Error).message}（请检查 VITE_API_BASE=${BASE}）`
    if (!silent) message.error(msg)
    throw new ApiError(msg)
  }

  let json: unknown
  try {
    json = await resp.json()
  } catch {
    const msg = `响应解析失败 HTTP ${resp.status}`
    if (!silent) message.error(msg)
    throw new ApiError(msg, resp.status)
  }

  const r = parseBody(json)
  // 后端两套成功码：plugin 系列用 1，api/v1 系列用 200
  if (r.status === 1 || r.status === 200) {
    return r.data as T
  }
  const msg = r.message || `请求失败 status=${r.status}`
  if (!silent) message.error(msg)
  throw new ApiError(msg, r.status)
}

// 静默请求：失败不弹 message.error，由调用方自行处理回退（用于可选能力，如追问改写）
export async function requestSilent<T>(path: string, opts: { method?: 'GET' | 'POST'; body?: unknown } = {}): Promise<T | null> {
  try {
    return await request<T>(path, { silent: true, ...opts })
  } catch {
    return null
  }
}

export const apiClient = {
  get: <T>(path: string) => request<T>(path, { method: 'GET' }),
  post: <T>(path: string, body?: unknown) => request<T>(path, { method: 'POST', body }),
  postSilent: <T>(path: string, body?: unknown) => requestSilent<T>(path, { method: 'POST', body }),
}