import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Card,
  Table,
  Button,
  Space,
  Tag,
  Tooltip,
  Popconfirm,
  Select,
  Typography,
  message,
  Empty,
  Collapse,
} from 'antd'
import { DeleteOutlined, DownloadOutlined, ReloadOutlined, SafetyCertificateOutlined } from '@ant-design/icons'
import { listRawFiles, deleteRawCascade, rawDownloadUrl } from '../api/raw'
import { listDomains } from '../api/domains'
import type { RawFileItem, RawDeleteResult, DomainMeta } from '../types/api'
import { tokens } from '../theme/tokens'
import { domainLabel } from '../domain-labels'

const { Text } = Typography

// 知识类型显示标签（与入库页一致）
const KNOWLEDGE_TYPE_LABEL: Record<string, string> = {
  RULE: '业务规则',
  TESTCASE: '测试用例',
  API: '接口说明',
  MAPPING: '数据字典',
  QA: '业务问答',
}
const KNOWLEDGE_TYPE_OPTIONS = Object.entries(KNOWLEDGE_TYPE_LABEL).map(([value, label]) => ({ value, label }))

function humanSize(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let v = bytes
  let i = 0
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i += 1
  }
  return `${v.toFixed(i === 0 ? 0 : 1)} ${units[i]}`
}

export default function RawFiles() {
  const [rows, setRows] = useState<RawFileItem[]>([])
  const [enabled, setEnabled] = useState(true)
  const [loading, setLoading] = useState(false)
  const [deleting, setDeleting] = useState<string | null>(null)
  const [domainFilter, setDomainFilter] = useState<string | undefined>(undefined)
  const [ktFilter, setKtFilter] = useState<string | undefined>(undefined)
  const [domainOptions, setDomainOptions] = useState<DomainMeta[]>([])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const d = await listRawFiles(domainFilter)
      setEnabled(d.enabled !== false)
      setRows(d.items || [])
    } catch {
      /* 错误已由 client 提示 */
    } finally {
      setLoading(false)
    }
  }, [domainFilter])

  useEffect(() => {
    listDomains()
      .then(setDomainOptions)
      .catch(() => undefined)
  }, [])

  useEffect(() => {
    load()
  }, [load])

  const doDelete = async (r: RawFileItem) => {
    const key = `${r.domain}/${r.doc_id}`
    setDeleting(key)
    try {
      const ret: RawDeleteResult = await deleteRawCascade(r.domain, r.doc_id)
      const esErr = ret.es?.error
      const esPart = esErr
        ? `ES 失败：${esErr}`
        : `ES chunk=${ret.es?.chunk_deleted ?? 0}/seg=${ret.es?.segment_deleted ?? 0}/qa=${ret.es?.qa_deleted ?? 0}`
      message.success(
        `已级联删除：${esPart}；归档 ${ret.raw?.raw_deleted ? '已删' : '未删'}`,
        8,
      )
      load()
    } catch {
      /* ignore */
    } finally {
      setDeleting(null)
    }
  }

  // 知识类型过滤（前端筛：list 已含 knowledge_type 字段）
  const filteredRows = useMemo(
    () => (ktFilter ? rows.filter((r) => (r.knowledge_type || '') === ktFilter) : rows),
    [rows, ktFilter],
  )

  // 按领域 group by：保留领域在 rows 中的出现顺序（已按归档时间倒序），同域文件聚合
  const groups = useMemo(() => {
    const order: string[] = []
    const map = new Map<string, RawFileItem[]>()
    for (const r of filteredRows) {
      if (!map.has(r.domain)) {
        map.set(r.domain, [])
        order.push(r.domain)
      }
      map.get(r.domain)!.push(r)
    }
    return order.map((d) => ({ domain: d, files: map.get(d)! }))
  }, [filteredRows])

  const tableColumns = [
    {
      title: '文件名',
      dataIndex: 'filename',
      render: (fn: string, r: RawFileItem) => (fn ? fn : <Text type="secondary">（未命名 {r.doc_id}）</Text>),
    },
    {
      title: '知识类型',
      dataIndex: 'knowledge_type',
      width: 120,
      render: (kt: string) =>
        kt ? (
          <Tag color="geekblue">{KNOWLEDGE_TYPE_LABEL[kt] || kt}</Tag>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
    {
      title: 'doc_id',
      dataIndex: 'doc_id',
      width: 180,
      render: (id: string) => (
        <Tooltip title={id}>
          <Text code style={{ fontSize: 12 }}>
            {id.length > 20 ? `${id.slice(0, 20)}…` : id}
          </Text>
        </Tooltip>
      ),
    },
    {
      title: '原始大小',
      dataIndex: 'size',
      width: 110,
      render: (v: number) => humanSize(v),
    },
    {
      title: '加密后',
      dataIndex: 'enc_size',
      width: 110,
      render: (v: number) => <Text type="secondary">{humanSize(v)}</Text>,
    },
    {
      title: '归档时间',
      dataIndex: 'created_at',
      width: 170,
      render: (s: string) => s || '—',
    },
    {
      title: '操作',
      width: 180,
      render: (_: unknown, r: RawFileItem) => (
        <Space>
          <Button
            size="small"
            icon={<DownloadOutlined />}
            onClick={() => window.open(rawDownloadUrl(r.domain, r.doc_id), '_blank')}
          >
            下载
          </Button>
          <Popconfirm
            title={`删除归档文件？`}
            description={`将级联删除 ${domainLabel(r.domain)} 域 ES 中该文档的全部 chunk/segment/qa，并删除归档原件，不可恢复`}
            okText="确认删除"
            okButtonProps={{ danger: true }}
            cancelText="取消"
            onConfirm={() => doDelete(r)}
          >
            <Button
              size="small"
              danger
              icon={<DeleteOutlined />}
              loading={deleting === `${r.domain}/${r.doc_id}`}
            >
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ]

  return (
    <Card
      className="glass-card"
      style={{ borderRadius: 14 }}
      title={
        <Space>
          <SafetyCertificateOutlined style={{ color: tokens.primary }} />
          <Typography.Title level={5} style={{ margin: 0 }}>
            原始文件管理
          </Typography.Title>
        </Space>
      }
      extra={
        <Space>
          <Select
            allowClear
            placeholder="按领域过滤"
            style={{ width: 180 }}
            value={domainFilter}
            onChange={(v) => setDomainFilter(v || undefined)}
            options={domainOptions.map((m) => ({ label: m.name || domainLabel(m.code), value: m.code }))}
          />
          <Select
            allowClear
            placeholder="按知识类型过滤"
            style={{ width: 160 }}
            value={ktFilter}
            onChange={(v) => setKtFilter(v || undefined)}
            options={KNOWLEDGE_TYPE_OPTIONS}
          />
          <Button icon={<ReloadOutlined />} onClick={load} />
        </Space>
      }
    >
      <div style={{ marginBottom: 12, color: tokens.textSecondary, fontSize: 13 }}>
        归档原件以混淆密文保存于对象存储。删除将<span style={{ color: tokens.danger, fontWeight: 600 }}>级联清理</span>
        ES 中该文档的全部 chunk / segment / qa，并删除归档原件，确保前后数据一致。该操作不可恢复。
      </div>
      {!enabled ? (
        <Empty description="归档未启用（raw_store.enabled=false）" />
      ) : groups.length === 0 ? (
        <Empty description={loading ? '加载中…' : '暂无归档文件'} />
      ) : (
        <Collapse
          defaultActiveKey={groups.map((g) => g.domain)}
          items={groups.map((g) => {
            const totalBytes = g.files.reduce((s, f) => s + (f.size || 0), 0)
            // 分域内再按知识类型统计
            const ktCount = new Map<string, number>()
            for (const f of g.files) {
              const kt = f.knowledge_type || ''
              ktCount.set(kt, (ktCount.get(kt) || 0) + 1)
            }
            const ktTags = Array.from(ktCount.entries())
              .filter(([kt]) => kt)
              .map(([kt, n]) => (
                <Tag key={kt} color="geekblue" style={{ marginInlineEnd: 6 }}>
                  {KNOWLEDGE_TYPE_LABEL[kt] || kt} ×{n}
                </Tag>
              ))
            return {
              key: g.domain,
              label: (
                <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                  <Tag color="blue" style={{ margin: 0 }}>{domainLabel(g.domain)}</Tag>
                  <span style={{ fontWeight: 600, color: '#262626' }}>{g.files.length} 份文件</span>
                  <span style={{ color: tokens.textSecondary, fontSize: 13 }}>共 {humanSize(totalBytes)}</span>
                  {ktTags}
                </div>
              ),
              children: (
                <Table
                  rowKey={(r) => `${r.domain}/${r.doc_id}`}
                  size="small"
                  loading={loading}
                  dataSource={g.files}
                  pagination={{ pageSize: 10, showSizeChanger: true }}
                  locale={{ emptyText: <Empty description="该领域暂无归档文件" /> }}
                  columns={tableColumns}
                />
              ),
            }
          })}
        />
      )}
    </Card>
  )
}