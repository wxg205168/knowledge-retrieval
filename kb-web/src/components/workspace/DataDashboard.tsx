import { useEffect, useMemo, useRef } from 'react'
import ReactECharts from 'echarts-for-react'
import 'echarts-gl'
import type { DomainStat } from '../../types/api'
import { domainLabel } from '../../domain-labels'
import { tokens } from '../../theme/tokens'

interface Props {
  domains: DomainStat[]
  onNodeClick?: (domain: string) => void
}

// 右侧 3D 数据看板：领域文件量 3D 柱状 + 文件星云散点
//
// 关键：x 轴用 category（每个领域一个类别槽位），柱子和星云都按类别下标定位，
// 槽位之间天然隔离、绝不重叠；每个领域的星云在 y-z 平面围绕柱子展开成云柱。
// （value 轴 + 单 scatter3D 的写法会让浮点坐标塌缩、多团星云叠在一起，已弃用）
export default function DataDashboard({ domains, onNodeClick }: Props) {
  const ref = useRef<ReactECharts>(null)
  const data = useMemo(
    () => [...domains].sort((a, b) => b.file_count - a.file_count).slice(0, 12),
    [domains],
  )

  // 全部 useMemo 在 [data] 上，避免父组件频繁 re-render（loading 每 1.4s、流式更新）
  // 导致 Math.random 重摇、星云点乱跳。只有 domains 真正变化时才重新生成。
  const { option } = useMemo(() => {
    const maxV = Math.max(1, ...data.map((d) => d.file_count))
    const categories = data.map((d) => domainLabel(d.domain))

    // 柱状：每个领域一根，x=类别下标，y=0，z=文件数
    const barData = data.map((d, i) => [i, 0, d.file_count, d.domain])

    // 每个领域一个独立 scatter3D series：x 锁定在自己的类别槽位 i，
    // 在 y-z 平面内围绕柱子散开成云柱（y 横向 ±1.1 包裹柱子，z 沿柱子高度散布）。
    const scatterSeries = data.map((d, i) => {
      const color = tokens.chartColors[i % tokens.chartColors.length]
      const npts = Math.min(40, Math.max(12, d.file_count))
      const pts = Array.from({ length: npts }, () => {
        const angle = Math.random() * Math.PI * 2
        const r = 0.2 + Math.random() * 0.9
        return [
          i, // x：固定在自己的类别槽位
          Math.cos(angle) * r * 1.1, // y：横向展开，围绕柱子
          Math.random() * d.file_count * 0.95, // z：沿柱子高度散布
          d.domain,
        ]
      })
      return {
        type: 'scatter3D',
        name: domainLabel(d.domain),
        data: pts,
        symbolSize: 6,
        itemStyle: { color, opacity: 0.5 },
      }
    })

    const option = {
      textStyle: { color: '#475569' },
      tooltip: {
        backgroundColor: 'rgba(255,255,255,0.92)',
        borderColor: tokens.line,
        textStyle: { color: '#1e293b' },
        formatter: (p: { value: [number, number, number, string] }) => {
          if (!p.value || !p.value[3]) return ''
          return `${domainLabel(p.value[3])}<br/>文件数: ${p.value[2]}`
        },
      },
      xAxis3D: {
        type: 'category',
        data: categories,
        axisLabel: { color: '#475569', fontSize: 11, interval: 0 },
        axisLine: { lineStyle: { color: 'rgba(148,163,184,0.3)' } },
        splitLine: { lineStyle: { color: 'rgba(148,163,184,0.08)' } },
      },
      yAxis3D: {
        type: 'value', min: -1.6, max: 1.6,
        axisLabel: { show: false },
        axisLine: { lineStyle: { color: 'rgba(148,163,184,0.3)' } },
      },
      zAxis3D: {
        type: 'value', name: '文件数',
        nameLocation: 'middle',
        nameGap: 28,
        nameTextStyle: { color: '#475569' },
        axisLabel: { color: '#475569' },
        axisLine: { lineStyle: { color: 'rgba(148,163,184,0.3)' } },
      },
      grid3D: {
        show: true,
        boxWidth: 245,
        boxDepth: 72,
        boxHeight: 150,
        // 底部留更大边距，把整个 3D 柱形图整体上移
        bottom: 80,
        environment: 'auto',
        // alpha 偏大（更俯视）让 x-y 平面展开更充分；自动旋转展示各领域。
        // beta=45 + boxDepth 适中：让 x、y、z 三轴在屏幕上呈清晰的立体直角。
        viewControl: {
          autoRotate: true,
          autoRotateSpeed: 4,
          autoRotateAfterStill: 0,
          distance: 460,
          alpha: 25,
          beta: 45,
        },
        light: { main: { intensity: 1.2, shadow: false }, ambient: { intensity: 0.4 } },
        axisLine: { lineStyle: { color: 'rgba(148,163,184,0.25)' } },
        splitLine: { lineStyle: { color: 'rgba(148,163,184,0.08)' } },
        splitArea: { show: false },
      },
      series: [
        {
          type: 'bar3D',
          data: barData,
          shading: 'lambert',
          // 柱子截面比默认稍粗一点
          barSize: 40,
          label: { show: false },
          itemStyle: {
            color: (p: { value: [number, number, number] }) => tokens.chartColors[p.value[0] % tokens.chartColors.length],
            opacity: 0.85,
          },
          emphasis: { label: { show: true, color: '#0891b2', fontSize: 13 }, itemStyle: { opacity: 1 } },
        },
        ...scatterSeries,
      ],
    }
    return { option }
  }, [data])

  useEffect(() => {
    const inst = ref.current?.getEchartsInstance()
    if (!inst) return
    const handler = (p: { componentType: string; seriesType?: string; seriesIndex?: number; value?: unknown }) => {
      if (p.componentType !== 'series') return
      let idx = -1
      if (p.seriesType === 'bar3D') {
        idx = (p.value as [number, number, number])[0]
      } else if (p.seriesType === 'scatter3D') {
        // bar3D 是 series 0，scatter 系列 从 1 开始
        idx = (p.seriesIndex ?? 0) - 1
      }
      const d = data[idx]
      if (d) onNodeClick?.(d.domain)
    }
    inst.on('click', handler)
    return () => {
      inst.off('click', handler)
    }
  }, [data, onNodeClick])

  if (!data.length) {
    return (
      <div className="h-full flex items-center justify-center mono text-xs text-slate-600">
        NO DOMAIN DATA
      </div>
    )
  }

  return (
    <div className="w-full h-full">
      <ReactECharts ref={ref} option={option} style={{ height: '100%', width: '100%' }} notMerge opts={{ renderer: 'webgl' } as never} />
    </div>
  )
}