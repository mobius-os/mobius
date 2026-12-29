// The people of a shared app as its owner sees them, over an in-page fake
// backend, and a chat reply's menu (sharedAppPeopleMounted.test.js). `?show=`
// picks people or reply. index.css comes last, as the built page may link the
// shared menu's styles after a component's own. `window.requests` lists what
// changed anything. Content invented.
import React from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { AppExtrasContext } from '../../components/AppExtras/appExtrasContext.js'
import { ReplyMenu } from '../../components/AppExtras/ReplyExtras.jsx'
import '../../components/AppExtras/AppExtras.css'
import SharedApp from '../../components/Projects/SharedApp.jsx'
import '../../index.css'

let members = [
  { id: 'owner', display_name: 'Ana', role: 'owner', you: true },
  { id: 'm1', display_name: 'Ben', role: 'editor' },
]
window.requests = []
window.fetch = async (input, init = {}) => {
  const path = new URL(String(input?.url || input), location.href).pathname
  const method = init.method || 'GET'
  if (method !== 'GET') window.requests.push([method, path, init.body && JSON.parse(init.body)])
  if (method === 'PATCH') members = members.map(person => (person.id === 'm1' ? { ...person, ...JSON.parse(init.body) } : person))
  if (method === 'DELETE') { members = members.filter(person => person.id !== 'm1'); return new Response(null, { status: 204 }) }
  if (path.endsWith('/collaboration')) return Response.json({ members, invites: [] })
  if (path.endsWith('/shared-apps/seeds')) return Response.json({ id: 'seeds', name: 'Seed swap', role: 'owner', project_id: 'garden' })
  return Response.json({})
}

const extras = { actions: () => [{ key: 'note', title: 'Save as a note', app: { id: 1, name: 'Notes' } }] }
const show = new URLSearchParams(location.search).get('show')
if (show === 'people') {
  localStorage.setItem('token', 'owner')
  history.replaceState(null, '', '/shared/app/seeds')
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    {show === 'people' ? <SharedApp />
      : <AppExtrasContext.Provider value={extras}><ReplyMenu slot="reply" read={() => ({})} /></AppExtrasContext.Provider>}
  </QueryClientProvider>,
)
