// "Add an existing chat" over an in-page fake backend and the modelled shell
// history (projectChatLinkerMounted.test.js). `window.linked` holds what was
// filed, `window.failList` makes the next chat list fail. Content invented.
import React, { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectChatLinker from '../../components/Projects/ProjectChatLinker.jsx'
import { HistoryDismissProvider, useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import { confirmDialog } from '../confirmDialog.js'
import { shellHistory } from './dismissibleHistoryModel.mjs'
import '../../index.css'

const CHATS = [
  { id: 'c1', title: 'Trip budget', activity_at: '2026-12-03', has_messages: true, project: { id: 'q', name: 'Holidays' } },
  { id: 'c2', title: 'Seed list', activity_at: '2026-12-02', has_messages: true, project: null },
]
const json = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } })
window.linked = []
window.fetch = async (input, options) => {
  const path = new URL(typeof input === 'string' ? input : input.url, location.href).pathname
  const link = path.match(/\/chats\/([^/]+)\/link$/)
  if (link && options?.method === 'PUT') { window.linked.push(link[1]); return json({}) }
  if (path.endsWith('/chats')) return window.failList ? json({ detail: 'Offline' }, 503) : json(CHATS)
  return json({})
}

const history = shellHistory()
window.goBack = () => history.back()
window.client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
// The app-wide confirmation, once used, keeps its place in the page.
window.askSomethingElse = () => { void confirmDialog({ title: 'Something else?' }) }

function Project() {
  const [open, setOpen] = useState(false)
  const { open: pushOpen, close } = useHistoryDismiss(() => setOpen(false))
  return <>
    <button type="button" onClick={() => { pushOpen(); setOpen(true) }}>Add an existing chat</button>
    {open && <ProjectChatLinker projectId="p" projectName="Garden" onClose={close} />}
  </>
}
createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={window.client}>
    <HistoryDismissProvider openHistoryDismiss={history.open} closeHistoryDismiss={history.close} unregisterHistoryDismiss={history.unregister}>
      <Project />
    </HistoryDismissProvider>
  </QueryClientProvider>,
)
