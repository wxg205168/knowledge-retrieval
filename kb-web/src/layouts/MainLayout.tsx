import { useMemo } from 'react'
import { Layout, Menu } from 'antd'
import {
  DashboardOutlined,
  CloudUploadOutlined,
  SearchOutlined,
  AppstoreOutlined,
  RobotOutlined,
  DatabaseOutlined,
} from '@ant-design/icons'
import { Outlet, useLocation, useNavigate, Link } from 'react-router-dom'
import { tokens } from '../theme/tokens'

const { Header, Sider, Content } = Layout

const menuItems = [
  { key: '/admin', icon: <DashboardOutlined />, label: '首页总览' },
  { key: '/admin/ingest', icon: <CloudUploadOutlined />, label: '文件入库' },
  { key: '/admin/raw-files', icon: <DatabaseOutlined />, label: '文件管理' },
  { key: '/admin/search', icon: <SearchOutlined />, label: '问答检索' },
  { key: '/admin/domains', icon: <AppstoreOutlined />, label: '领域管理' },
]

export default function MainLayout() {
  const navigate = useNavigate()
  const location = useLocation()
  const selected = useMemo(() => {
    const match = menuItems
      .map((m) => m.key)
      .filter((k) => location.pathname.startsWith(k))
      .sort((a, b) => b.length - a.length)[0]
    return match || '/admin'
  }, [location.pathname])

  return (
    <Layout style={{ minHeight: '100%', background: tokens.base }}>
      <Header
        style={{
          height: 64,
          lineHeight: '64px',
          background: 'rgba(255,255,255,0.85)',
          backdropFilter: 'blur(12px)',
          borderBottom: '1px solid rgba(34,211,238,0.12)',
          display: 'flex',
          alignItems: 'center',
          padding: '0 24px',
          position: 'sticky',
          top: 0,
          zIndex: 10,
        }}
      >
        <Link to="/" className="flex items-center" style={{ textDecoration: 'none' }}>
          <div
            className="float-y"
            style={{
              width: 40,
              height: 40,
              borderRadius: 12,
              background: `linear-gradient(135deg, ${tokens.primary}, ${tokens.emerald})`,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              color: '#0f172a',
              fontSize: 22,
              boxShadow: `0 8px 22px ${tokens.primary}55`,
            }}
          >
            <RobotOutlined />
          </div>
          <span className="shimmer" style={{ marginLeft: 12, fontSize: 22, fontWeight: 700, lineHeight: 1 }}>
            行业语料智能问答系统
          </span>
        </Link>
        <div style={{ marginLeft: 18, fontSize: 14, color: tokens.textSecondary, borderLeft: '1px solid rgba(34,211,238,0.18)', paddingLeft: 18 }}>
          AI驱动 · 多领域知识融合 · 可信度可溯
        </div>
        <div style={{ flex: 1 }} />
        <div
          style={{
            fontSize: 13,
            color: tokens.primary,
            background: tokens.primaryBg,
            padding: '4px 14px',
            borderRadius: 16,
            fontWeight: 600,
            fontFamily: 'ui-monospace, monospace',
          }}
        >
          ✦ ADMIN CONSOLE
        </div>
      </Header>

      <Layout style={{ background: tokens.base }}>
        <Sider
          width={210}
          style={{
            background: 'rgba(255,255,255,0.6)',
            backdropFilter: 'blur(8px)',
            borderRight: '1px solid rgba(34,211,238,0.08)',
          }}
        >
          <Menu
            mode="inline"
            selectedKeys={[selected]}
            className="menu-glow"
            style={{ background: 'transparent', borderInlineEnd: 'none', marginTop: 12, color: tokens.textSecondary }}
            items={menuItems}
            onClick={({ key }) => navigate(key)}
          />
        </Sider>
        <Content className="tech-bg" style={{ padding: 20, overflow: 'auto' }}>
          <Outlet />
        </Content>
      </Layout>
    </Layout>
  )
}