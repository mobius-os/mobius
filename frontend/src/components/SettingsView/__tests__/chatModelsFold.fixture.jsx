/** Browser fixture for a provider's Settings page: the real ProviderPage,
 * ChatModelsList and Settings stylesheets with an invented catalogue, without
 * an account or network. `window.foldFixture.show({ models, hidden,
 * background, theme })` replaces what the page shows. */
import React, { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProviderPage from '../ProviderPage.jsx'
import { modelQueries } from '../../../hooks/queries.js'
import '../../../index.css'
import '../../ui/ModelSheet.css'
import '../settingsButtons.css'
import '../SettingsView.css'
import '../SettingsPage.css'

function Fixture() {
  const [state, setState] = useState(null)
  window.foldFixture = {
    show({ models, hidden = [], background = '', theme = 'light' }) {
      document.documentElement.dataset.theme = theme
      const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
      client.setQueryData(modelQueries.registry.key, { claude: models })
      client.setQueryData(modelQueries.prefs.key, { hidden_ids: hidden, recent_ids: [] })
      // Saving a switch answers as the server would, without a network.
      window.fetch = async (url, init) => {
        const changes = JSON.parse(init?.body || '{}').hidden || {}
        const next = new Set(client.getQueryData(modelQueries.prefs.key)?.hidden_ids || [])
        for (const [id, hide] of Object.entries(changes)) hide ? next.add(id) : next.delete(id)
        return new Response(JSON.stringify({ hidden_ids: [...next], recent_ids: [] }), { headers: { 'Content-Type': 'application/json' } })
      }
      setState({ client, models, background, key: Math.random() })
    },
  }
  if (!state) return null
  return (
    <QueryClientProvider client={state.client} key={state.key}>
      <div className="shell__settings-view" style={{ containerType: 'inline-size', containerName: 'settings', height: '100vh', overflow: 'auto' }}>
        <div className="settings">
          <div className="settings__content">
            <ProviderPage
              provider="claude"
              info={{ label: 'Claude Code', efforts: [] }}
              models={state.models}
              configured
              enabled={!!state.background}
              model={state.background}
              effort=""
              onModelChange={() => {}}
              onEffortChange={() => {}}
            />
          </div>
        </div>
      </div>
    </QueryClientProvider>
  )
}

createRoot(document.getElementById('root')).render(<Fixture />)
