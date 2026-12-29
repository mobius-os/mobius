// An app's model controls over an "app" whose one button opens them, for
// appModelControlsMounted.test.js. `?x=&y=` puts that button's middle there,
// `?slow=1` leaves the model list loading until `window.load()` and
// `?slow=choices` the picker's saved choices for eight models, `?failed=1` cannot
// read those choices, `?light=1` uses the light theme. `window.saves` lists
// every write and `window.reads` counts the choices' reads.
import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import AppModelControls from '../../components/AppCanvas/AppModelControls.jsx'
import { authQueries, modelQueries, settingsQueries } from '../../hooks/queries.js'
import '../../index.css'
import '../../components/AppCanvas/AppCanvas.css'

const query = new URLSearchParams(window.location.search)
const light = query.get('light')
if (light) document.documentElement.dataset.theme = 'light'
// The stock theme's surfaces, which the server otherwise adds.
document.head.insertAdjacentHTML('beforeend', `<style>:root { ${light
  ? '--bg: #ffffff; --surface: #f6f5f3; --surface-2: #e8e6e2; --text: #1c1b1a; --muted: #6b6862; --border: #dedbd5;'
  : '--bg: #000000; --surface: #171717; --surface-2: #212121; --text: #f5f5f5; --muted: #a0a0a0; --border: #333;'} }</style>`)

const row = (provider, model) => ({ provider, enabled: true, model, effort: 'medium' })
const settings = { provider: 'claude', background_agents: { providers: [row('claude', 'claude-x'), row('app-52', 'glm'), row('codex', 'gpt-x')] } }
const prefs = { hidden_ids: ['tuned'] }
window.saves = []
window.reads = 0
const failed = query.get('failed')
window.fetch = async (url, { method = 'GET', body } = {}) => {
  if (method !== 'GET') window.saves.push(JSON.parse(body))
  if (failed && String(url).includes('prefs')) {
    window.reads += 1
    return Response.json({ detail: 'Down.' }, { status: 503 })
  }
  return Response.json(String(url).includes('prefs') ? prefs : settings)
}

const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
client.setQueryData(settingsQueries.owner.key, settings)
const slow = query.get('slow')
function load(key, data, held) {
  if (!held) return client.setQueryData(key, data)
  client.setQueryDefaults(key, { queryFn: () => new Promise(resolve => { window.load = () => resolve(data) }) })
  return client.prefetchQuery({ queryKey: key })
}
if (!failed) void load(modelQueries.prefs.key, prefs, slow === 'choices')
client.setQueryData(authQueries.provider.statuses.key, Object.fromEntries(['claude', 'codex', 'app-52'].map(id => [id, {
  name: id === 'app-52' ? 'Example Lab' : id, configured: true, authenticated: true, available: true,
}])))
const registry = { providers: {
  claude: [{ id: 'claude-x', label: 'Claude X' }], codex: [{ id: 'gpt-x', label: 'GPT X' }],
  'app-52': [{ id: 'glm', label: 'GLM' }, { id: 'tuned', label: 'My tuned model' },
    ...(slow === 'choices' ? [1, 2, 3, 4, 5, 6] : []).map(n => ({ id: `extra-${n}`, label: `Extra ${n}` }))],
} }
void load(modelQueries.registry.key, registry, slow === '1')

function App() {
  const [open, setOpen] = useState(false)
  return (
    <div style={{ position: 'fixed', inset: 0 }}>
      <button type="button" onClick={() => setOpen(true)} style={{
        position: 'absolute', left: `${query.get('x') || 200}px`, top: `${query.get('y') || 60}px`, transform: 'translate(-50%, -50%)',
      }}>App button</button>
      {open && <AppModelControls appId={52} onClose={() => setOpen(false)} />}
    </div>
  )
}
createRoot(document.getElementById('root')).render(<QueryClientProvider client={client}><App /></QueryClientProvider>)
