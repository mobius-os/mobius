/* Settings › Accounts › GitHub: the owner's standing approval for agents to land their own reviewed pull requests, per organization, with what was done under it. */
import { useCallback, useEffect, useState } from 'react'
import {
  allowStandingGrant,
  describeUse,
  fetchStandingGrants,
  organizationName,
  revokeStandingGrant,
} from '../../lib/githubStandingGrants.js'

const RECENT = 5

// Disconnected, it only lists grants so they can be turned off: allowing one names the connected account.
export default function GithubStandingGrant({ connected = true }) {
  const [data, setData] = useState(null)
  const [organization, setOrganization] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')

  const load = useCallback(async () => {
    try {
      setData(await fetchStandingGrants())
    } catch (error) {
      setMessage(error.message)
    }
  }, [])

  useEffect(() => { void load() }, [load])

  const change = useCallback(async action => {
    setBusy(true)
    setMessage('')
    try {
      await action()
      setOrganization('')
    } catch (error) {
      setMessage(error.message)
    }
    await load()
    setBusy(false)
  }, [load])

  const name = organizationName(organization)
  const grants = data?.grants || []
  const uses = (data?.uses || []).slice(0, RECENT)
  if (!connected && !grants.length) return null
  return (
    <div className="settings-github__standing">
      <p className="settings-item-panel__text">
        <strong>Merge my reviewed pull requests.</strong> In a "Finish it for me" review started from your own
        conversation, agents may merge and open for review pull requests you authored in these organizations once
        an independent review clears that exact version (and, for a merge, its checks pass), and push repairs to a
        reviewed version or to one the merge queue removed. A repaired version is reviewed again before it can merge. Everything else still asks you.
      </p>
      {grants.map(grant => (
        <div className="settings-actions" key={grant.id}>
          <span className="settings-item-panel__text">{grant.repo_owner}, as {grant.account}</span>
          <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" disabled={busy}
            onClick={() => change(() => revokeStandingGrant(grant.id))}>Turn off</button>
        </div>
      ))}
      {connected ? <div className="settings-actions">
        <input className="settings-input" aria-label="GitHub organization" placeholder="Organization, such as mobius-os"
          value={organization} disabled={busy} onChange={event => setOrganization(event.target.value)} />
        <button type="button" className="settings__btn settings__btn--sm settings__btn--outline" disabled={busy || !name}
          onClick={() => change(() => allowStandingGrant(name))}>Allow</button>
      </div> : null}
      {uses.length ? (
        <ul className="settings-github__standing-uses" aria-label="Recent actions under this approval">
          {uses.map(use => <li key={use.id} className="pa__muted">{describeUse(use)}</li>)}
        </ul>
      ) : null}
      {message ? <p className="settings-message settings-message--error" role="status">{message}</p> : null}
    </div>
  )
}
