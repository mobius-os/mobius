/** The Version rows in the Updates card: the release channel with a Change panel, and the local changes with a read-only view of them. */
import { useEffect, useId, useRef, useState } from 'react'
import { guardDismissTap } from '../../lib/popoverDismissTap.js'
import {
  CHANNEL_SWITCH_HINT, RELEASE_CHANNELS, STABLE_NOT_HOSTED,
  channelWaitNote, hasLocalChanges, localChangesSummary, versionSummary,
} from '../../lib/platformVersion.js'
import useReleaseVersion from './useReleaseVersion.js'
import LocalChangesModal from './LocalChangesModal.jsx'
import './VersionRows.css'

// The panel starts from the saved channel each time it opens, and closes once
// the server recorded the choice.
export function ChannelForm({ view, saving, error, onChoose }) {
  const [choice, setChoice] = useState(view.channel)
  const hintId = useId()
  async function submit(event) {
    event.preventDefault()
    if (await onChoose(choice)) event.target.closest('[popover]')?.hidePopover?.()
  }
  return (
    <form className="release-channel__form" onSubmit={submit} aria-describedby={hintId}>
      <fieldset className="release-channel__options" disabled={saving}>
        <legend>Get updates from</legend>
        {RELEASE_CHANNELS.map(option => {
          const unavailable = option.id === 'stable' && !view.stable_available
          return (
            <label key={option.id} className="release-channel__option">
              <input type="radio" name="release-channel" value={option.id} checked={choice === option.id}
                disabled={unavailable} onChange={() => setChoice(option.id)} />
              <span><b>{option.name}</b><small>{unavailable ? STABLE_NOT_HOSTED : option.detail}</small></span>
            </label>
          )
        })}
      </fieldset>
      <p id={hintId} className="release-channel__hint">{CHANNEL_SWITCH_HINT}</p>
      {error && <p className="auto-update__error" role="alert">{error}</p>}
      <button type="submit" className="settings__btn settings__btn--sm release-channel__save"
        disabled={saving || !choice || choice === view.channel}>{saving ? 'Saving…' : 'Save'}</button>
    </form>
  )
}

export function VersionRowsView({ view, loadError, error, saving, choose, clearError, staleNote, retryRead }) {
  const panelId = useId()
  const [opened, setOpened] = useState(0)
  const [open, setOpen] = useState(false)
  const [showChanges, setShowChanges] = useState(false)
  const changesRef = useRef(null)
  const panelRef = useRef(null)
  useEffect(() => open ? guardDismissTap(panelRef.current) : undefined, [open])
  const note = channelWaitNote(view)
  function toggle(event) {
    const isOpen = event.newState === 'open'
    setOpen(isOpen)
    if (isOpen) { clearError?.(); setOpened(count => count + 1) }
  }
  return <>
    <hr className="platform-updates__rule" />
    <dl className="platform-updates__versions">
      <dt>Version</dt><dd>{view ? versionSummary(view) : loadError || 'Checking…'}</dd>
    </dl>
    <button type="button" popoverTarget={panelId} disabled={!view} aria-expanded={open} aria-label="Change release channel"
      className="settings__btn settings__btn--outline settings__btn--sm release-channel__action">Change</button>
    <dl className="platform-updates__versions">
      <dt>Local changes</dt><dd>{view ? localChangesSummary(view) : loadError ? 'Unavailable' : 'Checking…'}</dd>
    </dl>
    {hasLocalChanges(view) && (
      <button ref={changesRef} type="button" onClick={() => setShowChanges(true)} aria-label="View local changes"
        className="settings__btn settings__btn--outline settings__btn--sm release-channel__action">View changes</button>
    )}
    {note && <p className="release-channel__note">{note}</p>}
    {staleNote && <div className="release-channel__note release-channel__retry" role="alert">
      <p>{staleNote}</p>
      <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={retryRead}>Try again</button>
    </div>}
    {open && <span className="auto-update__dim" aria-hidden="true" />}
    <div ref={panelRef} id={panelId} popover="auto" className="auto-update__panel" aria-label="Release channel" onToggle={toggle}>
      {view && <ChannelForm key={opened} view={view} saving={saving} error={error} onChoose={choose} />}
    </div>
    {showChanges && view?.local && (
      <LocalChangesModal view={view} onClose={() => setShowChanges(false)} restoreFocusRef={changesRef} />
    )}
  </>
}

export default function VersionRows({ active, refreshKey, onChosen }) {
  return <VersionRowsView {...useReleaseVersion({ active, refreshKey, onChosen })} />
}
