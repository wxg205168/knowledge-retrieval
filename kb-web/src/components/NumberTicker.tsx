import { useEffect, useRef, useState } from 'react'
import { animate, useInView } from 'framer-motion'

interface Props {
  value: number
  duration?: number
  className?: string
  style?: React.CSSProperties
}

// 数字滚动：进入视口后从 0 平滑滚动到目标值
export default function NumberTicker({ value, duration = 1.2, className, style }: Props) {
  const ref = useRef<HTMLSpanElement>(null)
  const inView = useInView(ref, { once: true, margin: '0px 0px -40px 0px' })
  const [display, setDisplay] = useState(0)

  useEffect(() => {
    if (!inView) return
    const controls = animate(0, value, {
      duration,
      ease: [0.16, 1, 0.3, 1],
      onUpdate: (v) => setDisplay(v),
    })
    return () => controls.stop()
  }, [inView, value, duration])

  return (
    <span ref={ref} className={className} style={style}>
      {Math.round(display).toLocaleString()}
    </span>
  )
}