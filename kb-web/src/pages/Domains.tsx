import { useEffect, useState } from 'react'
import {
  Card,
  Table,
  Button,
  Modal,
  Input,
  Form,
  Space,
  Tag,
  Drawer,
  List,
  Popconfirm,
  message,
  Typography,
} from 'antd'
import { PlusOutlined, DeleteOutlined, EyeOutlined, ReloadOutlined } from '@ant-design/icons'
import { getStats } from '../api/stats'
import { listDomains, createDomain, deleteDomain, listDomainFiles } from '../api/domains'
import type { StatsData, DomainFile, DomainStat, DomainMeta } from '../types/api'
import { tokens } from '../theme/tokens'
import { domainLabel, setDomainLabel, removeDomainLabel } from '../domain-labels'

// 列表行：在 DomainStat 基础上并入后端元数据（中文名/描述）
type DomainRow = DomainStat & { name?: string; desc?: string }

export default function Domains() {
  const [rows, setRows] = useState<DomainRow[]>([])
  const [loading, setLoading] = useState(false)
  const [createOpen, setCreateOpen] = useState(false)
  const [form] = Form.useForm()
  const [creating, setCreating] = useState(false)

  const [filesDrawer, setFilesDrawer] = useState<{ domain: string; files: DomainFile[]; loading: boolean } | null>(null)

  const load = async () => {
    setLoading(true)
    try {
      // stats 提供文件/切片计数，listDomains 提供权威中文名/描述；并行拉取后按 code 合并
      const [s, metas] = await Promise.all([
        getStats().catch(() => null as StatsData | null),
        listDomains().catch(() => [] as DomainMeta[]),
      ])
      const metaMap = new Map((metas || []).map((m) => [m.code, m]))
      if (s?.domains?.length) {
        setRows(
          s.domains.map((d) => ({
            ...d,
            name: metaMap.get(d.domain)?.name ?? '',
            desc: metaMap.get(d.domain)?.desc ?? '',
          })),
        )
      } else {
        // 兜底：无 stats 时用 listDomains 元数据列出
        setRows(
          (metas || []).map((m) => ({
            domain: m.code,
            name: m.name,
            desc: m.desc,
            file_count: 0,
            chunk_count: 0,
            today_new: 0,
            tagged_files: 0,
          })),
        )
      }
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    load()
  }, [])

  const doCreate = async () => {
    const v = await form.validateFields()
    const english = String(v.english || '').trim()
    const chinese = String(v.chinese || '').trim()
    const desc = String(v.desc || '').trim()
    setCreating(true)
    try {
      // 把中文名/描述一起发后端持久化（后端为权威来源）；localStorage 标签保留作本地兜底
      await createDomain({ code: english, name: chinese, desc })
      setDomainLabel(english, chinese)
      message.success(`领域 ${chinese}（${english}）创建成功`)
      setCreateOpen(false)
      form.resetFields()
      load()
    } catch {
      /* ignore */
    } finally {
      setCreating(false)
    }
  }

  // 中文名展示：优先后端元数据 name，缺失时回退 domainLabel（硬编码表 + localStorage 兜底）
  const rowName = (r: DomainRow) => r.name || domainLabel(r.domain)

  const doDelete = async (domain: string) => {
    try {
      await deleteDomain(domain)
      removeDomainLabel(domain)
      message.success(`领域 ${domainLabel(domain)} 已删除`)
      load()
    } catch {
      /* ignore */
    }
  }

  const viewFiles = async (domain: string) => {
    setFilesDrawer({ domain, files: [], loading: true })
    try {
      const files = await listDomainFiles(domain)
      setFilesDrawer({ domain, files: files || [], loading: false })
    } catch {
      setFilesDrawer({ domain, files: [], loading: false })
    }
  }

  return (
    <div>
      <Card
        className="glass-card"
        style={{ borderRadius: 14 }}
        title={<Typography.Title level={5} style={{ margin: 0 }}>领域管理</Typography.Title>}
        extra={
          <Space>
            <Button icon={<ReloadOutlined />} onClick={load} />
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>
              新建领域
            </Button>
          </Space>
        }
      >
        <Table
          rowKey="domain"
          loading={loading}
          dataSource={rows}
          pagination={{ pageSize: 10, showSizeChanger: false }}
          columns={[
            {
              title: '领域',
              dataIndex: 'domain',
              render: (d: string) => (
                <span>
                  <Tag color="blue">{domainLabel(d)}</Tag>
                  <span style={{ color: tokens.textSecondary, fontSize: 14 }}>{d}</span>
                </span>
              ),
            },
            {
              title: '中文名',
              dataIndex: 'name',
              render: (_: string, r: DomainRow) => (
                <span style={{ fontSize: 14 }}>{rowName(r)}</span>
              ),
            },
            {
              title: '描述',
              dataIndex: 'desc',
              render: (v: string) =>
                v ? (
                  <span style={{ color: tokens.textSecondary, fontSize: 13 }}>{v}</span>
                ) : (
                  <span style={{ color: tokens.textSecondary, fontSize: 13 }}>—</span>
                ),
            },
            { title: '文件数', dataIndex: 'file_count', sorter: (a, b) => a.file_count - b.file_count, width: 120 },
            { title: '切片数', dataIndex: 'chunk_count', width: 140, render: (v: number) => v?.toLocaleString() },
            { title: '今日新增', dataIndex: 'today_new', width: 100 },
            { title: '带标签文件', dataIndex: 'tagged_files', width: 120 },
            {
              title: '操作',
              width: 240,
              render: (_, r) => (
                <Space>
                  <Button size="small" icon={<EyeOutlined />} onClick={() => viewFiles(r.domain)}>
                    查看文件
                  </Button>
                  <Popconfirm
                    title={`删除领域 ${r.domain}？`}
                    description="将级联清空 ES 索引与 PG 结构化表，不可恢复"
                    okText="确认删除"
                    okButtonProps={{ danger: true }}
                    cancelText="取消"
                    onConfirm={() => doDelete(r.domain)}
                  >
                    <Button size="small" danger icon={<DeleteOutlined />}>
                      删除
                    </Button>
                  </Popconfirm>
                </Space>
              ),
            },
          ]}
        />
      </Card>

      <Modal
        open={createOpen}
        title="新建知识域"
        okText="创建"
        cancelText="取消"
        confirmLoading={creating}
        onOk={doCreate}
        onCancel={() => setCreateOpen(false)}
      >
        <Form form={form} layout="vertical">
          <Form.Item
            name="chinese"
            label="中文名称"
            rules={[
              { required: true, message: '请输入领域中文名称' },
              { whitespace: true, message: '中文名称不能为空白字符' },
            ]}
          >
            <Input placeholder="如 上交所、期货业务" maxLength={32} />
          </Form.Item>
          <Form.Item
            name="english"
            label="英文名称（domain 标识）"
            extra="只能由小写字母和数字组成，将作为 ES 索引与 PG 表前缀"
            rules={[
              { required: true, message: '请输入领域英文名称' },
              {
                pattern: /^[a-z0-9]+$/,
                message: '只能由小写字母和数字组成',
              },
            ]}
          >
            <Input placeholder="如 sse、futures" maxLength={32} />
          </Form.Item>
          <Form.Item name="desc" label="领域描述（选填）" extra="供展示与 LLM 领域检测参考，可留空">
            <Input.TextArea placeholder="如 上海证券交易所上市、交易、披露规则" maxLength={120} rows={2} />
          </Form.Item>
          <div style={{ color: tokens.textSecondary, fontSize: 14 }}>
            将初始化 Elasticsearch 索引与 PG 结构化表（{`{english}_chunk_store / segment_store / qa_store / rule_store`}）。
          </div>
        </Form>
      </Modal>

      <Drawer
        open={!!filesDrawer}
        title={`领域文件 · ${domainLabel(filesDrawer?.domain || '')}`}
        onClose={() => setFilesDrawer(null)}
        width={520}
      >
        <List
          loading={filesDrawer?.loading}
          dataSource={filesDrawer?.files || []}
          locale={{ emptyText: '该领域暂无文件' }}
          renderItem={(f) => (
            <List.Item>
              <List.Item.Meta
                avatar={<span style={{ fontSize: 20 }}>📄</span>}
                title={f.file_name}
                description={<span style={{ fontSize: 14, color: tokens.textSecondary }}>doc_id: {f.doc_id}</span>}
              />
            </List.Item>
          )}
        />
      </Drawer>
    </div>
  )
}