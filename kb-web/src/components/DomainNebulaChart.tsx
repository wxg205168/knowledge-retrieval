import ReactECharts from 'echarts-for-react'
import type { DomainStat } from '../types/api'
import { tokens } from '../theme/tokens'
import { domainLabel } from '../domain-labels'

interface Props {
  domains: DomainStat[]
  height?: number | string
}

// 星云地图：以力导向布局把各业务领域渲染为漂浮的发光气泡，气泡面积 ∝ 文件数
export default function DomainNebulaChart({ domains, height = 360 }: Props) {
  const sorted = [...domains].sort((a, b) => b.file_count - a.file_count).slice(0, 18)
  const max = Math.max(1, ...sorted.map((d) => d.file_count))
  const count = sorted.length

  // 自适应缩放：领域少时放大气泡（避免画面空旷），领域多时缩小（避免拥挤）
  const maxR = Math.round(Math.max(46, Math.min(92, 96 - count * 2.6)))
  const minR = Math.max(14, Math.round(maxR * 0.34))
  // 斥力适中即可：preventOverlap 已负责"不重叠"，斥力只需把气泡均匀撑开，
  // 太大会把气泡甩到画面外。引力相应回调，把气泡拉回中心、不溢出区域。
  const repulsion = Math.round(Math.max(maxR * 3, 220))
  const gravity = 0.16

  // 半径映射：文件数越多气泡越大，用平方根压缩量纲差异
  const radiusOf = (v: number) => {
    if (v <= 0) return minR
    const t = Math.sqrt(v) / Math.sqrt(max)
    return Math.round(minR + t * (maxR - minR))
  }
  // 标签字号随气泡半径自适应
  const labelSize = (r: number) => Math.max(13, Math.min(20, Math.round(r / 3)))

  const palette = tokens.chartColors
  const nodes = sorted.map((d, i) => {
    const color = palette[i % palette.length]
    const r = radiusOf(d.file_count)
    return {
      id: String(i),
      name: domainLabel(d.domain),
      value: d.file_count,
      chunk: d.chunk_count,
      symbolSize: r * 2,
      itemStyle: {
        color: {
          type: 'radial',
          x: 0.5,
          y: 0.5,
          r: 0.5,
          colorStops: [
            { offset: 0, color: 'rgba(255,255,255,0.9)' },
            { offset: 0.55, color },
            { offset: 1, color: color + 'AA' },
          ],
        },
        shadowBlur: 26,
        shadowColor: color + '88',
        borderColor: 'rgba(255,255,255,0.85)',
        borderWidth: 2,
      },
      label: {
        show: true,
        position: 'inside',
        align: 'center',
        verticalAlign: 'middle',
        color: '#1E2A44',
        fontWeight: 600,
        fontSize: labelSize(r),
        formatter: `{a|${domainLabel(d.domain)}}\n{b|${d.file_count}}`,
        rich: {
          a: { color: '#1E2A44', fontWeight: 700, fontSize: labelSize(r), lineHeight: 18, align: 'center' },
          b: { color: tokens.textSecondary, fontSize: 13, lineHeight: 14, align: 'center' },
        },
      },
    }
  })

  // 各气泡直径，供 force.preventOverlap 判断节点尺寸用（避免按默认小尺寸判断导致仍重叠）
  const diameters = nodes.map((n) => n.symbolSize)

  const option = {
    tooltip: {
      formatter: (p: {
        dataType: string
        name: string
        value: number
        data: { chunk: number }
      }) =>
        p.dataType === 'node'
          ? `${p.name}<br/>文件数: ${p.value}<br/>切片数: ${p.data?.chunk ?? 0}`
          : '',
    },
    series: [
      {
        type: 'graph',
        layout: 'force',
        roam: true,
        draggable: true,
        center: ['50%', '50%'],
        force: {
          repulsion,
          gravity,
          friction: 0.6,
          edgeLength: 0,
          layoutAnimation: true,
          // 关键：禁止节点重叠，并按真实气泡直径判断，彻底拉开各领域气泡
          preventOverlap: true,
          nodeSize: diameters,
          preventOverlapPadding: 12,
        },
        emphasis: {
          focus: 'adjacency',
          scale: 1.18,
          itemStyle: { shadowBlur: 40 },
          label: { show: true },
        },
        // 不画连线，纯漂浮气泡云
        links: [],
        data: nodes,
        top: 10,
        bottom: 10,
        left: 10,
        right: 10,
      },
    ],
  }

  if (!sorted.length || max <= 0) {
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

  return (
    <div style={{ position: 'relative', height }}>
      <div
        style={{
          position: 'absolute',
          inset: 0,
          background:
            'radial-gradient(circle at 30% 30%, rgba(47,107,255,0.06), transparent 60%), radial-gradient(circle at 70% 70%, rgba(122,184,255,0.08), transparent 60%)',
          filter: 'blur(6px)',
          pointerEvents: 'none',
        }}
      />
      <ReactECharts option={option} style={{ height, position: 'relative', zIndex: 1 }} notMerge />
    </div>
  )
}