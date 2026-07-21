import { Canvas, useFrame } from '@react-three/fiber'
import { useMemo, useRef } from 'react'
import * as THREE from 'three'

interface Props {
  active: boolean
  // 当前激活阶段索引（0=规划 1=召回 2=评估 3=生成）；-1=空闲
  stage?: number
}

// 8 阶段配色（与右栏完整链路 8 阶段一致）：白底下用高饱和中间色，配 NormalBlending 才鲜艳醒目
const STAGE_COLORS = ['#0ea5e9', '#10b981', '#8b5cf6', '#f59e0b', '#3b82f6', '#ec4899', '#14b8a6', '#f43f5e']

function fibSphere(n: number, r: number): [number, number, number][] {
  const pts: [number, number, number][] = []
  const phi = Math.PI * (3 - Math.sqrt(5))
  for (let i = 0; i < n; i++) {
    const y = 1 - (i / (n - 1)) * 2
    const rxy = Math.sqrt(1 - y * y)
    const t = phi * i
    pts.push([Math.cos(t) * rxy * r, y * r, Math.sin(t) * rxy * r])
  }
  return pts
}

function TopologyMesh({ active, stage }: { active: boolean; stage: number }) {
  const groupRef = useRef<THREE.Group>(null)
  const goldMatRef = useRef<THREE.PointsMaterial>(null)

  // 240 个粒子分 8 簇（每阶段一簇）
  const { positions, colors, cluster } = useMemo(() => {
    const total = 240
    const per = total / STAGE_COLORS.length
    const pts = fibSphere(total, 1.6)
    const positions = new Float32Array(total * 3)
    const colors = new Float32Array(total * 3)
    const cluster = new Int32Array(total)
    const c = STAGE_COLORS.map((hex) => new THREE.Color(hex))
    pts.forEach((p, i) => {
      const cl = Math.min(STAGE_COLORS.length - 1, Math.floor(i / per))
      cluster[i] = cl
      positions[i * 3] = p[0]
      positions[i * 3 + 1] = p[1]
      positions[i * 3 + 2] = p[2]
      const col = c[cl]
      colors[i * 3] = col.r
      colors[i * 3 + 1] = col.g
      colors[i * 3 + 2] = col.b
    })
    return { positions, colors, cluster }
  }, [])

  // 金光闪光：只在构成球体的点上叠加一层金色尖峰（不放大、不动核心球）。
  // pow(sin, n) 把正弦压成尖锐尖峰 → 大部分时间隐去，瞬间金光乍现。
  useFrame((state) => {
    const t = state.clock.elapsedTime
    const flash = active ? Math.pow(Math.max(0, Math.sin(t * 6)), 6) : 0
    if (goldMatRef.current) {
      goldMatRef.current.opacity = flash * 0.95
    }
    if (groupRef.current) {
      groupRef.current.rotation.y += active ? 0.006 : 0.0015
      groupRef.current.rotation.x = Math.sin(t * 0.15) * 0.15
    }
  })

  // 活跃簇的发光大点
  const activePts = useMemo(() => {
    if (!active || stage < 0) return null
    const arr: [number, number, number][] = []
    for (let i = 0; i < cluster.length; i++) if (cluster[i] === stage) arr.push([
      positions[i * 3], positions[i * 3 + 1], positions[i * 3 + 2],
    ])
    return arr
  }, [active, stage, cluster, positions])

  return (
    <group ref={groupRef}>
      <points>
        <bufferGeometry>
          <bufferAttribute attach="attributes-position" args={[positions, 3]} count={positions.length / 3} />
          <bufferAttribute attach="attributes-color" args={[colors, 3]} count={colors.length / 3} />
        </bufferGeometry>
        <pointsMaterial
          vertexColors
          size={active ? 0.09 : 0.05}
          sizeAttenuation
          transparent
          opacity={0.85}
          depthWrite={false}
          blending={THREE.NormalBlending}
        />
      </points>

      {activePts && (
        <points>
          <bufferGeometry>
            <bufferAttribute
              attach="attributes-position"
              args={[Float32Array.from(activePts.flat()), 3]}
              count={activePts.length}
            />
          </bufferGeometry>
          <pointsMaterial
            color={STAGE_COLORS[stage < 0 ? 0 : stage]}
            size={0.2}
            sizeAttenuation
            transparent
            opacity={1}
            depthWrite={false}
            blending={THREE.NormalBlending}
          />
        </points>
      )}

      {/* 金光闪光层：复用全部 240 个球体点的位置，金色尖峰闪烁（尺寸小，不放大） */}
      <points>
        <bufferGeometry>
          <bufferAttribute attach="attributes-position" args={[positions, 3]} count={positions.length / 3} />
        </bufferGeometry>
        <pointsMaterial
          ref={goldMatRef}
          color={'#facc15'}
          size={0.09}
          sizeAttenuation
          transparent
          opacity={0}
          depthWrite={false}
          blending={THREE.NormalBlending}
        />
      </points>

      {/* 核心球：稳定不闪光 */}
      <mesh>
        <sphereGeometry args={[0.42, 24, 24]} />
        <meshBasicMaterial color={STAGE_COLORS[stage < 0 ? 0 : stage]} transparent opacity={active ? 1 : 0.35} />
      </mesh>
    </group>
  )
}

// 8 阶段标签（与右栏完整链路一致）：左侧依次展示链路操作的每一步
const STAGE_LABEL = [
  '提问提交 ASK',
  '改写检测 REFORMULATE',
  '领域决策 DECIDE',
  '检索 RETRIEVE',
  '证据合并 MERGE',
  '生成 GENERATE',
  '信度评估 AUDIT',
  '大模型直答 DIRECT',
]
// 鲜明同色系（浅色背景下高饱和、有冲击力）；激活态再叠加霓虹辉光
const STAGE_TEXT_COLORS = ['#0891b2', '#059669', '#7c3aed', '#d97706', '#2563eb', '#db2777', '#0d9488', '#e11d48']

export default function ThinkingTopology({ active, stage = -1 }: Props) {
  return (
    <div className="relative w-full h-full flex items-center justify-center gap-8 px-2">
      {/* 阶段标签：置于 3D 动画左侧，保持固定间距 */}
      <div className="flex flex-col gap-2.5 flex-shrink-0 w-48 text-right">
        <div className="mono text-sm text-cyan-700 px-2 py-1 rounded bg-cyan-400/15 border border-cyan-400/40 self-end mb-1.5 font-semibold">
          智能问答 · 思考链路
        </div>
        {STAGE_LABEL.map((l, i) => {
          const isActive = active && stage === i
          return (
            <div
              key={l}
              className={`mono flex items-center justify-end gap-2 transition-all ${
                isActive ? 'opacity-100 text-base font-bold' : 'opacity-45 text-sm'
              }`}
              style={{
                color: STAGE_TEXT_COLORS[i],
                textShadow: isActive ? `0 0 10px ${STAGE_COLORS[i]}99, 0 0 2px ${STAGE_COLORS[i]}` : 'none',
              }}
            >
              {l}
              <span
                className={`rounded-full flex-shrink-0 transition-all ${isActive ? 'w-2.5 h-2.5' : 'w-1.5 h-1.5'}`}
                style={{
                  background: STAGE_COLORS[i],
                  boxShadow: isActive ? `0 0 12px ${STAGE_COLORS[i]}, 0 0 4px ${STAGE_COLORS[i]}` : 'none',
                }}
              />
            </div>
          )
        })}
      </div>
      <div className="relative w-[400px] h-[400px] flex-shrink-0">
        <Canvas camera={{ position: [0, 0, 5], fov: 50 }} dpr={[1, 1.8]} gl={{ alpha: true, antialias: true }}>
          <TopologyMesh active={active} stage={stage} />
        </Canvas>
      </div>
      {active && (
        <div className="absolute bottom-3 right-3 mono text-sm text-cyan-700 animate-pulse font-semibold">
          ◈ ALGORITHM INSPECTING…
        </div>
      )}
    </div>
  )
}