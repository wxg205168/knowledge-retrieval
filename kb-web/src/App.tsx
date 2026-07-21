import { Routes, Route, Navigate } from 'react-router-dom'
import MainLayout from './layouts/MainLayout'
import WorkspaceLayout from './layouts/WorkspaceLayout'
import Overview from './pages/Overview'
import Ingest from './pages/Ingest'
import Search from './pages/Search'
import RawFiles from './pages/RawFiles'
import Domains from './pages/Domains'
import Workspace from './pages/Workspace'

export default function App() {
  return (
    <Routes>
      {/* 数字孪生工作台（主入口） */}
      <Route path="/" element={<WorkspaceLayout />}>
        <Route index element={<Workspace />} />
      </Route>
      {/* 管理后台（深色） */}
      <Route path="/admin" element={<MainLayout />}>
        <Route index element={<Overview />} />
        <Route path="ingest" element={<Ingest />} />
        <Route path="search" element={<Search />} />
        <Route path="raw-files" element={<RawFiles />} />
        <Route path="domains" element={<Domains />} />
        <Route path="*" element={<Navigate to="/admin" replace />} />
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  )
}