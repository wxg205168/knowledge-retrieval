import ReactECharts from 'echarts-for-react'
import type { DomainStat } from '../types/api'
import { tokens } from '../theme/tokens'
import { domainLabel } from '../domain-labels'

interface Props {
  domains: DomainStat[]
  height?: number
}

export default function DomainTreemap({ domains, height = 360 }: Props) {
  const data = domains
    .filter((d) => d.file_count > 0)
    .map((d) => ({ name: domainLabel(d.domain), value: d.file_count, chunk: d.chunk_count }))

  const option = {
    tooltip: {
      formatter: (p: { name: string; value: number; data: { chunk: number } }) =>
        `${p.name}<br/>文件数: ${p.value}<br/>切片数: ${p.data?.chunk ?? 0}`,
    },
    series: [
      {
        type: 'treemap',
        roam: false,
        nodeClick: false,
        breadcrumb: { show: false },
        width: '100%',
        height: '100%',
        label: {
          show: true,
          formatter: (p: { name: string; value: number }) => `${p.name}\n${p.value} 文件`,
          color: '#fff',
          fontSize: 15,
          fontWeight: 600,
        },
        itemStyle: { borderColor: 'rgba(255,255,255,0.7)', borderWidth: 2, gapWidth: 2, shadowBlur: 10, shadowColor: 'rgba(47,107,255,0.25)' },
        emphasis: {
          itemStyle: { shadowBlur: 28, shadowColor: 'rgba(47,107,255,0.5)', borderColor: '#fff', borderWidth: 3 },
          label: { fontSize: 17, fontWeight: 800 },
        },
        data,
        levels: [{ itemStyle: { borderColor: '#fff', borderWidth: 2, gapWidth: 2 } }],
        color: tokens.chartColors,
      },
    ],
    color: tokens.chartColors,
  }

  if (!data.length) {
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