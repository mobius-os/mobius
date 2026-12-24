// The notification tray with one deleted project's Undo, for
// recoverProjectTray.test.js: the real tray, question and recovery request,
// with the server's answers faked. `window.recoveries` lists what each request
// chose; `window.failNext` refuses the next request that made a choice. The
// first answer, the question, waits for `window.answerQuestion()`, so a test
// can press again while that request is still out.
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import NotificationCenter from '../../NotificationBell/NotificationCenter.jsx'
import { recoverProjectAsking } from '../../../lib/recoverProject.js'
import '../../../index.css'

window.recoveries = []
const questionAnswered = new Promise(resolve => { window.answerQuestion = resolve })
const deletedAt = new Date(Date.now() - 60_000).toISOString()
const deleted = {
  id: 'n1', title: 'Deleted “Trip plan”', body: 'Undo within 7 days.', source_type: 'system', sent_at: deletedAt,
  read_at: null, seen_at: null,
  actions: [{
    action: 'recover_project', title: 'Undo', resource_type: 'project', resource_id: 'p1',
    resource_generation: 'a'.repeat(64), deleted_at: deletedAt, expires_at: new Date(Date.now() + 86_400_000).toISOString(),
  }],
}
const answer = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
window.fetch = async input => {
  const url = new URL(typeof input === 'string' ? input : input.url, location.href)
  if (url.pathname.endsWith('/projects/p1/recover')) {
    const choice = url.searchParams.get('link_access')
    window.recoveries.push(choice)
    if (!choice) {
      await questionAnswered
      return answer({ detail: { code: 'link_access_choice', message: 'Choose.', link_members: 2, open_links: 1 } }, 409)
    }
    if (window.failNext) {
      window.failNext = false
      return answer({ detail: 'Project files are unavailable.' }, 409)
    }
    return answer({ id: 'p1', completed_at: new Date().toISOString(), chats: [] })
  }
  if (url.pathname.endsWith('/unread-count') || url.pathname.endsWith('/new-count')) return answer({ count: 1 })
  if (url.pathname.endsWith('/notifications')) return answer([deleted])
  return answer({})
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <header style={{ display: 'flex', justifyContent: 'flex-end', padding: 8 }}>
      <NotificationCenter onRecoveryAction={async (id, action) => {
        const recovered = await recoverProjectAsking(action.resourceId, { notification_id: id })
        return recovered ? { completedAt: recovered.completed_at } : { cancelled: true }
      }} />
    </header>
  </QueryClientProvider>,
)
