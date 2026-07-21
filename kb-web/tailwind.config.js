/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  // 关闭 preflight 以避免与 antd 基础样式冲突；手写少量 reset 在 index.css
  corePlugins: { preflight: false },
  theme: {
    extend: {
      colors: {
        base: '#eef2f7',
        panel: '#ffffff',
        panel2: '#f1f5f9',
        cyan: { glow: '#0891b2' },
        emerald: { glow: '#059669' },
        line: 'rgba(148,163,184,0.25)',
      },
      fontFamily: {
        sans: ["Inter", "-apple-system", "BlinkMacSystemFont", "'Segoe UI'", "'PingFang SC'", "'Microsoft YaHei'", "sans-serif"],
        mono: ["ui-monospace", "SFMono-Regular", "Menlo", "Consolas", "monospace"],
      },
      boxShadow: {
        neon: '0 8px 30px rgba(15,23,42,0.08)',
        glow: '0 0 14px rgba(8,145,178,0.18)',
      },
      keyframes: {
        flowMove: {
          '0%': { backgroundPosition: '200% 0' },
          '100%': { backgroundPosition: '-200% 0' },
        },
        ripple: {
          '0%': { transform: 'scale(0.5)', opacity: 0.5 },
          '100%': { transform: 'scale(2.4)', opacity: 0 },
        },
        floaty: {
          '0%,100%': { transform: 'translateY(0)' },
          '50%': { transform: 'translateY(-5px)' },
        },
      },
      animation: {
        flowMove: 'flowMove 2.4s linear infinite',
        ripple: 'ripple 1.4s ease-out infinite',
        floaty: 'floaty 4s ease-in-out infinite',
      },
    },
  },
  plugins: [],
}