/** Automatic scheduling is one coherent subgroup of the existing Updates list. */
import { useEffect, useId, useRef, useState } from 'react'
import { lastRunSummary, runTimeLabel, scheduleRule } from '../../lib/platformAutoUpdate.js'
import useAutomaticUpdates from './useAutomaticUpdates.js'
import AutomaticUpdatesForm from './AutomaticUpdatesForm.jsx'
import './AutomaticUpdates.css'

function LastRun({ view }) {
  if (!view) return 'Checking…'
  const last = lastRunSummary(view)
  if (!last) return 'None yet'
  return <span className={last.tone ? `auto-update__last auto-update__last--${last.tone}` : 'auto-update__last'}>{last.when}. {last.text}</span>
}

export default function AutomaticUpdatesRows({ active }) {
  const controller = useAutomaticUpdates({ active })
  const { view, loadError, error, loading, saving, savedAt, draft, dirty, beginEdit, change, dismiss, save, retryLoading } = controller
  const panelId = useId()
  const panelRef = useRef(null)
  const closeRef = useRef(null)
  const drag = useRef(null)
  const [open, setOpen] = useState(false)
  // Keep the last draft painted while the closed sheet slides away; it is
  // hidden and inert by then, and the next open always starts a fresh draft.
  const lastDraft = useRef(null)
  if (draft) lastDraft.current = draft
  const shown = draft || lastDraft.current
  const close = () => panelRef.current?.hidePopover()

  useEffect(() => { if (!active) panelRef.current?.hidePopover() }, [active])
  useEffect(() => {
    if (!open) return
    // dvh alone does not account for keyboards that resize only the visual
    // viewport. Keep the sheet and its scroll budget above that keyboard.
    const viewport = window.visualViewport
    if (!viewport) return
    const panel = panelRef.current
    const fit = () => {
      panel?.style.setProperty('--auto-update-viewport', `${viewport.height}px`)
      panel?.style.setProperty('--auto-update-keyboard-inset', `${Math.max(0, window.innerHeight - viewport.height - viewport.offsetTop)}px`)
    }
    fit()
    viewport.addEventListener('resize', fit)
    viewport.addEventListener('scroll', fit)
    return () => {
      viewport.removeEventListener('resize', fit)
      viewport.removeEventListener('scroll', fit)
      panel?.style.removeProperty('--auto-update-viewport')
      panel?.style.removeProperty('--auto-update-keyboard-inset')
    }
  }, [open])

  async function submit() {
    if (await save()) close()
  }

  return <section className="platform-updates__group auto-update__group" aria-label="Automatic updates">
    <div className="auto-update__heading">
      <h3 className="settings-item__title">Automatic updates</h3>
      <button type="button" popoverTarget={panelId} disabled={!active || !view || saving} aria-expanded={open}
        className="settings__btn settings__btn--outline settings__btn--sm auto-update__open">Edit schedule</button>
    </div>
    <dl className="auto-update__metadata">
      <div><dt>Schedule</dt><dd>{view ? scheduleRule(view.schedule) : loadError ? 'Unavailable' : 'Checking…'}</dd></div>
      <div><dt>Next run</dt><dd>{!view ? (loadError ? 'Unavailable' : 'Checking…') : !view.schedule.enabled ? 'Not scheduled' : view.next_run
        ? <span key={savedAt} className={savedAt ? 'auto-update__saved' : undefined}>{runTimeLabel(view.next_run, view.schedule.timezone)}</span> : 'Not scheduled'}</dd></div>
      <div><dt>Last run</dt><dd>{!view && loadError ? 'Unavailable' : <LastRun view={view} />}</dd></div>
    </dl>
    {loadError && <div className="auto-update__load-error">
      <p className="auto-update__error" role="alert">{loadError}</p>
      <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" disabled={loading}
        onClick={() => retryLoading()}>{loading ? 'Checking…' : 'Retry schedule'}</button>
    </div>}
    <div ref={panelRef} id={panelId} popover="auto" role="dialog" className="auto-update__panel" aria-labelledby={`${panelId}-title`}
      onBeforeToggle={event => { if (event.newState === 'open') beginEdit(); else dismiss() }}
      onToggle={event => {
        const opening = event.newState === 'open'
        setOpen(opening)
        // React never writes the autofocus attribute, so move focus into the sheet here.
        if (opening) closeRef.current?.focus({ preventScroll: true })
      }}>
      <button type="button" className="auto-update__handle" aria-label="Dismiss update schedule" onClick={close}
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
        <h2 id={`${panelId}-title`}>Update schedule</h2>
        <button ref={closeRef} type="button" className="settings__btn settings__btn--outline settings__btn--sm auto-update__close"
          popoverTarget={panelId} popoverTargetAction="hide">Close</button>
      </div>
      {shown && <AutomaticUpdatesForm schedule={shown} change={change} save={submit} saving={saving} dirty={dirty} error={error} />}
    </div>
  </section>
}
