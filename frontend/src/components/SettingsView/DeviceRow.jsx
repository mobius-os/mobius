/* One paired device in Settings › Devices: its summary is always visible,
   and the row expands in place (the arrow) to its runner update, renaming and
   disconnecting, and its commands, or, before it pairs, its pairing command. */
import { useState } from 'react'
import { ChevronDown, Desktop } from '@openai/apps-sdk-ui/components/Icon'
import { deviceLine, pairingExpired, removalOf, runnerUpdateFeedback } from '../../lib/devices.js'
import ActionFailure from './ActionFailure.jsx'
import CopyCommand from './CopyCommand.jsx'
import DeviceCommands, { stopKeys } from './DeviceCommands.jsx'

const BUTTON = 'settings__btn settings__btn--outline settings__btn--sm'
const DISCONNECT_COMMAND = 'python3 ~/.mobius-connect/runner.py --uninstall'

function pairingDeadline(expiresAt) {
  if (!expiresAt) return 'until it pairs or you remove it'
  return `until ${new Date(expiresAt * 1000).toLocaleString(undefined, { day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' })}`
}

function Pairing({ pairing, loading, failure, locked, onShow, onReplace }) {
  // The device being paired is often not this one, so the browser's own
  // platform never picks for the owner.
  const [windows, setWindows] = useState(false)
  const expired = pairingExpired(pairing)
  if ((!pairing || expired) && loading) return <p className="devices-block__text" role="status">Getting its pairing command…</p>
  // A read that failed, or a command that lapsed while the row was open.
  if (!pairing || expired) {
    return (
      <div className="devices-block__line">
        {failure ? <ActionFailure place="details" message={failure} /> : <p className="devices-block__text" role="status">{expired ? 'Its pairing command has expired.' : 'Its pairing command didn’t load.'}</p>}
        <button type="button" className={BUTTON} onClick={onShow} disabled={locked}>Try again</button>
      </div>
    )
  }
  const command = windows ? pairing.windows_install_command : pairing.install_command
  return (
    <div className="devices-block">
      <p className="devices-block__title">Run this on the device</p>
      {pairing.windows_install_command && (
        <div className="devices-choice" role="group" aria-label="Operating system">
          <button type="button" aria-pressed={!windows} onClick={() => setWindows(false)}>Mac or Linux</button>
          <button type="button" aria-pressed={windows} onClick={() => setWindows(true)}>Windows</button>
        </div>
      )}
      {/* Keyed so "Copied" never carries over to a command that wasn't. */}
      <CopyCommand key={command} command={command} label={windows ? 'PowerShell pairing command' : 'Pairing command'} />
      <p className="devices-block__text">
        {windows ? 'Paste it into PowerShell. It runs in the background and starts again when you sign in.' : 'It needs Python 3, and installs a background service that reconnects after a restart.'}
        {' '}It works once, {pairingDeadline(pairing.expires_at)}, and this row shows the device as soon as it connects.
        {' '}Shared it by mistake? <button type="button" className="settings-link" onClick={onReplace} disabled={locked}>Make a new command</button> and the old one stops working.
      </p>
      <ActionFailure place="details" message={failure} />
    </div>
  )
}

function RunnerUpdate({ host, updating, result, locked, onUpdate }) {
  if (host.runner_managed === 'mobius') {
    return <p className="devices-block__text">{host.name} is another Möbius. It installs the current runner the next time it restarts.</p>
  }
  const feedback = runnerUpdateFeedback(host, result, locked)
  if (!host.update_command && !result) return null
  if (!updating && feedback?.tone === 'success') return <p className="devices-block__text" role="status">{feedback.message}</p>
  const offerUpdate = host.update_command && host.runner_update_available && !host.busy && !updating && host.online
  return (
    <div className="devices-block">
      <div className="devices-block__line">
        <p className="devices-block__title">Its runner is out of date</p>
        {offerUpdate && <button type="button" className={BUTTON} onClick={onUpdate} disabled={locked}>{feedback?.retry ? 'Try again' : 'Update'}</button>}
      </div>
      {updating && <p className="devices-block__text" role="status">Updating on {host.name}…</p>}
      {feedback && !updating && <p className={`devices-block__text${feedback.tone === 'error' ? ' devices-block__text--error' : feedback.tone === 'waiting' ? ' devices-block__text--warning' : ''}`} role="status">{feedback.message}</p>}
      {host.update_command && <>
        <p className="devices-block__text">{host.online ? 'Or run this on it yourself:' : 'It’s offline. Run this on it to update:'}</p>
        <CopyCommand command={host.update_command} label="Update command" />
      </>}
    </div>
  )
}

function Rename({ host, saving, locked, onSave, onCancel }) {
  const [name, setName] = useState(host.name)
  const [error, setError] = useState('')
  const save = async event => {
    event.preventDefault()
    const trimmed = name.trim()
    if (!trimmed) return setError('Enter a name.')
    if (trimmed === host.name) return onCancel()
    const failed = await onSave(trimmed)
    if (failed) setError(failed)
  }
  return (
    <form className="devices-form" onSubmit={save} onKeyDown={event => { if (event.key === 'Escape' && !saving) onCancel() }}>
      <div className="devices-form__line">
        <label className="settings-field">
          <span className="settings-field__label">Name</span>
          <input className="settings-input" value={name} maxLength={80} autoFocus aria-invalid={Boolean(error)}
            onChange={event => { setError(''); setName(event.target.value) }} />
        </label>
        <button type="button" className={BUTTON} onClick={onCancel} disabled={saving}>Cancel</button>
        <button type="submit" className="settings__btn settings__btn--sm" disabled={saving || locked}>{saving ? 'Saving…' : 'Save'}</button>
      </div>
      {error && <p className="settings-field__hint settings-field__hint--error" role="alert">{error}</p>}
    </form>
  )
}

function Details({ host, tails, pairing, locked, pending, failureOf, updateResult, onStop, onUpdate, onRemove, onRename, onShowPairing, onReplacePairing }) {
  const [renaming, setRenaming] = useState(false)
  const removal = removalOf(host)
  const updating = pending.includes(`update:${host.id}`)
  const busyLocked = locked || host.busy
  const removeFailure = failureOf(`remove:${host.id}`)
  return (
    <div className="devices-details" id={`device-${host.id}`}>
      {!host.paired && <Pairing pairing={pairing} loading={pending.includes(`pairing:${host.id}`)} failure={failureOf(`pairing:${host.id}`)}
        locked={locked} onShow={onShowPairing} onReplace={onReplacePairing} />}
      {(host.runner_update_available || updateResult || updating) &&
        <RunnerUpdate host={host} updating={updating} result={updateResult} locked={locked} onUpdate={onUpdate} />}
      {renaming
        ? <Rename host={host} saving={pending.includes(`rename:${host.id}`)} locked={locked} onCancel={() => setRenaming(false)}
          onSave={async name => { const failed = await onRename(name); if (!failed) setRenaming(false); return failed }} />
        : (
          <div className="devices-block">
            <div className="settings-actions">
              <button type="button" className={BUTTON} onClick={() => setRenaming(true)} disabled={locked}>Rename</button>
              <button type="button" className="settings__btn settings__btn--danger settings__btn--sm" onClick={onRemove}
                disabled={busyLocked || pending.includes(`remove:${host.id}`)}>
                {pending.includes(`remove:${host.id}`) ? (host.online ? 'Disconnecting…' : 'Removing…') : removal.action}
              </button>
            </div>
            <ActionFailure place="details" message={removeFailure} />
          </div>
        )}
      {host.paired && (
        <div className="devices-block">
          <p className="devices-block__text">{host.online
            ? 'Can’t reach it from here? Run this on it to remove the runner and every connection it has:'
            : 'To remove the runner from it, and every connection it has, run this on it:'}</p>
          <CopyCommand command={host.disconnect_command || DISCONNECT_COMMAND} label="Uninstall command" />
        </div>
      )}
      <DeviceCommands host={host} tails={tails} locked={locked} pending={pending} failureOf={failureOf} onStop={onStop} />
    </div>
  )
}

export default function DeviceRow({ host, expanded, onToggle, ...details }) {
  // A row closed before its action failed still says so.
  const failure = !expanded && details.failureOf(`remove:${host.id}`, ...stopKeys(host))
  return (
    <div className="devices-row">
      <button type="button" className="settings-item settings-item--icon-row" onClick={onToggle}
        aria-expanded={expanded} aria-controls={expanded ? `device-${host.id}` : undefined}>
        <span className="settings-item__icon" aria-hidden="true"><Desktop width={18} height={18} /></span>
        <span className="settings-item__body">
          <span className="settings-item__title" title={host.name}>{host.name}</span>
          <span className="settings-item__sub settings-item__sub--wrap">{deviceLine(host)}</span>
        </span>
        {host.runner_update_available && <span className="settings-badge settings-badge--warning">Update needed</span>}
        <ChevronDown className="settings-item__chevron" width={18} height={18} aria-hidden="true" />
      </button>
      <ActionFailure place="details" className="devices-row__failure" message={failure} />
      {expanded && <Details host={host} {...details} />}
    </div>
  )
}
