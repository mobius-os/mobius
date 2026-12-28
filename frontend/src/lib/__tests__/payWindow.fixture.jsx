// The Pay sheet alone, with the balance the test sets: payWindow.test.js.
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { AppCreditsPaymentDialog } from '../../components/AppCanvas/AppCreditsDialogs.jsx'

const client = new QueryClient()
client.setQueryData(['apps'], [])
const POOR = { currency: 'gbp', available_micro: 0, available: '0.00' }
window.presses = []
window.reads = 0
window.balance = POOR
window.fetch = async url => {
  if (!String(url).includes('/credits/balance')) return Response.json([])
  window.reads += 1
  return window.balance ? Response.json(window.balance) : Response.json({ detail: 'down' }, { status: 503 })
}
// Reads the balance again, as a return to the tab does. Null is a failed read.
window.readBalance = balance => {
  window.balance = balance
  return client.refetchQueries({ queryKey: ['credits-balance'] })
}

const press = name => () => { window.presses.push(name) }
createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={client}>
    <AppCreditsPaymentDialog appId={1} appName="Market" busy={false} error=""
      payment={{ id: 'p1', seller: 'ana', action: 'run', description: 'Run', price_micro: 400_000, price: '0.40', currency: 'gbp' }}
      onCancel={press('cancel')} onPay={press('pay')} onClose={press('close')} onAddCredits={press('add')} />
  </QueryClientProvider>,
)
