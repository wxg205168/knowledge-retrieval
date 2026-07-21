import type { ReactNode } from 'react'

interface Props {
  children: ReactNode
  className?: string
  style?: React.CSSProperties
  glow?: boolean
}

/**
 * 霓虹毛玻璃卡：1px 渐变边框 + backdrop-blur 深色内层。
 * 与 antd Card 解耦的纯样式容器，用于工作台。
 */
export default function GlassCard({ children, className = '', style, glow = false }: Props) {
  return (
    <div
      className={`neon-glass ${glow ? 'shadow-glow' : ''} ${className}`}
      style={style}
    >
      <div className="neon-inner p-5">{children}</div>
    </div>
  )
}