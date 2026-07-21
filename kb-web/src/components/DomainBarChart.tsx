import ReactECharts from 'echarts-for-react'
import type { DomainStat } from '../types/api'
import { tokens } from '../theme/tokens'
import { domainLabel } from '../domain-labels'

interface Props {
  domains: DomainStat[]
  height?: number | string
}

// 业务领域文件量柱形图（竖向 column）
export default function DomainBarChart({ domains, height = 320 }: Props) {
  const sorted = [...domains].sort((a, b) => b.file_count - a.file_count).slice(0, 15)
  const names = sorted.map((d) => domainLabel(d.domain))
  const counts = sorted.map((d) => d.file_count)

  const option = {
    grid: { left: 8, right: 16, top: 28, bottom: 8, containLabel: true },
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      formatter: (p: { name: string; value: number; dataIndex: number }) => {
        const d = sorted[p.dataIndex]
        return `${p.name}<br/>文件数: ${p.value}<br/>切片数: ${d?.chunk_count ?? 0}`
      },
    },
    xAxis: {
      type: 'category',
      data: names,
      axisLine: { lineStyle: { color: 'rgba(47,107,255,0.2)' } },
      axisTick: { show: false },
      axisLabel: { color: tokens.text, fontSize: 13, interval: 0, rotate: names.length > 8 ? 28 : 0 },
    },
    yAxis: {
      type: 'value',
      splitLine: { lineStyle: { color: 'rgba(47,107,255,0.08)' } },
      axisLabel: { color: tokens.textSecondary, fontSize: 13 },
    },
    series: [
      {
        type: 'bar',
        data: counts,
        barMinWidth: 28,
        barMaxWidth: 72,
        barCategoryGap: '30%',
        itemStyle: {
          borderRadius: [8, 8, 0, 0],
          color: {
            type: 'linear',
            x: 0,
            y: 0,
            x2: 0,
            y2: 1,
            colorStops: [
              { offset: 0, color: tokens.primary },
              { offset: 1, color: tokens.primaryLight },
            ],
          },
        },
        label: { show: true, position: 'top', color: tokens.textSecondary, fontSize: 13 },
      },
    ],
  }

  if (!sorted.length) {
    return (
      <div
        style={{
          height,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          color: tokens.textSecondary,
        }}
      >
        暂无领域数据
      </div>
    )
  }

  return <ReactECharts option={option} style={{ height }} notMerge />
}