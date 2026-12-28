import { useId, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { ChevronDown, ExternalLink } from '@openai/apps-sdk-ui/components/Icon'
import { api } from '../../api/client.js'
import { authQueries, modelQueries } from '../../hooks/queries.js'
import { detailToMessage } from '../../lib/errorDetail.js'
import { useProviderDisconnect } from './ProviderConnection.jsx'

/** AI Studio pages the Connection box links to: the key, the project's billing tier, and the balance. */
export const AI_STUDIO = {
  keys: 'https://aistudio.google.com/app/apikey',
  projects: 'https://aistudio.google.com/projects',
  billing: 'https://aistudio.google.com/billing',
}

/**
 * The owner's AI Studio key, matching providers.GEMINI_KEY_NAME: the vault
 * name, the only paths it may be used on, and one free request Google answers
 * only for a valid key.
 */
export const GEMINI_KEY = {
  name: 'gemini',
  host: 'generativelanguage.googleapis.com',
  paths: ['/v1beta/models', '/v1beta/models/*'],
  check: 'generativelanguage.googleapis.com/v1beta/models?pageSize=1',
}

/** Models Google offers only on AI Studio's paid tier (aistudio.google.com/docs/pricing). */
export const GEMINI_PAID_ONLY_MODELS = new Set(['gemini-4-neon', 'gemini-4-carbon'])

/** The vault record: kept from agents, sent in Google's own header, only to Gemini's model paths. */
export function geminiKeyRecord(value) {
  return {
    value,
    inject: { type: 'header', name: 'x-goog-api-key' },
    grants: { agents: false, sites: [{ host: GEMINI_KEY.host, methods: ['GET', 'POST'], paths: GEMINI_KEY.paths }] },
  }
}

/** Statuses Google answers for a key it will not serve; anything else says nothing about the key. */
const REFUSED = new Set([400, 401, 403])

/** 'works' when Google accepts the key, 'refused' when it refuses it, 'unknown' when no verdict came back. */
async function keyVerdict(keys, name) {
  try {
    const response = await keys.use(name, GEMINI_KEY.check)
    if (response.headers.get('X-Vault-Denied')) return 'unknown'
    if (response.ok) return 'works'
    return REFUSED.has(response.status) ? 'refused' : 'unknown'
  } catch {
    return 'unknown'
  }
}

async function saveFailure(response) {
  const data = await response.json().catch(() => ({}))
  return new Error(detailToMessage(data.detail, 'Could not save the key.'))
}

/**
 * Check the key, then save it. It is checked under a staging name first, so a
 * mistyped key, or a check Google could not answer, never touches the key
 * already saved.
 */
export async function connectWith(value, { keys = api.keys } = {}) {
  const staging = `${GEMINI_KEY.name}-checking`
  const record = geminiKeyRecord(value)
  const saved = await keys.put(staging, record)
  if (!saved.ok) throw await saveFailure(saved)
  const verdict = await keyVerdict(keys, staging)
  if (verdict !== 'works') {
    await keys.revoke(staging).catch(() => null)
    throw new Error(verdict === 'refused'
      ? 'Google did not accept this key. Check it and try again.'
      : 'Could not check the key with Google just now. Please try again.')
  }
  const final = await keys.put(GEMINI_KEY.name, record)
  await keys.revoke(staging).catch(() => null)
  if (!final.ok) throw await saveFailure(final)
}

const OUTLINE = 'settings__btn settings__btn--sm settings__btn--outline'
const PRIMARY = 'settings__btn settings__btn--sm'
const DANGER = 'settings__btn settings__btn--sm settings__btn--danger'

/** A link to one of Google's pages, opened in a new tab and marked as leaving Möbius. */
export function GoogleLink({ href, className = 'pa__external-link', children }) {
  return (
    <a className={className} href={href} target="_blank" rel="noopener noreferrer">
      {children}
      <ExternalLink width={13} height={13} aria-hidden="true" focusable="false" />
    </a>
  )
}

/** The Connection box's label and value rows for a connected Gemini, as Claude's shows its version. */
export function geminiConnectionDetails(status) {
  if (!status?.authenticated) return []
  return [
    { label: 'Connected with', value: 'AI Studio key' },
    { label: 'Key', value: 'Saved in Settings › Keys' },
    { label: 'Billing and usage', value: <GoogleLink href={AI_STUDIO.billing}>Open in AI Studio</GoogleLink> },
  ]
}

/** One numbered step, as the Codex sign-in shows them. */
function Step({ state, number, title, children }) {
  return (
    <li className={`gemini-step gemini-step--${state}`}>
      <span className={`gemini-step__n gemini-step__n--${state}`} aria-hidden="true">{number}</span>
      <div className="gemini-step__body">
        <span className="gemini-step__title">{title}</span>
        {children}
      </div>
    </li>
  )
}

/** How to move the key's project to the paid tier, each step on its AI Studio page. */
export function BillingSteps() {
  return (
    <div className="gemini-billing">
      <ol className="gemini-steps">
        <Step state="plan" number={1} title="Open your projects in AI Studio">
          <span className="pa__muted"><GoogleLink href={AI_STUDIO.projects}>Open AI Studio projects</GoogleLink></span>
        </Step>
        <Step state="plan" number={2} title="Press “Set up billing” next to your project">
          <span className="pa__muted">
            It’s in the Billing tier column. Select your key’s project and add your billing details — adding a card
            alone may not be enough.
          </span>
        </Step>
        <Step state="plan" number={3} title="Prepay at least $5">
          <span className="pa__muted">
            On Prepay, every key on that billing account stops working when the balance reaches $0. You can set a
            spend cap there too.
          </span>
        </Step>
      </ol>
      <p className="pa__muted gemini-billing__note">
        Have Google AI Pro or Ultra? Claim your monthly credits in AI Studio — they’re spent first, while your
        prepaid balance stays above $0.
      </p>
    </div>
  )
}

function KeyForm({ replacing, onConnected, onCancel }) {
  const queryClient = useQueryClient()
  const [value, setValue] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const inputId = useId()

  async function submit(event) {
    event.preventDefault()
    const key = value.trim()
    if (!key) return
    setSaving(true)
    setError('')
    try {
      await connectWith(key)
      setValue('')
      void authQueries.provider.statuses.invalidate(queryClient)
      void modelQueries.registry.invalidate(queryClient)
      onConnected?.()
    } catch (failure) {
      setError(failure.message || 'Could not connect. Please try again.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <form className="pa__form gemini-connection__form" onSubmit={submit}>
      <label className="gemini-connection__field-label" htmlFor={inputId}>AI Studio API key</label>
      <input
        id={inputId}
        className="gemini-connection__input" type="password" placeholder="Paste API key"
        autoComplete="off" spellCheck={false} enterKeyHint="go"
        value={value} onChange={(event) => setValue(event.target.value)} disabled={saving}
      />
      {replacing && <p className="pa__muted">When Google accepts the new key, it replaces the saved one.</p>}
      <div className="provider-connection__actions">
        <button type="submit" className={PRIMARY} disabled={saving || !value.trim()}>
          {saving ? 'Checking key…' : replacing ? 'Save new key' : 'Save and connect'}
        </button>
        {onCancel && <button type="button" className={OUTLINE} disabled={saving} onClick={onCancel}>Cancel</button>}
      </div>
      {error && <p className="pa__error" role="alert">{error}</p>}
    </form>
  )
}

/** An expandable row: a title and detail that open its content in place. */
function Disclosure({ title, detail, children }) {
  const [open, setOpen] = useState(false)
  return (
    <div className={`gemini-disclosure${open ? ' gemini-disclosure--open' : ''}`}>
      <button type="button" className="gemini-disclosure__head" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span>
          <span className="gemini-connection__label">{title}</span>
          {detail && <span className="pa__muted gemini-connection__detail">{detail}</span>}
        </span>
        <ChevronDown className="gemini-disclosure__chevron" width={16} height={16} aria-hidden="true" focusable="false" />
      </button>
      {open && <div className="gemini-disclosure__body">{children}</div>}
    </div>
  )
}

const BILLING_DETAIL = 'For Gemini 4 Neon and Carbon, and higher limits'

export function DisconnectConfirm({ onCancel, onDisconnected }) {
  const { disconnect, busy, error } = useProviderDisconnect('gemini', onDisconnected)
  return (
    <div className="provider-connection" aria-busy={busy}>
      <p>Disconnect Google Gemini from this Möbius?</p>
      <p className="pa__muted">
        Your chats and settings stay. New Gemini tasks will need a key. The saved key is deleted from this
        Möbius; it keeps working in AI Studio until you delete it there.
      </p>
      <div className="provider-connection__actions">
        <button type="button" className={OUTLINE} disabled={busy} onClick={onCancel}>Cancel</button>
        <button type="button" className={DANGER} disabled={busy} onClick={disconnect}>
          {busy ? 'Disconnecting…' : 'Disconnect'}
        </button>
      </div>
      {error && <p className="pa__error" role="alert">{error}</p>}
    </div>
  )
}

function Connected({ onConnected, onDisconnected }) {
  const [view, setView] = useState('manage')
  const back = () => setView('manage')
  if (view === 'replace') {
    return <KeyForm replacing onConnected={() => { back(); onConnected?.() }} onCancel={back} />
  }
  if (view === 'disconnect') return <DisconnectConfirm onCancel={back} onDisconnected={onDisconnected} />
  return (
    <div className="gemini-connection">
      <div className="provider-connection__actions">
        <button type="button" className={OUTLINE} onClick={() => setView('replace')}>Replace key</button>
        <button type="button" className={DANGER} onClick={() => setView('disconnect')}>Disconnect…</button>
      </div>
      <p className="pa__muted gemini-connection__balance-note">
        On Prepay, Gemini stops working when your balance reaches $0.
      </p>
      <Disclosure title="How to set up billing" detail={BILLING_DETAIL}><BillingSteps /></Disclosure>
    </div>
  )
}

function NotConnected({ onConnected }) {
  return (
    <div className="gemini-connection">
      <ol className="gemini-steps">
        <Step state="now" number={1} title="Create or copy an API key in Google AI Studio">
          <span className="pa__muted">Some models are free to use. Copy the key Google makes for you.</span>
          <span><GoogleLink href={AI_STUDIO.keys} className={`${OUTLINE} gemini-connection__open`}>Open AI Studio</GoogleLink></span>
        </Step>
      </ol>
      <div className="gemini-prepay-note">
        <p className="pa__muted">
          Using a prepaid account? Add at least $5 in AI Studio to get started, and keep your balance above $0 to use
          Gemini.{' '}
          <GoogleLink href={AI_STUDIO.billing} className="gemini-prepay-note__link">Add funds</GoogleLink>
        </p>
      </div>
      <ol className="gemini-steps" start={2}>
        <Step state="now" number={2} title="Paste it here">
          <KeyForm onConnected={onConnected} />
        </Step>
      </ol>
      <Disclosure title="How to set up billing" detail={BILLING_DETAIL}><BillingSteps /></Disclosure>
    </div>
  )
}

/**
 * Gemini's Connection box. Google allows no subscription sign-in for
 * third-party agents, and its Google-account sign-in for AI Studio needs an
 * OAuth app of the owner's own, so Gemini connects with an AI Studio key:
 * some models are free to start, while paid models and prepaid accounts need
 * funds added in AI Studio. Once connected, the box shows Replace key and
 * Disconnect….
 */
export default function GeminiConnection({ connected, onConnected, onDisconnected }) {
  if (!connected) return <NotConnected onConnected={onConnected} />
  return <Connected onConnected={onConnected} onDisconnected={onDisconnected} />
}
