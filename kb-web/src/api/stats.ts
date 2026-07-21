import { apiClient } from './client'
import type { StatsData } from '../types/api'

export const getStats = () => apiClient.get<StatsData>('/api/v1/knowledge/stats')