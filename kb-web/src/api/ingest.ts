import { apiClient } from './client'
import type { IngestAddResponse, IngestFile, TicketStatus, IngestLogLine } from '../types/api'

export const addKnowledge = (files: IngestFile[], notifyCallbackUrl?: string) =>
  apiClient.post<IngestAddResponse>('/api/v1/knowledge/add', {
    files,
    notify_callback_url: notifyCallbackUrl,
  })

export const queryTicketStatus = (ticket: string) =>
  apiClient.post<TicketStatus>('/api/v1/knowledge/add/task/status', { ticket })

export const queryFilesStatus = (ticket: string, fileIds: string[]) =>
  apiClient.post<
    { notify_file_id: string; status: string; file_name: string; message: string }[]
  >('/api/v1/knowledge/add/files/status', { ticket, file_ids: fileIds })

export const deleteKnowledge = (domain: string, filenames: string[], tags?: string[]) =>
  apiClient.post<{ deleted: number; es_deleted: number }>('/api/v1/knowledge/del', {
    domain,
    filenames,
    tags: tags || [],
  })

export const queryIngestLogs = (ticket: string, offset: number) =>
  apiClient.post<{ lines: IngestLogLine[]; next_offset: number; error?: string }>(
    '/api/v1/knowledge/add/logs',
    { ticket, offset },
  )