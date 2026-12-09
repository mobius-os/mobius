/* The Google row in Settings › Accounts: set up a personal-mode client once, connect Gmail, Calendar and Drive with one Google sign-in, then see the account and each service. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowUpRight, ChevronDown, Copy } from '@openai/apps-sdk-ui/components/Icon'
import {
  APPROVAL_RULES_KEY,
  GOOGLE_ACCOUNT_CONNECTIONS_URL,
  GOOGLE_STATUS_KEY,
  anyConnected,
  appRules,
  connectGoogle,
  disconnectGoogle,
  fetchApprovalRules,
  fetchGoogleConnection,
  setApprovalRules,
  signInCompleted,
  toolLabel,
} from '../../lib/googleConnection.js'

// Google's brand mark; the icon set has no honest equivalent.
function GoogleMark() {
  return (
    <svg className="settings-google__logo" viewBox="0 0 48 48" width="20" height="20" aria-hidden="true">
      <path fill="#EA4335" d="M24 9.5c3.5 0 6.6 1.2 9.1 3.6l6.8-6.8C35.8 2.4 30.3 0 24 0 14.6 0 6.6 5.4 2.6 13.2l7.9 6.2C12.4 13.6 17.7 9.5 24 9.5z" />
      <path fill="#4285F4" d="M46.1 24.5c0-1.6-.1-3.1-.4-4.5H24v9h12.4c-.5 2.9-2.2 5.3-4.6 6.9l7.4 5.7c4.3-4 6.9-9.9 6.9-17.1z" />
      <path fill="#FBBC05" d="M10.5 28.6c-.5-1.4-.8-3-.8-4.6s.3-3.2.8-4.6l-7.9-6.2C.9 16.6 0 20.2 0 24s.9 7.4 2.6 10.8l7.9-6.2z" />
      <path fill="#34A853" d="M24 48c6.5 0 11.9-2.1 15.9-5.8l-7.4-5.7c-2.1 1.4-4.8 2.3-8.5 2.3-6.3 0-11.6-4.2-13.5-9.9l-7.9 6.2C6.6 42.6 14.6 48 24 48z" />
    </svg>
  )
}

function SetupStep({ number, title, children }) {
  return (
    <li className="settings-google__step">
      <span className="settings-google__step-number" aria-hidden="true">{number}</span>
      <div className="settings-google__step-body">
        <h3 className="settings-google__step-title">{title}</h3>
        {children}
      </div>
    </li>
  )
}

// First connect: the owner's own Google Cloud client, then one Google consent screen.
// With a vault password, Keys locks the client: Google then works only for
// the hour after each unlock, so the owner is asked to unlock it for good.
function LockedNotice({ status, onOpenKey }) {
  if (!status.clientKey || !status.clientLocked) return null
  return (
    <div className="settings-google__locked" role="status">
      <p className="settings-google__step-text">{status.clientOpen
        ? `“${status.clientKey}” is unlocked for now, but it locks again within the hour and agents then lose Google. Unlock it for good in Keys.`
        : `“${status.clientKey}” is locked in Keys, so agents can’t use Gmail, Google Calendar or Google Drive. Unlock it for good there.`}</p>
      {onOpenKey ? (
        <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={() => onOpenKey(status.clientKey)}>Open Keys › {status.clientKey}</button>
      ) : null}
    </div>
  )
}

function SetupForm({ status, busy, message, onSubmit, onOpenKey }) {
  const [clientId, setClientId] = useState(status.clientId)
  const [clientSecret, setClientSecret] = useState('')
  const [copied, setCopied] = useState(false)
  const savedSecret = !!status.clientKey && clientId.trim() === status.clientId
  const copy = () => navigator.clipboard?.writeText(status.redirectUri).then(() => setCopied(true), () => {})
  const submit = event => {
    event.preventDefault()
    onSubmit({ clientId: clientId.trim(), clientSecret: clientSecret.trim() })
  }
  return (
    <form className="settings-google__form" onSubmit={submit} autoComplete="off">
      <p className="settings-item-panel__text">Connect Gmail, Google Calendar and Google Drive with your own personal Google client.</p>
      <ol className="settings-google__steps">
        <SetupStep number={1} title="Create your Personal client">
          <p className="settings-google__step-text">Sign in with the Google account you want to connect, create a client named <strong>Möbius</strong>, and add this address under <strong>Authorized redirect URIs</strong>.</p>
          <div className="settings-google__uri">
            <code>{status.redirectUri}</code>
            <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={copy}>
              <Copy width={14} height={14} aria-hidden="true" />{copied ? 'Copied' : 'Copy'}
            </button>
          </div>
          <a className="settings__btn settings__btn--sm settings-google__link-btn" href={status.setupUrl} target="_blank" rel="noopener noreferrer">
            Open Google Cloud<ArrowUpRight width={14} height={14} aria-hidden="true" />
          </a>
        </SetupStep>
        <SetupStep number={2} title="Save the client securely">
          <p className="settings-google__step-text">Copy the client ID and secret from Google’s page. Möbius stores them encrypted in Keys as {status.vaultKey}.</p>
          <label className="settings-field" htmlFor="settings-google-client-id">
            <span className="settings-field__label">Client ID</span>
            <input id="settings-google-client-id" className="settings-input" spellCheck={false} value={clientId} onChange={event => setClientId(event.target.value)} />
          </label>
          <label className="settings-field" htmlFor="settings-google-client-secret">
            <span className="settings-field__label">Client secret</span>
            <input id="settings-google-client-secret" className="settings-input" type="password" autoComplete="new-password" spellCheck={false} placeholder={savedSecret ? 'Saved in Keys' : ''} value={clientSecret} onChange={event => setClientSecret(event.target.value)} />
          </label>
        </SetupStep>
        <SetupStep number={3} title="Approve and check access">
          <p className="settings-google__step-text">Click Connect, review the permissions Google lists, and allow the ones your agents should use.</p>
          {/* Google requires hosts to screen for prompt injection or document
              that they do not, so the owner can accept the risk. */}
          <p className="settings-google__step-text">Emails and files can contain instructions written to mislead an AI agent. Möbius doesn’t screen them, so review what agents do on your behalf.</p>
          <LockedNotice status={status} onOpenKey={onOpenKey} />
          {message ? <p className="settings-message settings-message--error" role="status">{message}</p> : null}
          <button type="submit" className="settings__btn settings__btn--sm settings-google__link-btn" disabled={busy || !clientId.trim()}>{busy ? 'Opening Google…' : 'Connect'}</button>
        </SetupStep>
      </ol>
    </form>
  )
}

// One app's automatic approvals: a row that opens its per-action checklist,
// with "Allow all" beside it so the whole app can be switched without opening.
function AppApprovals({ app, saving, onChange }) {
  const [open, setOpen] = useState(false)
  const allRef = useRef(null)
  const rules = appRules(app)
  const allowed = rules.filter(rule => rule.enabled).length
  const every = allowed === rules.length
  const some = allowed > 0 && !every
  useEffect(() => { if (allRef.current) allRef.current.indeterminate = some }, [some])
  const bodyId = `settings-google-approvals-${app.id}`
  const allId = `${app.id}:all`
  const summary = !allowed ? 'Always asks' : every ? `All ${rules.length} allowed` : `${allowed} of ${rules.length} allowed`

  return (
    <div className="settings-google__approval-app">
      <div className="settings-google__approval-head">
        <button type="button" className="settings-google__approval-toggle" aria-expanded={open} aria-controls={bodyId} onClick={() => setOpen(value => !value)}>
          <span className="settings-google__approval-name">
            <span className="settings-item__title">{app.name}</span>
            <span className="settings-item__sub">{summary}</span>
          </span>
          <ChevronDown className="settings-item__chevron" width={18} height={18} aria-hidden="true" />
        </button>
        <label className="settings-github__check">
          <input ref={allRef} type="checkbox" checked={every} disabled={!!saving} onChange={event => void onChange(app, rules, event.target.checked, allId)} />
          Allow all{saving === allId ? '…' : ''}
        </label>
      </div>
      {open ? (
        <div className="settings-google__approval-body" id={bodyId}>
          {app.services.map(service => (
            <div className="settings-google__approval-service" key={service.service}>
              <span className="settings-item__sub">{service.name}</span>
              <div className="settings-google__approval-tools">
                {service.tools.map(({ tool, enabled }) => {
                  const id = `${app.id}:${service.service}:${tool}`
                  return (
                    <label className="settings-github__check" key={tool}>
                      <input type="checkbox" checked={enabled} disabled={!!saving} onChange={event => void onChange(app, [{ service: service.service, tool }], event.target.checked, id)} />
                      {toolLabel(tool)}{saving === id ? '…' : ''}
                    </label>
                  )
                })}
              </div>
            </div>
          ))}
        </div>
      ) : null}
    </div>
  )
}

// Automatic approval: for an app's own chats (a Slack bridge, say), Möbius
// answers Google's "needs your OK" with Allow once for the ticked tools, and
// the chat still shows the answered card. Only the owner's own click changes one.
function AutoApprovals({ active }) {
  const queryClient = useQueryClient()
  const query = useQuery({ queryKey: APPROVAL_RULES_KEY, queryFn: fetchApprovalRules, enabled: active, staleTime: 10_000 })
  const [saving, setSaving] = useState('')
  const [message, setMessage] = useState('')
  const apps = query.data || []
  if (!query.isError && !apps.length) return null

  const change = async (app, rules, enabled, id) => {
    setSaving(id)
    setMessage('')
    try {
      queryClient.setQueryData(APPROVAL_RULES_KEY, await setApprovalRules({ appId: app.id, rules, enabled }))
    } catch (error) {
      setMessage(error.message)
    } finally {
      setSaving('')
    }
  }

  return (
    <div className="settings-google__approvals">
      <h3 className="settings-google__step-title">Automatic approval</h3>
      <p className="settings-google__step-text">Google asks for your OK before some actions. For the ones ticked here, Möbius allows them for that app without asking you, and its chat still shows what went through. Anyone who can use the app can then send mail or change meetings as you.</p>
      {query.isError ? <p className="settings-message settings-message--error" role="status">{query.error?.message || 'Could not load automatic approvals.'}</p> : null}
      {apps.map(app => <AppApprovals key={app.id} app={app} saving={saving} onChange={change} />)}
      {message ? <p className="settings-message settings-message--error" role="status">{message}</p> : null}
    </div>
  )
}

// Why a service is not connected: never part of a sign-in, unticked on
// Google's consent screen, or its grant expired or was revoked.
const missingLabel = service => (!service.detail ? 'Not set up'
  : service.detail.startsWith('Not granted') ? 'Not granted'
    // Connecting started, but Google's screen was closed before it finished.
    : service.detail.startsWith('Sign in to finish') ? 'Not finished'
      : 'Sign in again')

// While Google's window is open, read the status every few seconds; the popup
// may lose its link back to this page on Google's own pages.
const WAIT_POLL_MS = 3000
const WAIT_LIMIT_MS = 5 * 60_000

export default function GoogleConnection({ active = true, expanded, onToggle, onExpand, onOpenKey, focusRef, attention = false }) {
  const queryClient = useQueryClient()
  const query = useQuery({ queryKey: GOOGLE_STATUS_KEY, queryFn: fetchGoogleConnection, enabled: active, staleTime: 10_000 })
  const status = query.data
  const [waiting, setWaiting] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [confirmDisconnect, setConfirmDisconnect] = useState(false)
  const [manualUrl, setManualUrl] = useState('')
  const waitStartedRef = useRef(0)
  const beforeSignInRef = useRef(null)

  const refresh = useCallback(() => queryClient.invalidateQueries({ queryKey: GOOGLE_STATUS_KEY }), [queryClient])

  useEffect(() => {
    if (!expanded) setConfirmDisconnect(false)
  }, [expanded])

  useEffect(() => {
    if (waiting && status && signInCompleted(status, beforeSignInRef.current)) {
      setWaiting(false)
      setManualUrl('')
    }
  }, [waiting, status])

  useEffect(() => {
    if (!waiting) return undefined
    const onMessage = event => { if (event?.data?.type === 'mobius-connector-oauth') void refresh() }
    const onFocus = () => { void refresh() }
    window.addEventListener('message', onMessage)
    window.addEventListener('focus', onFocus)
    const timer = window.setInterval(() => {
      if (Date.now() - waitStartedRef.current > WAIT_LIMIT_MS) setWaiting(false)
      else void refresh()
    }, WAIT_POLL_MS)
    return () => {
      window.removeEventListener('message', onMessage)
      window.removeEventListener('focus', onFocus)
      window.clearInterval(timer)
    }
  }, [waiting, refresh])

  const signIn = useCallback(async choice => {
    setMessage('')
    setManualUrl('')
    // Open the window inside the click so the browser allows it, then send it to Google.
    const popup = window.open('', 'mobius-google-sign-in', 'popup,width=520,height=720')
    setBusy(true)
    try {
      const result = await connectGoogle(choice)
      queryClient.setQueryData(GOOGLE_STATUS_KEY, result.status)
      beforeSignInRef.current = result.status
      if (popup && !popup.closed) popup.location.href = result.authorizeUrl
      else setManualUrl(result.authorizeUrl)
      waitStartedRef.current = Date.now()
      setWaiting(true)
      onExpand?.()
    } catch (error) {
      popup?.close()
      setMessage(error.message)
    } finally {
      setBusy(false)
    }
  }, [queryClient, onExpand])

  const disconnect = useCallback(async () => {
    setBusy(true)
    setMessage('')
    try {
      queryClient.setQueryData(GOOGLE_STATUS_KEY, await disconnectGoogle())
      setConfirmDisconnect(false)
    } catch (error) {
      setMessage(error.message)
    } finally {
      setBusy(false)
    }
  }, [queryClient])

  const connected = !!status && anyConnected(status)
  // Set up (the client is saved and the services exist) but no service signed
  // in: one shared sign-in lapsed for all, or connecting never finished. Not
  // the setup steps again: the services, their state and one way back in.
  const signedOut = !!status && !connected && !!status.clientKey && status.services.some(service => service.detail)
  const missing = connected || signedOut ? status.services.filter(service => !service.connected) : []
  // Google's screen can only add permissions, so the button shows only when
  // there is something to add (or a service to sign in again).
  const canAdd = connected && status.services.some(service => service.connected && service.notGranted.length)
  const signInAction = missing.length
    ? (missing.every(service => missingLabel(service) === 'Sign in again') ? 'Sign in again'
      : signedOut ? 'Connect' : 'Grant access')
    : canAdd ? 'Add access' : null
  const subtitle = query.isError ? 'Status unavailable'
    : !status ? 'Checking…'
      : connected ? (status.account || 'Connected')
        : signedOut ? 'Signed out' : 'Not connected'
  const badge = status && !query.isError && !connected
    ? <span className="settings-badge settings-badge--accent settings-badge--plain">{signedOut ? 'Sign in' : 'Connect'}</span>
    : null
  const note = message ? <p className="settings-message settings-message--error" role="status">{message}</p> : null

  let panel
  if (query.isError) {
    panel = (
      <div className="settings-github__panel">
        <p className="settings-item-panel__text">{query.error?.message || 'Could not check Google.'}</p>
        <div className="settings-actions"><button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={() => void refresh()}>Check again</button></div>
      </div>
    )
  } else if (!status) {
    panel = <p className="settings-item-panel__text" role="status">Checking Google…</p>
  } else if (waiting) {
    panel = (
      <div className="settings-github__panel">
        <p className="settings-item-panel__text" role="status" aria-live="polite">
          {manualUrl ? 'The browser blocked the Google window.' : 'Waiting for approval in the Google window.'}
        </p>
        <div className="settings-actions">
          {manualUrl ? <a className="settings__btn settings__btn--sm settings-google__link-btn" href={manualUrl} target="_blank" rel="noopener noreferrer">Open Google</a> : null}
          <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" onClick={() => { setWaiting(false); void refresh() }}>Cancel</button>
        </div>
      </div>
    )
  } else if (!connected && !signedOut) {
    panel = <SetupForm status={status} busy={busy} message={message} onSubmit={signIn} onOpenKey={onOpenKey} />
  } else if (confirmDisconnect) {
    panel = (
      <div className="settings-github__panel">
        <p className="settings-item-panel__text">Disconnect Google? Agents lose access to Gmail, Google Calendar and Google Drive. Möbius revokes its Google access and removes the client from Keys.</p>
        <div className="settings-actions">
          <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" disabled={busy} onClick={() => setConfirmDisconnect(false)}>Cancel</button>
          <button type="button" className="settings__btn settings__btn--sm settings__btn--danger" disabled={busy} onClick={disconnect}>{busy ? 'Disconnecting…' : 'Disconnect'}</button>
        </div>
        {note}
      </div>
    )
  } else {
    panel = (
      <div className="settings-github__panel">
        <dl className="settings-kv">
          {status.account ? (
            <div className="settings-kv__row">
              <dt>Account</dt>
              <dd>{status.account}</dd>
            </div>
          ) : null}
          {status.services.map(service => (
            <div className="settings-kv__row" key={service.key}>
              <dt>{service.name}</dt>
              {/* Status only, as other connected-account pages show it; what each
                  service may do is chosen and reviewed on Google's own pages. */}
              <dd>{service.connected
                ? 'Connected'
                : <span className="settings-badge settings-badge--warning" title={service.detail || undefined}>{missingLabel(service)}</span>}</dd>
            </div>
          ))}
          {status.clientKey ? (
            <div className="settings-kv__row">
              <dt>Client</dt>
              <dd>{onOpenKey
                ? <button type="button" className="settings-link settings-google__key-link" onClick={() => onOpenKey(status.clientKey)}>Keys › {status.clientKey}</button>
                : `Keys › ${status.clientKey}`}</dd>
            </div>
          ) : null}
        </dl>
        <LockedNotice status={status} onOpenKey={onOpenKey} />
        {connected ? <AutoApprovals active={active} /> : null}
        <div className="settings-actions">
          {signInAction ? (
            <button type="button" className={`settings__btn settings__btn--sm${missing.length ? '' : ' settings__btn--outline'}`} disabled={busy} onClick={() => signIn({ clientId: status.clientId, clientSecret: '' })}>{busy ? 'Opening Google…' : signInAction}</button>
          ) : null}
          <a className="settings__btn settings__btn--sm settings__btn--outline" href={GOOGLE_ACCOUNT_CONNECTIONS_URL} target="_blank" rel="noopener noreferrer">Manage on Google<ArrowUpRight width={14} height={14} aria-hidden="true" /></a>
          <button type="button" className="settings__btn settings__btn--sm settings__btn--danger" disabled={busy} onClick={() => setConfirmDisconnect(true)}>Disconnect…</button>
        </div>
        {note}
      </div>
    )
  }

  return (
    <div className={`settings-google${attention ? ' settings-setup-target' : ''}`} id="settings-google" tabIndex={-1} ref={focusRef}>
      <button type="button" className="settings-item" aria-expanded={expanded} aria-controls="settings-google-detail" onClick={onToggle}>
        <span className="settings-item__icon settings-item__icon--round settings-google__mark" aria-hidden="true"><GoogleMark /></span>
        <span className="settings-item__body">
          <span className="settings-item__title">Google</span>
          <span className="settings-item__sub">{subtitle}</span>
        </span>
        {badge}
        <ChevronDown className="settings-item__chevron" width={18} height={18} aria-hidden="true" />
      </button>
      {expanded && <section className="settings-item-panel settings-google__detail" id="settings-google-detail" aria-label="Google connection">
        {panel}
      </section>}
    </div>
  )
}
