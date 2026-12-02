/* The Unlock card's own lines and password field (useKeyUnlockCard.js). */
import { useId } from 'react'
import { Lock } from '@openai/apps-sdk-ui/components/Icon'
import { VAULT_DOWN } from '../../lib/keysSettingsText.js'

const STATE_LINES = {
  loading: 'Checking the key…',
  unavailable: VAULT_DOWN,
  error: 'Couldn’t check this key. Reload to try again.',
  guest: 'Only the owner of this Möbius can unlock a key.',
  allowed: 'This key is already unlocked. Choose Unlock to tell your agent.',
  gone: 'This key no longer exists. Choose Not now to tell your agent.',
}

export function KeyUnlockDetails({ card }) {
  if (card.state === 'idle') return null
  if (card.state !== 'pending') {
    return <p className="qcard__key-line" aria-busy={card.state === 'loading' || undefined}>{STATE_LINES[card.state]}</p>
  }
  return (
    <div className="qcard__key">
      {card.request.reason && (
        <p className="settings-keys__says">
          <span className="settings-keys__muted">Your agent says:</span> {card.request.reason}
        </p>
      )}
      <p className="settings-keys__muted qcard__unlock-note">
        <Lock width={14} height={14} aria-hidden="true" /> Möbius drew this card, not your agent. Your password goes
        straight to your vault, and the key locks itself again after {card.minutes} minutes.
      </p>
    </div>
  )
}

export function KeyUnlockField({ card, disabled }) {
  const id = useId()
  return (
    <label className="settings-keys__paste" htmlFor={id}>
      <span className="settings-keys__request-lead"><strong>Vault password</strong></span>
      <input
        id={id}
        className="settings-keys__input"
        type="password"
        value={card.password}
        onChange={event => card.setPassword(event.target.value)}
        placeholder="Your vault password"
        autoComplete="current-password"
        spellCheck={false}
        disabled={disabled}
      />
    </label>
  )
}
