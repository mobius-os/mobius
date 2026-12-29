/* One paired computer in Settings › Devices: its summary is always visible,
   and the row expands in place (the arrow) to what it is running and ran, its
   runner update, renaming and disconnecting, or, before it pairs, its pairing
   command. */
import { useState } from 'react'
import { ChevronDown, Desktop } from '@openai/apps-sdk-ui/components/Icon'
import { deviceLine, removalOf, runnerUpdateFeedback } from '../../lib/devices.js'
import CopyCommand from './CopyCommand.jsx'
import { FinishedCommands, RunningCommand } from './DeviceCommands.jsx'

const BUTTON = 'settings__btn settings__btn--outline settings__btn--sm'
const DISCONNECT_COMMAND = 'python3 ~/.mobius-connect/runner.py --uninstall'

function pairingDeadline(expiresAt) {
  if (!expiresAt) return 'until it pairs or you remove it'
  return `until ${new Date(expiresAt * 1000).toLocaleString(undefined, { day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' })}`
}

function Pairing({ pairing, locked, onReplace }) {
  // The computer being paired is often not this one, so the browser's own
  // platform never picks for the owner.
  const [windows, setWindows] = useState(false)
  if (!pairing) return <p className="devices-block__text" role="status">Getting its pairing command…</p>
  const command = windows ? pairing.windows_install_command : pairing.install_command
  return (
    <div className="devices-block">
      <p className="devices-block__title">Run this on the computer</p>
      {pairing.windows_install_command && (
        <div className="devices-choice" role="group" aria-label="Computer type">
          <button type="button" aria-pressed={!windows} onClick={() => setWindows(false)}>Mac or Linux</button>
          <button type="button" aria-pressed={windows} onClick={() => setWindows(true)}>Windows</button>
        </div>
      )}
      {/* Keyed so "Copied" never carries over to a command that wasn't. */}
      <CopyCommand key={command} command={command} label={windows ? 'PowerShell pairing command' : 'Pairing command'} />
      <p className="devices-block__text">
        {windows ? 'Paste it into PowerShell. It runs in the background and starts again when you sign in.' : 'It needs Python 3, and installs a background service that reconnects after a restart.'}
        {' '}It works once, {pairingDeadline(pairing.expires_at)}, and this row shows the computer as soon as it connects.
        {' '}Shared it by mistake? <button type="button" className="settings-link" onClick={onReplace} disabled={locked}>Make a new command</button> and the old one stops working.
      </p>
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

function Details({ host, tails, pairing, locked, pending, updateResult, onStop, onUpdate, onRemove, onRename, onReplacePairing }) {
  const [renaming, setRenaming] = useState(false)
  const running = host.active_commands || []
  const finished = (host.recent_commands || []).slice(0, 20)
  const removal = removalOf(host)
  const updating = pending.includes(`update:${host.id}`)
  const busyLocked = locked || host.busy
  return (
    <div className="devices-details" id={`device-${host.id}`}>
      {!host.paired && <Pairing pairing={pairing} locked={locked} onReplace={onReplacePairing} />}
      {running.map(command => (
        <RunningCommand key={command.id} command={command} tail={tails[command.id]} locked={locked}
          stopping={pending.includes(`stop:${command.id}`)} onStop={() => onStop(command)} />
      ))}
      {finished.length > 0 && <FinishedCommands host={host} commands={finished} />}
      {host.paired && !running.length && !finished.length && <p className="devices-block__text">No recent commands.</p>}
      {(host.runner_update_available || updateResult || updating) &&
        <RunnerUpdate host={host} updating={updating} result={updateResult} locked={locked} onUpdate={onUpdate} />}
      {renaming
        ? <Rename host={host} saving={pending.includes(`rename:${host.id}`)} locked={locked} onCancel={() => setRenaming(false)}
          onSave={async name => { const failed = await onRename(name); if (!failed) setRenaming(false); return failed }} />
        : (
          <div className="settings-actions">
            <button type="button" className={BUTTON} onClick={() => setRenaming(true)} disabled={locked}>Rename</button>
            <button type="button" className="settings__btn settings__btn--danger settings__btn--sm" onClick={onRemove}
              disabled={busyLocked || pending.includes(`remove:${host.id}`)}>
              {pending.includes(`remove:${host.id}`) ? (host.online ? 'Disconnecting…' : 'Removing…') : removal.action}
            </button>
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
    </div>
  )
}

export default function DeviceRow({ host, expanded, onToggle, ...details }) {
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
      {expanded && <Details host={host} {...details} />}
    </div>
  )
}
