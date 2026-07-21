import { Modal, Alert } from 'antd'
import { domainLabel } from '../domain-labels'
import { tokens } from '../theme/tokens'

interface Props {
  open: boolean
  fileName: string
  domain?: string
  onConfirm: () => void
  onCancel: () => void
  loading?: boolean
}

export default function DeleteConfirmModal({ open, fileName, domain, onConfirm, onCancel, loading }: Props) {
  return (
    <Modal
      open={open}
      title="确认移除知识文件？"
      okText="确认"
      cancelText="取消"
      okButtonProps={{ danger: true, loading }}
      onOk={onConfirm}
      onCancel={onCancel}
    >
      <div style={{ marginBottom: 12, color: tokens.text }}>
        文件：
        <b>{fileName}</b>
        {domain && (
          <>
            {' '}
            （领域：<b>{domainLabel(domain)}</b>）
          </>
        )}
      </div>
      <Alert
        type="warning"
        showIcon
        message="将执行以下影响："
        description={
          <ul style={{ margin: 0, paddingLeft: 20 }}>
            <li>删除 Elasticsearch 索引（chunk/segment/qa/rule）</li>
            <li>更新知识库状态</li>
          </ul>
        }
      />
    </Modal>
  )
}