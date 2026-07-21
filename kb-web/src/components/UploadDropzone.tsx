import { Upload, message } from 'antd'
import { InboxOutlined } from '@ant-design/icons'
import { motion, AnimatePresence } from 'framer-motion'
import { useState } from 'react'
import type { UploadFile } from 'antd'

const { Dragger } = Upload

export interface ParsedFile {
  file_name: string
  content: string // base64
  size: number
  uid: string
}

interface Props {
  accept?: string
  onFiles: (files: ParsedFile[]) => void
  multiple?: boolean
}

const ACCEPT = '.pdf,.docx,.txt,.xlsx,.pptx,.doc,.xls'

function readFileAsBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => {
      const result = reader.result as string
      // result = "data:...;base64,XXXX" —— 后端期望纯 base64
      const idx = result.indexOf(',')
      resolve(idx >= 0 ? result.slice(idx + 1) : result)
    }
    reader.onerror = reject
    reader.readAsDataURL(file)
  })
}

export default function UploadDropzone({ onFiles, multiple = true }: Props) {
  const [drag, setDrag] = useState(false)
  const [burst, setBurst] = useState(0) // 粒子吸入动画触发器

  return (
    <motion.div
      animate={{ scale: drag ? 1.02 : 1 }}
      transition={{ type: 'spring', stiffness: 300, damping: 18 }}
      style={{ position: 'relative' }}
    >
      {/* 拖入态波纹与高亮层 */}
      <AnimatePresence>
        {drag && (
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            className="ripple-surface"
            style={{
              position: 'absolute',
              inset: 0,
              borderRadius: 12,
              background: 'radial-gradient(circle at center, rgba(22,119,255,0.12), transparent 70%)',
              pointerEvents: 'none',
              zIndex: 1,
            }}
          />
        )}
      </AnimatePresence>

      {/* 粒子吸入：松手时短暂播放 */}
      <AnimatePresence>
        {burst > 0 && (
          <motion.div
            key={burst}
            initial={{ opacity: 0.8, scale: 1 }}
            animate={{ opacity: 0, scale: 0.2 }}
            transition={{ duration: 0.7, ease: 'easeIn' }}
            style={{
              position: 'absolute',
              inset: 0,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              pointerEvents: 'none',
              zIndex: 2,
            }}
          >
            {[0, 1, 2, 3, 4, 5].map((i) => (
              <motion.span
                key={i}
                initial={{ x: (i - 2.5) * 60, y: (i % 2 ? -50 : 50), opacity: 1, scale: 1 }}
                animate={{ x: 0, y: 0, opacity: 0, scale: 0 }}
                transition={{ duration: 0.7, ease: 'easeIn' }}
                style={{
                  position: 'absolute',
                  width: 8,
                  height: 8,
                  borderRadius: '50%',
                  background: tokens_particle(i),
                  boxShadow: '0 0 8px rgba(22,119,255,0.6)',
                }}
              />
            ))}
          </motion.div>
        )}
      </AnimatePresence>

      <div
        onDragEnter={(e) => { e.preventDefault(); setDrag(true) }}
        onDragOver={(e) => { e.preventDefault(); setDrag(true) }}
        onDragLeave={(e) => { e.preventDefault(); setDrag(false) }}
        onDrop={(e) => { e.preventDefault(); setDrag(false); setBurst((b) => b + 1) }}
        style={{ position: 'relative', zIndex: 3, borderRadius: 12 }}
      >
        <Dragger
          accept={ACCEPT}
          multiple={multiple}
          showUploadList={false}
          beforeUpload={async (file) => {
            const ok = await readFileAsBase64(file)
            onFiles([
              {
                file_name: file.name,
                content: ok,
                size: file.size,
                uid: (file as File & { uid?: string }).uid || `${file.name}-${file.size}`,
              },
            ])
            setBurst((b) => b + 1)
            return Upload.LIST_IGNORE // 不走默认上传
          }}
          onChange={({ file }: { file: UploadFile }) => {
            if (file.status === 'error') message.error(`${file.name} 读取失败`)
          }}
        >
          <p className="ant-upload-drag-icon">
            <motion.span
              animate={{ y: [0, -8, 0] }}
              transition={{ duration: 2.4, repeat: Infinity, ease: 'easeInOut' }}
              style={{ display: 'inline-block' }}
            >
              <InboxOutlined style={{ fontSize: 50 }} />
            </motion.span>
          </p>
          <p className="ant-upload-text" style={{ fontSize: 18, fontWeight: 600 }}>
            拖拽上传行业语料文件
          </p>
          <p className="ant-upload-hint">
            支持 PDF · Word · Excel · TXT &nbsp;|&nbsp; AI 自动分析文件内容
          </p>
        </Dragger>
      </div>
    </motion.div>
  )
}

// 粒子配色（蓝→青→绿，吸入态视觉）
function tokens_particle(i: number): string {
  const palette = ['#1677FF', '#096DD9', '#13C2C2', '#36CFCB', '#52C41A', '#9B7BFF']
  return palette[i % palette.length]
}