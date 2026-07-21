import { Checkbox, Slider } from 'antd'

interface Props {
  threshold: number
  onThresholdChange: (v: number) => void
}

export default function AiStrategyPicker({ threshold, onThresholdChange }: Props) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div>
        <div style={{ fontWeight: 600, marginBottom: 10 }}>AI 内容检索策略</div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 12 }}>
          <Checkbox checked disabled>
            语义检索
          </Checkbox>
        </div>
      </div>

      <div>
        <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 6 }}>
          <span style={{ fontWeight: 600 }}>相似阈值</span>
          <span style={{ color: '#2F6BFF', fontWeight: 700 }}>{Math.round(threshold * 100)}%</span>
        </div>
        <Slider
          min={0.3}
          max={0.99}
          step={0.01}
          value={threshold}
          onChange={onThresholdChange}
          tooltip={{ formatter: (v?: number) => `${Math.round((v ?? 0) * 100)}%` }}
        />
      </div>
    </div>
  )
}