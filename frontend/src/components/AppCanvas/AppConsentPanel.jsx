/* The permission request shown the first time a Store app is opened: what it
   asks for, and one answer. It renders in the app's own pane (where the other
   app-open status panels appear), so it works in the shell, the standalone app
   and split panes, and never inside the app's sandboxed frame. All or nothing:
   Allow access or Not now. New project shows the same request
   (AppConsentRequest) in its own window, for an app installed there. */
import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client.js'
import { appQueries } from '../../hooks/queries.js'
import AppIcon from '../AppIcon.jsx'
import AppConsentAgents from './AppConsentAgents.jsx'
import Button from '../ui/Button.jsx'
import './AppConsentPanel.css'

export default function AppConsentPanel({ appId, appName, request }) {
  const [declined, setDeclined] = useState(false)
  const name = request?.app_name || appName || 'This app'

  return <div className="canvas-wrap app-consent-wrap">{declined
    ? <section className="app-consent app-consent--closed" aria-label={`${name} is not allowed`}>
      <ConsentIcon appId={appId} name={name} />
      <h2 className="app-consent__title">Access not granted</h2>
      <p className="app-consent__detail">{name} stays closed until you review and allow the access it requests. No changes were made.</p>
      <div className="app-consent__actions">
        <Button size="lg" className="app-consent__btn" onClick={() => setDeclined(false)}>Review access</Button>
      </div>
    </section>
    : <AppConsentRequest appId={appId} appName={appName} request={request} onDecline={() => setDeclined(true)} />}
  </div>
}

function ConsentIcon({ appId, name }) {
  const { data: apps } = appQueries.list.useQuery()
  const app = (apps || []).find(item => String(item.id) === String(appId))
  return <AppIcon className="app-consent__icon" item={app || { slug: appId }} label={name} size={null} />
}

// The request itself. `onDecline` is where Not now leads: nothing is saved.
export function AppConsentRequest({ appId, appName, request, onDecline, titleId }) {
  const queryClient = useQueryClient()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const name = request?.app_name || appName || 'This app'
  const rows = request?.rows || []
  // Agent access is one block; the app's other permissions stay rows.
  const agentRow = rows.find(row => row.group === 'agent')
  const otherRows = rows.filter(row => row.group !== 'agent')
  const isUpdate = Boolean(request?.is_update)
  // The credits service could not confirm the creators this app may pay: the
  // review still shows, but cannot be allowed until they can be checked.
  const blocked = request?.blocked

  async function allow() {
    setBusy(true)
    setError('')
    try {
      const res = await api.apps.acceptConsent(appId, request.digest)
      if (!res.ok) {
        const detail = (await res.json().catch(() => ({})))?.detail
        const credits = detail?.message && detail.code !== 'consent_changed' ? detail.message : ''
        if (res.status !== 409 && !credits) throw new Error(String(res.status))
        // Ask again with the request as it is now. A credits refusal says why
        // the creators could not be confirmed; anything else means the app
        // changed after this was shown.
        await appQueries.consent.invalidate(queryClient, appId)
        setError(credits || 'The app’s request changed. Review it again.')
        return
      }
      await appQueries.consent.changed(queryClient, appId)
      await appQueries.token.invalidate(queryClient, appId)
      await appQueries.list.invalidate(queryClient)
    } catch {
      setError('Your choice could not be saved. No changes were made.')
    } finally {
      setBusy(false)
    }
  }

  return <section className="app-consent" aria-label={`${name} requests access`}>
    <header className="app-consent__head">
      <ConsentIcon appId={appId} name={name} />
      <div>
        <p className="app-consent__eyebrow">{isUpdate ? 'Updated permissions' : 'Permission request'}</p>
        <h2 id={titleId} className="app-consent__title">{name} requests access</h2>
      </div>
    </header>
    {request?.app_description && !isUpdate && <p className="app-consent__detail">{request.app_description}</p>}
    <div className="app-consent__section">
      <p className="app-consent__label">{isUpdate ? 'Newly requested' : 'Access requested'}</p>
      {agentRow && <AppConsentAgents row={agentRow} />}
      {otherRows.length > 0 && <ul className="app-consent__list" tabIndex={0} aria-label={`Access ${name} requests`}>
        {otherRows.map(row => <li className="app-consent__row" key={row.id}>
          <div>
            <strong>{row.title}{row.level ? ` (${row.level})` : ''}</strong>
            <span>{row.text}</span>
            {row.note && <span className="app-consent__note">{row.note}</span>}
          </div>
          {row.critical && <span className="app-consent__dot" role="img" aria-label="Critical: can change your Möbius" title="Critical: can change your Möbius" />}
        </li>)}
      </ul>}
    </div>
    <p className="app-consent__meta">{request?.baseline}</p>
    {blocked && <p className="app-consent__error" role="alert">{blocked.message} Allow access is unavailable until the creators can be checked.</p>}
    {error && <p className="app-consent__error" role="alert">{error}</p>}
    <div className="app-consent__actions">
      <Button variant="outline" size="lg" className="app-consent__btn" onClick={onDecline} disabled={busy}>Not now</Button>
      {blocked
        ? <Button size="lg" className="app-consent__btn" onClick={() => { setError(''); void appQueries.consent.invalidate(queryClient, appId) }}>Try again</Button>
        : <Button size="lg" className="app-consent__btn" onClick={allow} disabled={busy}>{busy ? 'Saving…' : 'Allow access'}</Button>}
    </div>
  </section>
}
