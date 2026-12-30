// The real Settings screen with made-up data, for devicesSettings.test.js and
// for looking at Settings › Devices and Shared Möbius without the owner's own
// machines, people or handles. Every /api request is answered here from the
// fixture below; `?theme=light` paints the light palette, `?guest=1` signs in
// as a shared-browser guest, and `?settings=<id>` opens that section.
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import '../../index.css'
import { deviceFixture } from './devicesFixtureData.js'

const params = new URLSearchParams(location.search)
const mode = params.get('theme') === 'light' ? 'light' : 'dark'
document.documentElement.setAttribute('data-theme', mode)
// A host may serve the default palette at /__theme/<mode>.css.
const themeCss = await fetch(`/__theme/${mode}.css`).then(r => (r.ok ? r.text() : '')).catch(() => '')
if (themeCss) {
  const { applyThemeToDom } = await import('../themeService.js')
  applyThemeToDom(themeCss, mode === 'light' ? '#ffffff' : '#000000', mode, { animate: false })
}
window.__fixture = deviceFixture()
window.__requests = []

const realFetch = window.fetch.bind(window)
window.fetch = async (input, init = {}) => {
  const url = new URL(typeof input === 'string' ? input : input.url, location.origin)
  if (!url.pathname.startsWith('/api/')) return realFetch(input, init)
  const method = (init.method || 'GET').toUpperCase()
  window.__requests.push(`${method} ${url.pathname}${url.search}`)
  const answer = window.__fixture.answer(method, url.pathname.slice(4), url, init.body ? JSON.parse(init.body) : null)
  const [status, body] = answer || [404, { detail: 'Not Found' }]
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

if (params.get('guest') === '1') {
  const { beginSharedBrowserAuth } = await import('../../api/client.js')
  beginSharedBrowserAuth()
}
const { default: SettingsView } = await import('../../components/SettingsView/SettingsView.jsx')
const { settingsFocusRequest, settingsSectionOrNull } = await import('../settingsSections.js')
const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } })
const section = settingsSectionOrNull(params.get('settings'))
createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={queryClient}>
    <div className="shell__settings-view" style={{ container: 'settings / inline-size' }}>
      <SettingsView focusTarget={settingsFocusRequest(section)} onOpenChat={() => {}} onStartChat={() => {}} onOpenApp={() => {}} />
    </div>
  </QueryClientProvider>,
)
