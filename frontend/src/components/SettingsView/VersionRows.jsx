/** The Version row in the Updates list: the release channel and the local changes, with a Change sheet for the channel and a View changes sheet for the changes, Return and the saved changes. */
import { useEffect, useId, useRef, useState } from 'react'
import { Branch, Code, X } from '@openai/apps-sdk-ui/components/Icon'
import { guardDismissTap } from '../../lib/popoverDismissTap.js'
import {
  CHANNEL_SWITCH_HINT, RELEASE_CHANNELS, STABLE_NOT_HOSTED,
  channelWaitNote, localChangesSummary, versionSummary,
} from '../../lib/platformVersion.js'
import useReleaseVersion from './useReleaseVersion.js'
import LocalChangesModal from './LocalChangesModal.jsx'
import './VersionRows.css'

// The sheet starts from the saved channel each time it opens, and closes once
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
      <fieldset className="auto-update__fields release-channel__options" disabled={saving}>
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
      <p id={hintId} className="auto-update__hint">{CHANNEL_SWITCH_HINT}</p>
      {error && <p className="auto-update__error" role="alert">{error}</p>}
      <div className="auto-update__footer">
        <button type="submit" className="settings__btn auto-update__save"
          disabled={saving || !choice || choice === view.channel}>{saving ? 'Saving…' : 'Save'}</button>
      </div>
    </form>
  )
}

// The Change sheet is the same native popover sheet as Update schedule
// (AutomaticUpdatesRows.jsx): centred on the Updates card, a bottom sheet with
// a drag handle on a phone, and closed by Close, Escape or a tap outside.
// View changes is a text button while the row has room, and its icon alone
// (named by its label) on a narrow Settings (VersionRows.css).
export function VersionRowsView({
  view, active = true, loadError, error, saving, choose, clearError, staleNote, retryRead,
  changed, restoring = null, onResolve, onCancel,
}) {
  const panelId = useId()
  const [opened, setOpened] = useState(0)
  const [open, setOpen] = useState(false)
  const [showChanges, setShowChanges] = useState(false)
  const changesRef = useRef(null)
  const panelRef = useRef(null)
  const closeRef = useRef(null)
  const drag = useRef(null)
  const close = () => panelRef.current?.hidePopover()
  useEffect(() => { if (!active) panelRef.current?.hidePopover() }, [active])
  // The tap that light-dismisses the sheet only closes it (popoverDismissTap.js).
  useEffect(() => open ? guardDismissTap(panelRef.current) : undefined, [open])
  const note = channelWaitNote(view)
  function toggle(event) {
    const isOpen = event.newState === 'open'
    setOpen(isOpen)
    if (isOpen) {
      clearError?.()
      setOpened(count => count + 1)
      closeRef.current?.focus({ preventScroll: true })
    }
  }
  return <>
    <div className="settings-item settings-item--icon-row platform-updates__row version-row">
      <span className="settings-item__icon" aria-hidden="true"><Branch width={18} height={18} /></span>
      <span className="settings-item__body">
        <span className="settings-item__title">Version</span>
        <span className="settings-item__sub settings-item__sub--wrap">{view ? versionSummary(view) : loadError || 'Checking…'}</span>
        {view && <span className="settings-item__sub settings-item__sub--wrap">{localChangesSummary(view)}</span>}
      </span>
      <span className="settings-item__trail">
        <button type="button" popoverTarget={panelId} disabled={!active || !view} aria-expanded={open} aria-label="Change release channel"
          className="settings__btn settings__btn--outline settings__btn--sm release-channel__open">Change</button>
        <button ref={changesRef} type="button" disabled={!active || !view} onClick={() => setShowChanges(true)} aria-label="View changes"
          className="settings__btn settings__btn--outline settings__btn--sm version-row__view">
          <Code width={16} height={16} aria-hidden="true" className="version-row__view-icon" />
          <span className="version-row__view-label">View changes</span>
        </button>
      </span>
    </div>
    <div className="settings-item-panel platform-updates__notes">
      {note && <p className="platform-updates__description">{note}</p>}
      {staleNote && <div className="platform-updates__description" role="alert">
        <p>{staleNote}</p>
        <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={retryRead}>Try again</button>
      </div>}
    </div>
    <div ref={panelRef} id={panelId} popover="auto" role="dialog" className="auto-update__panel release-channel__panel"
      aria-labelledby={`${panelId}-title`} onToggle={toggle}>
      <button type="button" className="auto-update__handle" aria-label="Dismiss release channel" onClick={close}
        onPointerDown={event => {
          drag.current = { x: event.clientX, y: event.clientY }
          event.currentTarget.setPointerCapture(event.pointerId)
        }}
        onPointerUp={event => {
          const start = drag.current
          drag.current = null
          if (start && event.clientY - start.y > 40 && Math.abs(event.clientX - start.x) < 80) close()
        }} onPointerCancel={() => { drag.current = null }}><span /></button>
      <div className="auto-update__panel-heading">
        <h2 id={`${panelId}-title`}>Release channel</h2>
        <button ref={closeRef} type="button" className="auto-update__close" aria-label="Close release channel"
          popoverTarget={panelId} popoverTargetAction="hide"><X width={16} height={16} aria-hidden="true" /></button>
      </div>
      {view && <ChannelForm key={opened} view={view} saving={saving} error={error} onChoose={choose} />}
    </div>
    {showChanges && view && (
      <LocalChangesModal view={view} onClose={() => setShowChanges(false)} restoreFocusRef={changesRef}
        onChanged={changed} restoring={restoring} onResolve={onResolve} onCancel={onCancel} />
    )}
  </>
}

export default function VersionRows({ active, refreshKey, onChosen, restoring, onResolve, onCancel }) {
  return <VersionRowsView active={active} restoring={restoring} onResolve={onResolve} onCancel={onCancel}
    {...useReleaseVersion({ active, refreshKey, onChosen })} />
}
