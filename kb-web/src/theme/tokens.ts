// 浅色数字孪生令牌
import { theme as antdBaseTheme } from 'antd'

export const tokens = {
  // 底色
  base: '#eef2f7',
  panel: '#ffffff',
  panel2: '#f1f5f9',
  // 主色（霓虹青，浅色下用更深的 cyan-600 保证对比）
  primary: '#0891b2',
  primaryHover: '#06b6d4',
  primaryLight: '#22d3ee',
  primaryBg: 'rgba(8,145,178,0.10)',
  primaryBgDeep: 'rgba(8,145,178,0.18)',
  // 辅色
  emerald: '#059669',
  warning: '#d97706',
  danger: '#dc2626',
  success: '#059669',
  // 文本
  text: '#1e293b',
  textSecondary: '#475569',
  textMuted: '#64748b',
  // 线
  line: 'rgba(148,163,184,0.25)',
  // 旧别名（管理页兼容）
  glassBg: 'rgba(255,255,255,0.82)',
  glassBorder: 'rgba(8,145,178,0.20)',
  shadow: '0 8px 30px rgba(15,23,42,0.08)',
  shadowHover: '0 8px 40px rgba(8,145,178,0.12)',
  bgGradientStart: '#eef2f7',
  bgGradientEnd: '#e2e8f0',
  // 图表序列色
  chartColors: ['#0891b2', '#059669', '#6366f1', '#d97706', '#db2777', '#14b8a6', '#dc2626', '#7c3aed'],
} as const

export const antdTheme = {
  algorithm: antdBaseTheme.defaultAlgorithm,
  token: {
    colorPrimary: tokens.primary,
    colorInfo: tokens.primary,
    colorSuccess: tokens.success,
    colorWarning: tokens.warning,
    colorError: tokens.danger,
    borderRadius: 10,
    colorBgContainer: 'rgba(255,255,255,0.92)',
    colorBgElevated: '#ffffff',
    colorBgBase: tokens.base,
    colorText: tokens.text,
    colorTextSecondary: tokens.textSecondary,
    colorBorder: tokens.line,
    colorBorderSecondary: 'rgba(148,163,184,0.18)',
    fontSize: 15,
    fontSizeSM: 13,
    fontSizeLG: 17,
    fontSizeXL: 20,
    fontSizeHeading1: 34,
    fontSizeHeading2: 28,
    fontSizeHeading3: 22,
    fontSizeHeading4: 20,
    fontFamily:
      "Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif",
  },
  components: {
    Card: {
      colorBgContainer: 'rgba(255,255,255,0.9)',
      borderColor: tokens.line,
    },
    Menu: {
      itemSelectedBg: tokens.primaryBg,
      itemSelectedColor: tokens.primary,
      itemColor: tokens.textSecondary,
      itemHoverBg: 'rgba(8,145,178,0.06)',
    },
    Layout: {
      headerBg: 'rgba(255,255,255,0.85)',
      siderBg: 'rgba(255,255,255,0.6)',
      bodyBg: tokens.base,
    },
  },
} as const