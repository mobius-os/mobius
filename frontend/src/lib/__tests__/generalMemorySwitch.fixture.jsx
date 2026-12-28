// A project's Memory page, for generalMemorySwitchMounted.test.js.
// `?compact=1` lays it out as on a phone, `?light=1` uses the light theme,
// `?shared=1` shares the project and `?member=viewer` is a read-only member.
// `window.refuse` makes saving the choice fail.
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectSettings from '../../components/Projects/ProjectSettings.jsx'
import '../../index.css'

const query = new URLSearchParams(window.location.search)
const light = query.get('light')
if (light) document.documentElement.dataset.theme = 'light'
// The stock theme's surfaces, which the server otherwise adds.
document.head.insertAdjacentHTML('beforeend', `<style>:root { ${light
  ? '--bg: #ffffff; --surface: #f6f5f3; --surface-2: #e8e6e2; --text: #1c1b1a;'
  : '--bg: #000000; --surface: #171717; --surface-2: #212121; --text: #f5f5f5;'} }</style>`)
const member = query.get('member')
const shared = Boolean(query.get('shared'))
const general = { enabled: true, locked: shared }
const knowledge = () => ({
  paths: { instructions: 'AGENTS.md', memory: '.mobius/memory.md', skills: '.mobius/skills' },
  instructions: { path: 'AGENTS.md' }, skills: [], review_pending: false, ...(!member && { general_memory: { ...general } }),
})
const OVERVIEW = { id: '.overview', title: 'Overview', type: 'overview', path: '.mobius/memory.md', description: '', topics: [], updated: '' }
window.fetch = async (url, { body } = {}) => {
  const { pathname } = new URL(String(url), window.location.href)
  if (pathname.endsWith('/knowledge/general-memory')) {
    if (window.refuse) return Response.json({ detail: 'Not now.' }, { status: 503 })
    general.enabled = JSON.parse(body).enabled
    return Response.json(knowledge())
  }
  if (pathname.endsWith('/knowledge')) {
    const answer = Response.json(knowledge())
    await window.held
    return answer
  }
  if (pathname.endsWith('/knowledge/notes')) return Response.json({ nodes: [OVERVIEW], edges: [], truncated: false, waiting: [], left_out: [], filing: false, filing_failed: false })
  if (pathname.endsWith('/file')) return Response.json({ content: 'A small garden, run by two people.', revision: 'm1' })
  return Response.json({})
}

const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
// A refresh that read the project now and answers only at `window.release()`.
window.holdRefresh = () => {
  window.held = new Promise(resolve => { window.release = resolve })
  void client.refetchQueries({ queryKey: ['projects', 'knowledge', 'p1'], exact: true })
}
createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={client}>
    <div className={query.get('compact') ? 'project-workspace--compact' : ''} style={{ height: '100dvh', display: 'grid' }}>
      <ProjectSettings project={{ id: 'p1', name: 'Garden', shared }} section="memory" onSection={() => {}} membership={member ? { role: member, members: [] } : null} />
    </div>
  </QueryClientProvider>,
)
