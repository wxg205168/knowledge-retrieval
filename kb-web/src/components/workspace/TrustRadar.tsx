import ReactECharts from 'echarts-for-react'
import type { Turn } from './types'

interface Props {
  turn: Turn
}

// 多维权威度雷达：行业匹配 / 官方白皮书 / 内部库匹配 / 学术关联 / 引用覆盖
// 由 citations score 分布与 audit 派生
export default function TrustRadar({ turn }: Props) {
  const cites = turn.citations || []
  const scores = cites.map((c) => c.score || 0)
  const avg = scores.length ? scores.reduce((a, b) => a + b, 0) / scores.length : 0
  const max = scores.length ? Math.max(...scores) : 0
  const min = scores.length ? Math.min(...scores) : 0
  const coverage = turn.final?.audit?.cited_indices?.length ?? 0
  const valid = turn.final?.audit?.valid_count ?? 0
  const unsupported = turn.final?.audit?.unsupported_count ?? 0

  // 五维 0~100
  const dims = [
    { name: '行业匹配', value: Math.round(avg * 100) },
    { name: '内部库匹配', value: Math.round(((max + avg) / 2) * 100) },
    { name: '官方权威度', value: Math.round(max * 100) },
    { name: '引用覆盖', value: Math.min(100, Math.round((coverage / Math.max(1, cites.length)) * 100)) },
    { name: '忠实度', value: Math.round((valid / Math.max(1, valid + unsupported)) * 100) },
    { name: '置信稳定', value: Math.round((1 - (max - min)) * 100) },
  ]

  const option = {
    backgroundColor: 'transparent',
    radar: {
      indicator: dims.map((d) => ({ name: d.name, max: 100 })),
      radius: '62%',
      axisName: { color: '#475569', fontSize: 10 },
      splitLine: { lineStyle: { color: 'rgba(148,163,184,0.2)' } },
      splitArea: { areaStyle: { color: ['rgba(34,211,238,0.03)', 'rgba(34,211,238,0.06)'] } },
      axisLine: { lineStyle: { color: 'rgba(148,163,184,0.2)' } },
    },
    series: [
      {
        type: 'radar',
        data: [
          {
            value: dims.map((d) => d.value),
            name: '权威度',
            areaStyle: { color: 'rgba(34,211,238,0.25)' },
            lineStyle: { color: '#22d3ee', width: 2 },
            itemStyle: { color: '#22d3ee' },
          },
        ],
      },
    ],
  }

  return (
    <div className="w-full h-full">
      <ReactECharts option={option} style={{ height: '100%', width: '100%' }} notMerge />
    </div>
  )
}