import { useEffect, useRef, useState } from 'react'
import {
  Card,
  Steps,
  Select,
  Input,
  Tag,
  Button,
  Tabs,
  Spin,
  Result,
  Progress,
  message,
  Space,
  Checkbox,
} from 'antd'
import { motion, AnimatePresence } from 'framer-motion'
import {
  UploadOutlined,
  InboxOutlined,
  SearchOutlined,
  FileSearchOutlined,
  CheckCircleOutlined,
  ArrowRightOutlined,
  ReloadOutlined,
  FilePdfOutlined,
  FileWordOutlined,
  FileExcelOutlined,
  FilePptOutlined,
  FileTextOutlined,
  FileUnknownOutlined,
} from '@ant-design/icons'
import UploadDropzone, { type ParsedFile } from '../components/UploadDropzone'
import AiStrategyPicker from '../components/AiStrategyPicker'
import SimilarResultList from '../components/SimilarResultList'
import DeleteConfirmModal from '../components/DeleteConfirmModal'
import { listDomains } from '../api/domains'
import { detectSimilar } from '../api/similar'
import { addKnowledge, queryTicketStatus, deleteKnowledge, queryIngestLogs } from '../api/ingest'
import type { SimilarMatch, SimilarData, TicketStatus, IngestLogLine, DomainMeta } from '../types/api'
import { tokens } from '../theme/tokens'
import { domainLabel, guessDomainByFilename } from '../domain-labels'
import { guessKnowledgeType } from '../knowledge-type-guess'

type Stage = 0 | 1 | 2 | 3 | 4

// 进行中的入库 ticket 持久化键：切到其他页面再回来时，凭此恢复到入库进度页并续上轮询/日志。
// 同标签页内有效；ticket 后端 7d TTL，过期后恢复会失败并自动回到上传步骤。
const INGEST_TICKET_KEY = 'kb_ingest_ticket'

// 知识类型选项：人工指定，不自动探测。整批同一类型；混合类型请分批上传。
// RULE → 规则条款 ES；TESTCASE/API/MAPPING/QA → PG 结构化表。
const KNOWLEDGE_TYPE_OPTIONS = [
  { value: 'RULE', label: '业务规则（条款/办法）' },
  { value: 'TESTCASE', label: '测试用例' },
  { value: 'API', label: '接口说明（报文规范）' },
  { value: 'MAPPING', label: '数据字典（表/字段结构）' },
  { value: 'QA', label: '业务问答（问答对）' },
]

function uuid() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0
    const v = c === 'x' ? r : (r & 0x3) | 0x8
    return v.toString(16)
  })
}

// 空的逐文件元数据（用于 setter 兜底构造）
function emptyMeta() {
  return { domain: undefined as string | undefined, domainAutoHint: false, knowledgeType: undefined as string | undefined, knowledgeTypeAutoHint: false }
}

export default function Ingest() {
  // 懒恢复：若有未完成的入库 ticket，直接落到 stage 4 续上进度/日志，避免切页后回不到入库页
  const [stage, setStage] = useState<Stage>(() => (sessionStorage.getItem(INGEST_TICKET_KEY) ? 4 : 0))
  const [domains, setDomains] = useState<DomainMeta[]>([])
  // 整批共用标签
  const [tags, setTags] = useState('')
  const [files, setFiles] = useState<ParsedFile[]>([])
  // 逐文件元数据：每个文件独立的知识域 / 知识类型（自动推断预填，可手改）。
  // 取代旧的整批共享 domain/knowledgeType——不同文件可属不同域、不同类型。
  type FileMeta = {
    domain?: string
    domainAutoHint: boolean
    knowledgeType?: string
    knowledgeTypeAutoHint: boolean
  }
  const [fileMeta, setFileMeta] = useState<Record<string, FileMeta>>({})

  // 检测
  const [detectMode, setDetectMode] = useState<'filename' | 'content'>('filename')
  const [threshold, setThreshold] = useState(0.8)
  const [crossDomain, setCrossDomain] = useState(false)
  const [detecting, setDetecting] = useState(false)
  // 逐文件检测结果：key = ParsedFile.uid
  const [similarByFile, setSimilarByFile] = useState<Record<string, SimilarData>>({})

  // 删除（带 sourceUid：删除命中后定位回对应源文件的结果）
  const [delTarget, setDelTarget] = useState<(SimilarMatch & { sourceUid?: string }) | null>(null)
  const [deleting, setDeleting] = useState(false)

  // 入库
  const [ticket, setTicket] = useState<string | undefined>(() => sessionStorage.getItem(INGEST_TICKET_KEY) || undefined)
  const [ticketStatus, setTicketStatus] = useState<TicketStatus | null>(null)

  // 入库实时日志（方案 A：Redis 队列 + 轮询，与 ticket 状态同节拍增量拉取）
  const [logLines, setLogLines] = useState<IngestLogLine[]>([])
  const logBoxRef = useRef<HTMLDivElement>(null)

  const reloadDomains = async () => {
    try {
      const d = await listDomains()
      setDomains(d || [])
    } catch {
      /* ignore */
    }
  }

  useEffect(() => {
    reloadDomains()
  }, [])

  const domainCodes = domains.map((m) => m.code)

  // 逐文件域 setter：手选后清除 autoHint 标记（不再显示 ✦ 推断徽标）
  const setFileDomain = (uid: string, v: string) =>
    setFileMeta((p) => ({ ...p, [uid]: { ...(p[uid] || emptyMeta()), domain: v, domainAutoHint: false } }))
  const setFileKnowledgeType = (uid: string, v: string) =>
    setFileMeta((p) => ({ ...p, [uid]: { ...(p[uid] || emptyMeta()), knowledgeType: v, knowledgeTypeAutoHint: false } }))

  const onFiles = (incoming: ParsedFile[]) => {
    setFiles((prev) => {
      const map = new Map(prev.map((f) => [f.file_name, f]))
      incoming.forEach((f) => map.set(f.file_name, f))
      return Array.from(map.values())
    })
    // 逐文件自动推断知识域 + 知识类型：每个文件独立预填，互不影响
    setFileMeta((prev) => {
      const next = { ...prev }
      for (const f of incoming) {
        const guessDomain = domainCodes.length ? guessDomainByFilename(f.file_name, domainCodes) : undefined
        const guessKT = guessKnowledgeType(f.file_name, f.content)
        next[f.uid] = {
          domain: guessDomain,
          domainAutoHint: !!guessDomain,
          knowledgeType: guessKT,
          knowledgeTypeAutoHint: !!guessKT,
        }
      }
      return next
    })
  }

  const removeFile = (uid: string) => {
    setFiles((p) => p.filter((x) => x.uid !== uid))
    setFileMeta((p) => {
      const n = { ...p }
      delete n[uid]
      return n
    })
    setSimilarByFile((p) => {
      const n = { ...p }
      delete n[uid]
      return n
    })
  }

  // Step1 可进入条件：至少一个文件，且每个文件都已填域 + 类型
  const canStep1 = files.length > 0 && files.every((f) => fileMeta[f.uid]?.domain && fileMeta[f.uid]?.knowledgeType)

  const runDetect = async () => {
    if (!files.length) return
    setDetecting(true)
    setSimilarByFile({})
    try {
      // 逐文件并发检测：crossDomain 时不限域，否则按各文件自身域检索
      const results = await Promise.all(
        files.map((f) => {
          const ownDomain = fileMeta[f.uid]?.domain
          const targetDomains = crossDomain ? [] : ownDomain ? [ownDomain] : []
          return detectSimilar({
            mode: detectMode,
            file_name: f.file_name,
            // content 模式：传 base64 原文件 + is_base64，由后端复用入库解析器抽取纯文本后再 embedding，
            // 避免 PDF/DOCX 二进制被当作 query 文本导致语义检索失效
            content: detectMode === 'content' ? f.content : undefined,
            is_base64: detectMode === 'content',
            domains: targetDomains,
            threshold,
            rerank: false,
            top_k_per_domain: 20,
          })
            .then((data) => [f.uid, data] as const)
            .catch(() => [f.uid, { mode: detectMode, matches: [], by_domain: {}, total: 0 } as SimilarData] as const)
        }),
      )
      const map: Record<string, SimilarData> = {}
      for (const [uid, data] of results) map[uid] = data
      setSimilarByFile(map)
      setStage(2)
    } finally {
      setDetecting(false)
    }
  }

  const confirmDelete = async () => {
    if (!delTarget) return
    const sourceUid = delTarget.sourceUid
    setDeleting(true)
    try {
      await deleteKnowledge(delTarget.domain, [delTarget.file_name])
      message.success(`已删除 ${delTarget.file_name}`)
      // 从对应源文件的结果中移除该命中
      if (sourceUid && similarByFile[sourceUid]) {
        setSimilarByFile((prev) => {
          const cur = prev[sourceUid]
          const next = JSON.parse(JSON.stringify(cur)) as SimilarData
          next.matches = next.matches.filter((m) => !(m.domain === delTarget.domain && m.file_name === delTarget.file_name))
          const bd = { ...next.by_domain }
          if (bd[delTarget.domain]) {
            bd[delTarget.domain] = bd[delTarget.domain].filter((m) => m.file_name !== delTarget.file_name)
            if (!bd[delTarget.domain].length) delete bd[delTarget.domain]
          }
          next.by_domain = bd
          next.total = next.matches.length
          return { ...prev, [sourceUid]: next }
        })
      }
      setDelTarget(null)
    } catch {
      /* ignore */
    } finally {
      setDeleting(false)
    }
  }

  const startIngest = async () => {
    if (!files.every((f) => fileMeta[f.uid]?.domain && fileMeta[f.uid]?.knowledgeType)) return
    try {
      const ingestFiles = files.map((f) => ({
        domain: fileMeta[f.uid]!.domain!,
        tags: tags || '未分类',
        file_name: f.file_name,
        content: f.content,
        is_base64: 'true' as const,
        notify_file_id: uuid(),
        knowledge_type: fileMeta[f.uid]!.knowledgeType!, // 必填：RULE/TESTCASE/API/MAPPING/QA
      }))
      const resp = await addKnowledge(ingestFiles)
      sessionStorage.setItem(INGEST_TICKET_KEY, resp.ticket)
      setTicket(resp.ticket)
      setStage(4)
    } catch (e: any) {
      // 后端校验失败（400）会回显非法值与文件名；显式提示，避免用户不知为何没进下一步
      message.error(e?.response?.data?.message || '入库提交失败，请检查知识类型/领域是否已选')
    }
  }

  // 入库进度轮询
  useEffect(() => {
    if (!ticket || stage !== 4) return
    let stop = false
    let abandoned = false
    const poll = async () => {
      try {
        const st = await queryTicketStatus(ticket)
        if (stop) return
        setTicketStatus(st)
        if (st.status === 'finished' || st.status === 'interrupted') return
      } catch {
        // ticket 不存在或已过期（后端 7d TTL 后返回 404）：放弃恢复，回到上传步骤
        if (stop || abandoned) return
        abandoned = true
        sessionStorage.removeItem(INGEST_TICKET_KEY)
        message.warning('入库任务已过期或状态丢失，已返回上传步骤')
        setTicket(undefined)
        setTicketStatus(null)
        setStage(0)
      }
    }
    poll()
    const t = setInterval(poll, 3000)
    return () => {
      stop = true
      clearInterval(t)
    }
  }, [ticket, stage])

  // 入库日志增量拉取（与状态轮询同节拍；finished/interrupted 后再 flush 一次即停）
  useEffect(() => {
    if (!ticket || stage !== 4) return
    let stop = false
    let off = 0
    const pull = async () => {
      try {
        const d = await queryIngestLogs(ticket, off)
        if (stop) return
        if (d.lines.length) {
          setLogLines((prev) => prev.concat(d.lines))
          off = d.next_offset
        }
      } catch {
        /* ignore */
      }
    }
    pull()
    const t = setInterval(pull, 2000)
    return () => {
      stop = true
      clearInterval(t)
    }
  }, [ticket, stage])

  // 日志面板自动滚动到底部
  useEffect(() => {
    const el = logBoxRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [logLines])

  const finished = ticketStatus?.status === 'finished'
  const interrupted = ticketStatus?.status === 'interrupted'
  const progressPct =
    ticketStatus && ticketStatus.total_files > 0
      ? Math.round((ticketStatus.processed_files / ticketStatus.total_files) * 100)
      : 0
  const replaced = ticketStatus?.replaced_files ?? 0
  const skipped = ticketStatus?.skipped_files ?? 0
  // 内容完全相同的重复文件现一律跳过并保留已有文件（不再自动删旧重灌）；如需替换请先在检索页手动删除已有文件。
  const dedupHint =
    skipped > 0
      ? `其中 ${skipped} 个与已有文件内容完全相同，已跳过并保留已有文件`
      : replaced > 0
      ? `其中 ${replaced} 个为重复文件已更新替换`
      : ''

  return (
    <div style={{ display: 'flex', flexDirection: 'column', minHeight: 'calc(100vh - 104px)' }}>
      <Card className="glass-card glass-card-aurora" style={{ borderRadius: 14, marginBottom: 16, flex: '0 0 auto', ['--accent' as never]: tokens.primary } as React.CSSProperties}>
        <Steps
          current={stage}
          items={[
            { title: '上传文件', icon: <UploadOutlined /> },
            { title: 'AI 同类检测', icon: <SearchOutlined /> },
            { title: '检测结果', icon: <FileSearchOutlined /> },
            { title: '确认入库', icon: <CheckCircleOutlined /> },
          ]}
        />
      </Card>

      {/* Step 1 上传：单列纵向 —— 上传区 / 整批标签 / 逐文件域+类型表 / 下一步 */}
      <Card
        className="glass-card glass-card-aurora"
        style={{ borderRadius: 14, display: stage === 0 ? 'flex' : 'none', flexDirection: 'column', flex: 1, minHeight: 0, ['--accent' as never]: tokens.primary } as React.CSSProperties}
        bodyStyle={{ flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0 }}
      >
        <UploadDropzone onFiles={onFiles} />

        {/* 整批共用标签 */}
        <div style={{ marginTop: 16, maxWidth: 520 }}>
          <div style={{ marginBottom: 6, fontWeight: 600, color: '#262626' }}>入库标签（整批共用）</div>
          <Input
            placeholder="逗号分隔，如：交易规则,证券"
            value={tags}
            onChange={(e) => setTags(e.target.value)}
          />
        </div>

        {/* 逐文件域 + 类型表：每行独立，自动推断预填 + ✦ 徽标，可手改 */}
        <div style={{ marginTop: 18, flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
          <div style={{ marginBottom: 8, display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <span style={{ fontWeight: 600, color: '#262626' }}>
              已上传文件（{files.length}）— 每份文件独立选择知识域 / 知识类型
            </span>
            <span style={{ fontSize: 12, color: tokens.textSecondary }}>
              按文件名/内容自动推断预填，可手改。RULE→规则条款 ES；TESTCASE/API/MAPPING/QA→PG 结构化表。
            </span>
          </div>

          {files.length === 0 ? (
            <div style={{ color: tokens.textSecondary, padding: '24px 0', textAlign: 'center' }}>
              上传文件后，此处会逐文件自动推断知识域与知识类型
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10, overflow: 'auto', paddingRight: 4 }}>
              {files.map((f) => {
                const meta = fileTypeMeta(f.file_name)
                const fm = fileMeta[f.uid] || emptyMeta()
                return (
                  <FileMetaRow
                    key={f.uid}
                    fileName={f.file_name}
                    icon={meta.icon}
                    iconColor={meta.color}
                    domain={fm.domain}
                    domainAutoHint={fm.domainAutoHint}
                    knowledgeType={fm.knowledgeType}
                    knowledgeTypeAutoHint={fm.knowledgeTypeAutoHint}
                    domainOptions={domains.map((m) => ({ label: `${m.name || domainLabel(m.code)} (${m.code})`, value: m.code }))}
                    knowledgeTypeOptions={KNOWLEDGE_TYPE_OPTIONS}
                    onReloadDomains={reloadDomains}
                    onDomainChange={(v) => setFileDomain(f.uid, v)}
                    onKnowledgeTypeChange={(v) => setFileKnowledgeType(f.uid, v)}
                    onRemove={() => removeFile(f.uid)}
                  />
                )
              })}
            </div>
          )}
        </div>

        <div style={{ marginTop: 16, flex: '0 0 auto' }}>
          <Button
            type="primary"
            size="large"
            disabled={!canStep1}
            onClick={() => setStage(1)}
            icon={<ArrowRightOutlined />}
          >
            下一步：AI 同类检测
          </Button>
          {!canStep1 && files.length > 0 && (
            <span style={{ marginLeft: 12, color: tokens.warning, fontSize: 13 }}>
              请为每份文件补齐知识域与知识类型
            </span>
          )}
        </div>
      </Card>

      {/* Step 2 检测 */}
      <Card
        className="glass-card glass-card-aurora"
        style={{ borderRadius: 14, display: stage === 1 ? 'flex' : 'none', flexDirection: 'column', flex: 1, minHeight: 0, ['--accent' as never]: '#9B7BFF' } as React.CSSProperties}
        bodyStyle={{ flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0 }}
      >
        <Tabs
          activeKey={detectMode}
          onChange={(k) => setDetectMode(k as 'filename' | 'content')}
          items={[
            {
              key: 'filename',
              label: '文件名检索',
              children: (
                <div style={{ color: tokens.textSecondary, padding: '8px 0' }}>
                  基于文件名归一化相似度匹配同名/近似文件，适合发现规则名称变化与重复归档。
                </div>
              ),
            },
            {
              key: 'content',
              label: '内容智能检索',
              children: <AiStrategyPicker threshold={threshold} onThresholdChange={setThreshold} />,
            },
          ]}
        />
        {detectMode === 'filename' && (
          <div style={{ margin: '12px 0' }}>
            <span style={{ marginRight: 12 }}>相似阈值</span>
            <input
              type="range"
              min={0.5}
              max={0.99}
              step={0.01}
              value={threshold}
              onChange={(e) => setThreshold(Number(e.target.value))}
            />
            <span style={{ marginLeft: 8, color: tokens.primary, fontWeight: 700 }}>
              {Math.round(threshold * 100)}%
            </span>
          </div>
        )}
        <div style={{ margin: '12px 0' }}>
          <Checkbox checked={crossDomain} onChange={(e) => setCrossDomain(e.target.checked)}>
            全领域检索（不勾选则按各文件自身域检索）
          </Checkbox>
        </div>
        <Space>
          <Button onClick={() => setStage(0)}>上一步</Button>
          <Button type="primary" loading={detecting} onClick={runDetect} icon={<SearchOutlined />}>
            开始 AI 检测
          </Button>
        </Space>
      </Card>

      {/* Step 3 结果：按源文件分组，每个文件一节，复用 SimilarResultList */}
      <div style={{ display: stage === 2 ? 'flex' : 'none', flexDirection: 'column', flex: 1, minHeight: 0 }}>
        <Spin spinning={detecting} style={{ flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 16, overflow: 'auto', paddingRight: 4 }}>
            {files.map((f) => {
              const data = similarByFile[f.uid]
              const meta = fileTypeMeta(f.file_name)
              return (
                <Card
                  key={f.uid}
                  size="small"
                  style={{ borderRadius: 12, border: '1px solid rgba(34,211,238,0.18)' }}
                  title={
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <span style={{ color: meta.color, display: 'inline-flex', alignItems: 'center' }}>{meta.icon}</span>
                      <span style={{ fontWeight: 700 }}>{f.file_name}</span>
                      <Tag color="blue" style={{ marginInlineStart: 8 }}>
                        {domainLabel(fileMeta[f.uid]?.domain || '')} · {KNOWLEDGE_TYPE_OPTIONS.find((o) => o.value === fileMeta[f.uid]?.knowledgeType)?.label || fileMeta[f.uid]?.knowledgeType || '—'}
                      </Tag>
                      <span style={{ color: tokens.textSecondary, fontSize: 13 }}>
                        命中 {data?.total || 0} 条
                      </span>
                    </div>
                  }
                >
                  {data && data.total > 0 ? (
                    <SimilarResultList
                      byDomain={data.by_domain}
                      total={data.total}
                      onDelete={(m) => setDelTarget({ ...m, sourceUid: f.uid })}
                    />
                  ) : (
                    <div style={{ color: tokens.textSecondary, padding: '12px 0', textAlign: 'center' }}>
                      未发现同类文件
                    </div>
                  )}
                </Card>
              )
            })}
          </div>
        </Spin>
        <div style={{ marginTop: 16, flex: '0 0 auto' }}>
          <Space>
            <Button onClick={() => setStage(1)}>重新检测</Button>
            <Button type="primary" onClick={() => setStage(3)} icon={<ArrowRightOutlined />}>
              下一步：确认入库
            </Button>
          </Space>
        </div>
      </div>

      {/* Step 4 入库 */}
      <Card
        className="glass-card glass-card-aurora"
        style={{ borderRadius: 14, display: stage === 3 ? 'flex' : 'none', flexDirection: 'column', flex: 1, minHeight: 0, ['--accent' as never]: tokens.success } as React.CSSProperties}
        bodyStyle={{ flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0 }}
      >
        <div
          style={{
            marginBottom: 18,
            padding: '18px 22px',
            borderRadius: 12,
            background: 'linear-gradient(90deg, rgba(47,107,255,0.12), rgba(47,107,255,0.02))',
            borderLeft: `5px solid ${tokens.primary}`,
            display: 'flex',
            alignItems: 'center',
            gap: 16,
          }}
        >
          <InboxOutlined style={{ fontSize: 34, color: tokens.primary }} />
          <div style={{ flex: 1 }}>
            <div style={{ fontSize: 21, fontWeight: 800, color: '#1F2330', lineHeight: 1.4 }}>
              以下 {files.length} 份业务文件即将入库
            </div>
            <div style={{ fontSize: 14, color: tokens.textSecondary, marginTop: 6 }}>
              入库标签：<Tag style={{ marginLeft: 4 }}>{tags || '未分类'}</Tag>
              <span style={{ marginLeft: 8 }}>按 (知识域, 知识类型) 分组如下，请核对后确认入库</span>
            </div>
          </div>
        </div>

        {/* 按 (domain, knowledgeType) 分组展示 */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12, overflow: 'auto', flex: 1, minHeight: 0 }}>
          {Object.entries(
            files.reduce<Record<string, { domain: string; kt: string; files: string[] }>>((acc, f) => {
              const d = fileMeta[f.uid]?.domain || ''
              const kt = fileMeta[f.uid]?.knowledgeType || ''
              const key = `${d}||${kt}`
              if (!acc[key]) acc[key] = { domain: d, kt, files: [] }
              acc[key].files.push(f.file_name)
              return acc
            }, {}),
          ).map(([key, g]) => (
            <Card
              key={key}
              size="small"
              style={{ borderRadius: 10, border: '1px solid rgba(34,211,238,0.16)' }}
              title={
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <Tag color="cyan">{domainLabel(g.domain)}</Tag>
                  <Tag color="geekblue">{KNOWLEDGE_TYPE_OPTIONS.find((o) => o.value === g.kt)?.label || g.kt}</Tag>
                  <span style={{ color: tokens.textSecondary, fontSize: 13 }}>{g.files.length} 份文件</span>
                </div>
              }
            >
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                {g.files.map((n) => {
                  const meta = fileTypeMeta(n)
                  return (
                    <Tag
                      key={n}
                      style={{ display: 'inline-flex', alignItems: 'center', gap: 4, background: '#F5F5F5', border: '1px solid #E5E5E5', color: '#262626', margin: 0 }}
                    >
                      <span style={{ color: meta.color, display: 'inline-flex', alignItems: 'center' }}>{meta.icon}</span>
                      {n}
                    </Tag>
                  )
                })}
              </div>
            </Card>
          ))}
        </div>

        <Space style={{ marginTop: 16, flex: '0 0 auto' }}>
          <Button onClick={() => setStage(2)}>上一步</Button>
          <Button type="primary" size="large" onClick={startIngest} icon={<CheckCircleOutlined />}>
            确认入库
          </Button>
        </Space>
      </Card>

      {/* 入库进度 */}
      <Card
        className="glass-card glass-card-aurora"
        style={{ borderRadius: 14, display: stage === 4 ? 'flex' : 'none', flexDirection: 'column', flex: 1, minHeight: 0, ['--accent' as never]: tokens.success } as React.CSSProperties}
        bodyStyle={{ flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0 }}
      >
        {ticketStatus && (
          <Result
            status={interrupted ? 'error' : finished ? 'success' : 'info'}
            title={
              finished
                ? '入库完成'
                : interrupted
                ? '入库异常'
                : 'AI 入库处理中…'
            }
            subTitle={
              interrupted
                ? ticketStatus.message || `失败 ${ticketStatus.failed_files} 个文件`
                : `成功 ${ticketStatus.success_files} / 失败 ${ticketStatus.failed_files} / 总计 ${ticketStatus.total_files}`
            }
            extra={[
              <div key="p" style={{ width: 360, margin: '0 auto 16px', position: 'relative' }}>
                <Progress
                  percent={progressPct}
                  status={interrupted ? 'exception' : finished ? 'success' : 'active'}
                  strokeColor={interrupted ? '#D9363E' : finished ? '#52C41A' : { from: '#13C2C2', to: '#1677FF' }}
                />
                {!finished && !interrupted && (
                  <div
                    className="rag-flow-line"
                    style={{ position: 'absolute', left: 0, bottom: 6, height: 8, width: `${progressPct}%`, borderRadius: 100, opacity: 0.6, pointerEvents: 'none' }}
                  />
                )}
                {dedupHint && (
                  <div style={{ marginTop: 8, color: tokens.warning, fontSize: 13 }}>
                    ⚠ {dedupHint}（内容完全相同 → 同一 doc_id，已跳过；如需替换请先在检索页手动删除已有文件）
                  </div>
                )}
              </div>,
              <Button key="again" onClick={() => { sessionStorage.removeItem(INGEST_TICKET_KEY); setStage(0); setFiles([]); setFileMeta({}); setSimilarByFile({}); setTags(''); setTicket(undefined); setTicketStatus(null); setLogLines([]) }}>
                继续入库新文件
              </Button>,
            ]}
          />
        )}
        {!ticketStatus && <Spin tip="正在获取入库状态…" />}

        {/* 后台入库实时日志（方案 A：Redis 队列增量拉取） */}
        {ticket && (
          <div style={{ marginTop: 8, flex: 1, display: 'flex', flexDirection: 'column', minHeight: 0 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6, flex: '0 0 auto' }}>
              <span style={{ color: tokens.textSecondary, fontSize: 13, fontWeight: 600 }}>
                后台日志（已拉取 {logLines.length} 行）
              </span>
              <Button
                size="small"
                type="text"
                icon={<ReloadOutlined />}
                onClick={() => { setLogLines([]) }}
              >
                清屏
              </Button>
            </div>
            <div
              ref={logBoxRef}
              style={{
                flex: 1,
                minHeight: 200,
                overflow: 'auto',
                background: '#F5F7FA',
                border: '1px solid #E5E5E5',
                borderRadius: 10,
                padding: '10px 12px',
                fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
                fontSize: 12.5,
                lineHeight: 1.55,
                color: '#595959',
              }}
            >
              {logLines.length === 0 ? (
                <div style={{ color: '#8C8C8C' }}>等待日志流入…</div>
              ) : (
                <AnimatePresence initial={false}>
                  {logLines.map((ln, i) => {
                    const lvl = (ln.level || 'INFO').toUpperCase()
                    const color = lvl === 'ERROR' ? '#D9363E' : lvl === 'WARNING' ? '#D46B08' : '#096DD9'
                    return (
                      <motion.div
                        key={i}
                        initial={{ opacity: 0, y: -6 }}
                        animate={{ opacity: 1, y: 0 }}
                        transition={{ duration: 0.25 }}
                        style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}
                      >
                        <span style={{ color: '#8C8C8C' }}>{ln.ts || ''}</span>{' '}
                        <span style={{ color, fontWeight: 600 }}>[{lvl}]</span>{' '}
                        <span>{ln.msg}</span>
                      </motion.div>
                    )
                  })}
                </AnimatePresence>
              )}
            </div>
          </div>
        )}
      </Card>

      <DeleteConfirmModal
        open={!!delTarget}
        fileName={delTarget?.file_name || ''}
        domain={delTarget?.domain}
        loading={deleting}
        onConfirm={confirmDelete}
        onCancel={() => setDelTarget(null)}
      />
    </div>
  )
}

// 文件类型彩标：按后缀给图标+语义色，让知识库文件一眼可分
function fileTypeMeta(name: string): { icon: React.ReactNode; color: string } {
  const ext = name.toLowerCase().split('.').pop() || ''
  if (ext === 'pdf') return { icon: <FilePdfOutlined />, color: '#FF4D4F' }
  if (ext === 'docx' || ext === 'doc') return { icon: <FileWordOutlined />, color: '#1890FF' }
  if (ext === 'xlsx' || ext === 'xls') return { icon: <FileExcelOutlined />, color: '#52C41A' }
  if (ext === 'pptx' || ext === 'ppt') return { icon: <FilePptOutlined />, color: '#FA8C16' }
  if (ext === 'txt') return { icon: <FileTextOutlined />, color: '#1890FF' }
  return { icon: <FileUnknownOutlined />, color: '#8C8C8C' }
}

// 逐文件行：[图标+文件名] [知识域 Select] [知识类型 Select] [删除✕]，域/类型下方带 ✦ 推断徽标。
// 响应式：窄屏堆叠为多行。
function FileMetaRow(props: {
  fileName: string
  icon: React.ReactNode
  iconColor: string
  domain?: string
  domainAutoHint: boolean
  knowledgeType?: string
  knowledgeTypeAutoHint: boolean
  domainOptions: { label: string; value: string }[]
  knowledgeTypeOptions: { value: string; label: string }[]
  onReloadDomains: () => void
  onDomainChange: (v: string) => void
  onKnowledgeTypeChange: (v: string) => void
  onRemove: () => void
}) {
  const {
    fileName, icon, iconColor, domain, domainAutoHint, knowledgeType, knowledgeTypeAutoHint,
    domainOptions, knowledgeTypeOptions, onReloadDomains, onDomainChange, onKnowledgeTypeChange, onRemove,
  } = props
  return (
    <div
      style={{
        display: 'flex',
        alignItems: 'flex-start',
        gap: 12,
        padding: '10px 12px',
        borderRadius: 10,
        background: 'rgba(255,255,255,0.6)',
        border: '1px solid rgba(34,211,238,0.14)',
        flexWrap: 'wrap',
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 200, flex: '1 1 220px' }}>
        <span style={{ color: iconColor, display: 'inline-flex', alignItems: 'center', fontSize: 18 }}>{icon}</span>
        <span style={{ fontWeight: 600, color: '#262626', wordBreak: 'break-all' }}>{fileName}</span>
      </div>

      <div style={{ minWidth: 200, flex: '1 1 220px' }}>
        <Select
          style={{ width: '100%' }}
          placeholder="选择知识域"
          value={domain}
          onChange={onDomainChange}
          options={domainOptions}
          notFoundContent="暂无领域，请先在领域管理创建"
          suffixIcon={<ReloadOutlined onClick={onReloadDomains} style={{ color: tokens.primary }} />}
        />
        {domainAutoHint && domain && (
          <div style={{ marginTop: 4, fontSize: 12, color: tokens.primary }}>
            ✦ 已按文件名推断为「{domainLabel(domain)}」，可手动修改
          </div>
        )}
      </div>

      <div style={{ minWidth: 200, flex: '1 1 220px' }}>
        <Select
          style={{ width: '100%' }}
          placeholder="选择知识类型"
          value={knowledgeType}
          onChange={onKnowledgeTypeChange}
          options={knowledgeTypeOptions}
        />
        {knowledgeTypeAutoHint && knowledgeType && (
          <div style={{ marginTop: 4, fontSize: 12, color: tokens.primary }}>
            ✦ 已按文件名/内容推断为「{knowledgeTypeOptions.find((o) => o.value === knowledgeType)?.label || knowledgeType}」，可手动修改
          </div>
        )}
      </div>

      <Button type="text" danger onClick={onRemove} style={{ flex: '0 0 auto' }}>
        移除
      </Button>
    </div>
  )
}