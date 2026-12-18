// The real Settings → Customization page alone, for customizationPreview.test.js.
// The test answers its /api/theme requests itself (page.route) and decides when
// each answer arrives. `?seed=0` starts without the shell's saved-theme copy,
// so Cancel has to ask the server. window.__leave() unmounts the page, as
// leaving Customization does.
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import '../../index.css'
import '../../components/SettingsView/SettingsView.css'
import CustomizationPage from '../../components/SettingsView/CustomizationPage.jsx'
import { themeQueries } from '../../hooks/queries.js'
import { applyThemeToDom } from '../themeService.js'

const params = new URLSearchParams(location.search)
const saved = { css: ':root { --fixture: saved; }', bg: '#000000', mode: 'dark' }
const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, enabled: false } } })
if (params.get('seed') !== '0') queryClient.setQueryData(themeQueries.keys.all, saved)
applyThemeToDom(saved.css, saved.bg, saved.mode, { animate: false })

const root = createRoot(document.getElementById('root'))
root.render(
  <QueryClientProvider client={queryClient}>
    <div className="settings" style={{ padding: 16 }}>
      <CustomizationPage appearanceToggle={null} themeMode="dark" />
    </div>
  </QueryClientProvider>,
)
window.__leave = () => root.render(<QueryClientProvider client={queryClient}><div /></QueryClientProvider>)
