/* Mount the real bell and tray; use the same persistent What's New receipt as the shell. */
import { useEffect, useRef } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import NotificationCenter from '../../NotificationBell/NotificationCenter.jsx'
import { markWhatsNewSeen, unseenWhatsNew } from '../../../lib/whatsNew.js'

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })

function Fixture() {
  const center = useRef(null)
  useEffect(() => {
    for (const entry of unseenWhatsNew()) {
      center.current.addNotice(entry.title, {
        noticeKey: entry.id,
        onSeen: () => markWhatsNewSeen(entry.id),
        action: { label: entry.actionLabel, onAction: () => true },
      })
    }
    window.trayTest = {
      arrival: () => {
        center.current.addNotice('Arrived during loading', {
          onSeen: () => { window.trayTest.arrivalSeen = true },
        })
        center.current.onCreated()
      },
      unseen: () => unseenWhatsNew().length,
      openDialog: name => center.current[name](),
      arrivalSeen: false,
    }
  }, [])
  return <NotificationCenter ref={center} />
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={queryClient}><Fixture /></QueryClientProvider>,
)
