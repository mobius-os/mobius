/** Automatic scheduling is one coherent subgroup of the existing Updates list. */
import { useEffect, useId, useRef, useState } from 'react'
import { Calendar, X } from '@openai/apps-sdk-ui/components/Icon'
import { lastRunSummary, runDateLabel, runOutcomeBrief, scheduleBrief } from '../../lib/platformAutoUpdate.js'
import { guardDismissTap } from '../../lib/popoverDismissTap.js'
import useAutomaticUpdates from './useAutomaticUpdates.js'
import { isEditingField, sheetKeyboardInset } from './sheetKeyboardInset.js'
import AutomaticUpdatesForm from './AutomaticUpdatesForm.jsx'
import './AutomaticUpdates.css'

/** The last run: its time, then its outcome unless it simply updated. */
function lastRunLine(view, loadError) {
  if (!view) return loadError ? 'Last run unavailable' : 'Checking…'
  const last = lastRunSummary(view)
  if (!last) return 'Last run: none yet'
  const brief = last.tone === 'ok' ? '' : runOutcomeBrief(last.text)
  return `Last run ${last.when}${brief ? ` · ${brief}` : ''}`
}

/** The icon's dot: amber while the last run waits for the owner, else the schedule's on or off. */
function dotTone(view) {
  if (view.needs_owner) return 'waiting'
  return view.schedule.enabled ? 'on' : 'off'
}

/** "Daily at 03:00 · next 15 Dec", or Off, or the loading state. */
function scheduleLine(view, loadError) {
  if (!view) return loadError ? 'Unavailable' : 'Checking…'
  if (!view.schedule.enabled) return 'Off · updates only when you review them'
  const rule = scheduleBrief(view.schedule)
  const next = view.schedule.enabled && view.next_run ? runDateLabel(view.next_run, view.schedule.timezone) : ''
  return next ? `${rule} · next ${next}` : rule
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
  // The browser lets the tap that light-dismisses the sheet also click what
  // lies under it, ::backdrop included; that tap should only close the sheet.
  useEffect(() => open ? guardDismissTap(panelRef.current) : undefined, [open])
  useEffect(() => {
    if (!open) return
    // dvh alone does not account for keyboards that resize only the visual
    // viewport. Keep the sheet and its scroll budget above that keyboard.
    const viewport = window.visualViewport
    if (!viewport) return
    const panel = panelRef.current
    const fit = () => {
      panel?.style.setProperty('--auto-update-viewport', `${viewport.height}px`)
      const editing = isEditingField(document.activeElement) && panel?.contains(document.activeElement)
      const inset = sheetKeyboardInset({ layoutHeight: window.innerHeight, viewportHeight: viewport.height, viewportTop: viewport.offsetTop, editing })
      panel?.style.setProperty('--auto-update-keyboard-inset', `${inset}px`)
    }
    fit()
    panel?.addEventListener('focusin', fit)
    panel?.addEventListener('focusout', fit)
    viewport.addEventListener('resize', fit)
    viewport.addEventListener('scroll', fit)
    return () => {
      viewport.removeEventListener('resize', fit)
      viewport.removeEventListener('scroll', fit)
      panel?.removeEventListener('focusin', fit)
      panel?.removeEventListener('focusout', fit)
      panel?.style.removeProperty('--auto-update-viewport')
      panel?.style.removeProperty('--auto-update-keyboard-inset')
    }
  }, [open])

  async function submit() {
    if (await save()) close()
  }

  return <section className="platform-updates__group auto-update__group" aria-label="Automatic updates">
    <div className="settings-item settings-item--icon-row auto-update__heading">
      <span className={`settings-item__icon${view ? ` settings-item__icon--dot settings-item__icon--dot-${dotTone(view)}` : ''}`} aria-hidden="true"><Calendar width={18} height={18} /></span>
      <span className="settings-item__body">
        <h3 className="settings-item__title">Automatic updates</h3>
        <span key={savedAt} className={`settings-item__sub settings-item__sub--wrap${savedAt ? ' auto-update__saved' : ''}`}>{scheduleLine(view, loadError)}</span>
        <span className={`settings-item__sub settings-item__sub--wrap auto-update__last${view && lastRunSummary(view)?.tone ? ` auto-update__last--${lastRunSummary(view).tone}` : ''}`}>{lastRunLine(view, loadError)}</span>
      </span>
      <span className="settings-item__trail">
        <button type="button" popoverTarget={panelId} disabled={!active || !view || saving} aria-expanded={open} aria-label="Edit schedule"
          className="settings__btn settings__btn--outline settings__btn--sm auto-update__open">Edit</button>
      </span>
    </div>
    {loadError && <div className="auto-update__load-error settings-item-panel">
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
        <button ref={closeRef} type="button" className="auto-update__close" aria-label="Close update schedule"
          popoverTarget={panelId} popoverTargetAction="hide"><X width={16} height={16} aria-hidden="true" /></button>
      </div>
      {shown && <AutomaticUpdatesForm schedule={shown} change={change} save={submit} done={close} saving={saving} dirty={dirty} error={error} />}
    </div>
  </section>
}
