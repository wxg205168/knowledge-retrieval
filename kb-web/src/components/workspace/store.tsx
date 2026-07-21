import { createContext, useContext, useState, useEffect, useCallback, useRef, type ReactNode } from 'react'
import { loadSessions, saveSessions, type Session, type Turn } from './types'

interface Store {
  sessions: Session[]
  activeId: string | null
  setActive: (id: string) => void
  newSession: () => string
  appendTurn: (sessionId: string, query: string) => string
  updateTurn: (sessionId: string, turnId: string, patch: Partial<Turn>) => void
  removeSession: (id: string) => void
  clearAll: () => void
  togglePin: (id: string) => void
}

const Ctx = createContext<Store | null>(null)

const genId = (p: string) => `${p}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`

export function WorkspaceProvider({ children }: { children: ReactNode }) {
  const [sessions, setSessions] = useState<Session[]>(() => loadSessions())
  const [activeId, setActiveId] = useState<string | null>(null)

  useEffect(() => { saveSessions(sessions) }, [sessions])

  // 最新 sessions 的引用，供 removeSession 同步读取以决定是否补建空白会话
  const sessionsRef = useRef(sessions)
  useEffect(() => { sessionsRef.current = sessions }, [sessions])

  const setActive = useCallback((id: string) => setActiveId(id), [])

  // 全新空白会话：无任何轮次，由 ChatFlow 渲染为“新会话”占位、由 onSubmit 追加首轮
  const freshSession = useCallback((): Session => ({
    id: genId('s'),
    ts: Date.now(),
    turns: [],
    pinned: false,
  }), [])

  // 新建空白会话并设为活动（“新建会话”按钮 / 无活动会话续问用），返回新会话 id
  const newSession = useCallback((): string => {
    const fresh = freshSession()
    setSessions((prev) => [...prev, fresh])
    setActiveId(fresh.id)
    return fresh.id
  }, [freshSession])

  // 向指定会话追加一轮问答（用户提交问题），返回新轮次 id 供流式回写定位
  const appendTurn = useCallback((sessionId: string, query: string): string => {
    const turnId = genId('t')
    const turn: Turn = {
      id: turnId,
      query,
      ts: Date.now(),
      answer: '',
      streaming: false,
      citations: [],
      final: null,
      trace: null,
      directAnswer: '',
      directStreaming: false,
      trace_ids: [],
      liveTraces: {},
    }
    setSessions((prev) => prev.map((s) => (s.id === sessionId ? { ...s, turns: [...s.turns, turn] } : s)))
    return turnId
  }, [])

  // 回写某轮的状态（流式正文 / 证据 / 信度 / 链路）
  const updateTurn = useCallback((sessionId: string, turnId: string, patch: Partial<Turn>) => {
    setSessions((prev) => prev.map((s) => (s.id !== sessionId ? s : {
      ...s,
      turns: s.turns.map((t) => (t.id === turnId ? { ...t, ...patch } : t)),
    })))
  }, [])

  const removeSession = useCallback((id: string) => {
    const prev = sessionsRef.current
    const next = prev.filter((s) => s.id !== id)
    if (next.length === 0) {
      // 删除了最后一个：自动创建一个全新空白会话，保持工作台始终处于“新会话”态
      const fresh = freshSession()
      setSessions([fresh])
      setActiveId(fresh.id)
      return
    }
    setSessions(next)
    setActiveId((prevActive) => (prevActive === id ? next[next.length - 1].id : prevActive))
  }, [freshSession])

  const clearAll = useCallback(() => {
    const fresh = freshSession()
    setSessions([fresh])
    setActiveId(fresh.id)
  }, [freshSession])

  const togglePin = useCallback((id: string) => {
    setSessions((prev) => prev.map((s) => (s.id === id ? { ...s, pinned: !s.pinned } : s)))
  }, [])

  return (
    <Ctx.Provider value={{ sessions, activeId, setActive, newSession, appendTurn, updateTurn, removeSession, clearAll, togglePin }}>
      {children}
    </Ctx.Provider>
  )
}

export function useWorkspace(): Store {
  const v = useContext(Ctx)
  if (!v) throw new Error('useWorkspace must be used within WorkspaceProvider')
  return v
}