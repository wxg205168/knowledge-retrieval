import { useEffect, useState } from 'react'
import { Card, Row, Col, Spin, Typography } from 'antd'
import {
  FileTextOutlined,
  AppstoreOutlined,
  RiseOutlined,
} from '@ant-design/icons'
import { getStats } from '../api/stats'
import type { StatsData } from '../types/api'
import StatCard from '../components/StatCard'
import DomainBarChart from '../components/DomainBarChart'
import DomainNebulaChart from '../components/DomainNebulaChart'
import GovernancePanel from '../components/GovernancePanel'
import RawArchiveCard from '../components/RawArchiveCard'
import KnowledgeFlow from '../components/KnowledgeFlow'
import { tokens } from '../theme/tokens'

export default function Overview() {
  const [stats, setStats] = useState<StatsData | null>(null)
  const [loading, setLoading] = useState(true)

  const load = async () => {
    try {
      const d = await getStats()
      setStats(d)
    } catch {
      /* 错误已由 client 提示 */
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    load()
    const t = setInterval(load, 15000)
    return () => clearInterval(t)
  }, [])

  return (
    <Spin spinning={loading && !stats} tip="加载知识资产数据…">
      <div style={{ marginBottom: 16, minHeight: 40 }}>
        <Typography.Title level={4} style={{ margin: 0 }}>
          知识资产概览
        </Typography.Title>
      </div>

      {/* 知识处理流程：输入源 → 向量化 → 知识库 → RAG 输出 */}
      <Card
        className="glass-card glass-card-aurora"
        style={{ borderRadius: 14, marginBottom: 16, ['--accent' as never]: tokens.primary } as React.CSSProperties}
        bodyStyle={{ padding: '4px 8px' }}
      >
        <KnowledgeFlow />
      </Card>

      <Row gutter={[16, 16]}>
        <Col xs={24} sm={12} lg={8}>
          <StatCard
            icon={<FileTextOutlined />}
            label="文件总量"
            value={stats ? stats.total_files : 0}
            sub={
              <span style={{ color: tokens.success }}>
                <RiseOutlined /> {stats?.today_new_files ?? 0} 今日新增
              </span>
            }
          />
        </Col>
        <Col xs={24} sm={12} lg={8}>
          <StatCard
            icon={<AppstoreOutlined />}
            label="业务领域"
            value={stats ? stats.total_domains : 0}
            suffix="个"
            sub={<span>覆盖范围</span>}
            accent={tokens.success}
          />
        </Col>
        <Col xs={24} sm={12} lg={8}>
          <StatCard
            icon={<RiseOutlined />}
            label="今日入库"
            value={stats ? stats.today_new_files : 0}
            suffix="个"
            sub={<span>新增知识量</span>}
            accent={tokens.warning}
          />
        </Col>
      </Row>

      <Row gutter={[16, 16]} style={{ marginTop: 16, alignItems: 'stretch' }}>
        <Col xs={24} lg={14}>
          <Card
            className="glass-card glass-card-aurora"
            title="业务领域分布"
            style={{ borderRadius: 14, height: '100%', ['--accent' as never]: tokens.primary } as React.CSSProperties}
            headStyle={{ border: 'none' }}
            bodyStyle={{ height: 'calc(100% - 56px)', display: 'flex', flexDirection: 'column', position: 'relative', zIndex: 1 }}
          >
            <div style={{ flex: 1, minHeight: 320 }}>
              <DomainNebulaChart domains={stats?.domains || []} height="100%" />
            </div>
          </Card>
        </Col>
        <Col xs={24} lg={10}>
          <GovernancePanel stats={stats} />
        </Col>
      </Row>

      <Row gutter={[16, 16]} style={{ marginTop: 16, alignItems: 'stretch' }}>
        <Col xs={24} lg={12}>
          <Card
            className="glass-card glass-card-aurora"
            title="业务领域文件量分布"
            style={{ borderRadius: 14, height: '100%', ['--accent' as never]: '#9B7BFF' } as React.CSSProperties}
            headStyle={{ border: 'none' }}
            bodyStyle={{ position: 'relative', zIndex: 1 }}
          >
            <DomainBarChart domains={stats?.domains || []} height={320} />
          </Card>
        </Col>
        <Col xs={24} lg={12}>
          <RawArchiveCard stats={stats?.raw_store} />
        </Col>
      </Row>
    </Spin>
  )
}