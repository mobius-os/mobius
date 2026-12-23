/** The View changes sheet: how the running code differs from the official version it is based on, Return to that version with the changes saved, and the saved changes to view, restore or delete. */
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQueryClient } from '@tanstack/react-query'
import { X } from '@openai/apps-sdk-ui/components/Icon'
import { api } from '../../api/client.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { platformVersionQueries } from '../../hooks/queries.js'
import {
  channelName, comparedWith, count, hasLocalChanges, leftOutNote, localChangeCount, localChangesKey,
  localChangesSummary, readLocalChanges, restoreConflict, restoreDone, returnBlockedReason, returnDone,
  returnTarget, savedDetail, savedLabel, savedStatus, savedUnitState, sendChange,
} from '../../lib/platformVersion.js'
import UnifiedDiff from '../DiffView/UnifiedDiff.jsx'
import Button from '../ui/Button.jsx'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import './UpdateReviewModal.css'
import './VersionRows.css'

export function LocalChangesBody({ view, shown, error, onRetry }) {
  const leftOut = leftOutNote(shown?.left_out)
  return <>
    <p className="urm__notice">{comparedWith(view)}</p>
    {error ? <div className="urm__notice release-channel__retry" role="alert">
      <p>{error}</p>
      {onRetry && <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={onRetry}>Try again</button>}
    </div>
      : !shown ? <p className="urm__notice" role="status">Loading the changes…</p>
        : <>
          {leftOut && <p className="urm__notice">{leftOut}</p>}
          {shown.files_truncated && <p>Showing the first {shown.files.length} files.</p>}
          <UnifiedDiff diff={shown.diff} summaryOverrides={shown.files} diffTruncated={shown.diff_truncated} />
        </>}
  </>
}

// Each answer is kept with the summary it was read for, and only the answer
// for the summary on screen is shown: when the summary is read again (after
// the server said the code changed, by a retry, or by any other refresh), the
// view loads the new one rather than keeping an old patch or error.
function useLocalDiff(local, { enabled, fetchDiff, readSummary }) {
  const key = localChangesKey(local)
  const [answer, setAnswer] = useState(null)
  const [retries, setRetries] = useState(0)
  // A retry reads the summary before the diff. The server saying the code
  // changed reads it again by itself once; if the next summary is refused
  // too, the owner retries rather than the view looping.
  const retrying = useRef(false)
  const refreshOnChange = useRef(true)

  useEffect(() => {
    if (!enabled) return undefined
    let live = true
    const refreshFirst = retrying.current
    retrying.current = false
    if (refreshFirst) refreshOnChange.current = true
    readLocalChanges(local, {
      fetchDiff,
      readSummary: () => {
        // Reading it by itself after a change spends the one automatic read.
        if (!refreshFirst) refreshOnChange.current = false
        return readSummary()
      },
      refreshFirst,
      refreshOnChange: refreshOnChange.current,
    }).then(next => {
      if (next.shown) refreshOnChange.current = true
      if (live && !next.moved) setAnswer(next)
    })
    return () => { live = false }
    // `key` names everything read from `local`; a refetch that returns the
    // same summary is not a new one.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, retries, enabled])

  const retry = useCallback(() => {
    retrying.current = true
    setAnswer(null)
    setRetries(value => value + 1)
  }, [])
  return { current: answer?.key === key ? answer : null, retry }
}

// One read of something the sheet shows (the saved sets, one set's diff),
// again whenever `key` changes or the owner retries.
function useRead(read, key, fallback) {
  const [state, setState] = useState({ key: null })
  const [retries, setRetries] = useState(0)
  useEffect(() => {
    if (key == null) return undefined
    let live = true
    sendChange(read, fallback).then(result => {
      if (live) setState({ key, ...(result.ok ? { data: result.body } : { error: result.message }) })
    })
    return () => { live = false }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, retries])
  const current = state.key === key ? state : { key }
  return { ...current, loading: key != null && !current.data && !current.error, retry: () => setRetries(value => value + 1) }
}

function Pill({ text, tone }) {
  return <span className="local-changes__pill" data-tone={tone || undefined}>{text}</span>
}

function Refusal({ message, children }) {
  return <div className="local-changes__refusal" role="alert"><p>{message}</p>{children}</div>
}

function Done({ children }) {
  return <p className="local-changes__done" role="status">{children}</p>
}

function ReadFailed({ message, onRetry }) {
  return <div className="urm__notice release-channel__retry" role="alert">
    <p>{message}</p>
    <Button variant="outline" size="sm" onClick={onRetry}>Try again</Button>
  </div>
}

export function ReturnCard({ view, onReturn }) {
  const blocked = returnBlockedReason(view)
  const name = channelName(view.channel) || 'Latest'
  return <section className="local-changes__card" aria-label={`Return to clean ${name}`}>
    <h3 className="local-changes__card-title">Return to clean {name}</h3>
    <p className="local-changes__meta">{blocked || 'Saves these changes so nothing is lost, then removes them. You can restore them any time.'}</p>
    <div className="local-changes__actions">
      <Button variant="outline" size="sm" disabled={!!blocked} onClick={onReturn}>Return to {name}…</Button>
    </div>
  </section>
}

export function SavedSetCard({ set, restoring, onView, onRestore, onDelete }) {
  const label = savedLabel(set.name)
  return <li className="local-changes__card">
    <div className="local-changes__card-head">
      <b className="local-changes__card-title">{label}</b>
      <Pill {...savedStatus(set)} />
    </div>
    <p className="local-changes__meta">{savedDetail(set)}</p>
    <div className="local-changes__actions">
      <Button variant="outline" size="sm" onClick={onView} aria-label={`View ${label}`}>View</Button>
      <Button size="sm" disabled={set.status === 'included' || !!restoring} onClick={onRestore} aria-label={`Restore ${label}`}>Restore…</Button>
      <Button variant="outline" color="danger" size="sm" disabled={restoring === set.name} onClick={onDelete} aria-label={`Delete ${label}`}>Delete…</Button>
    </div>
  </li>
}

export function SavedSection({ count: expected, saved, restoring, onView, onRestore, onDelete }) {
  const sets = saved.data || []
  if (!expected && !sets.length) return null
  return <section className="local-changes__saved" aria-labelledby="local-changes-saved">
    <h3 id="local-changes-saved" className="local-changes__heading">Saved changes ({saved.data ? sets.length : expected})</h3>
    {saved.error ? <ReadFailed message={saved.error} onRetry={saved.retry} />
      : saved.loading ? <p className="urm__notice" role="status">Loading the saved changes…</p>
        : <ul className="local-changes__list">{sets.map(set => <SavedSetCard key={set.name} set={set} restoring={restoring}
          onView={() => onView(set)} onRestore={() => onRestore(set)} onDelete={() => onDelete(set)} />)}</ul>}
  </section>
}

export function RestoringNotice({ name, busy, onResolve, onCancel }) {
  return <Refusal message={`Restoring “${savedLabel(name)}” stopped at a conflict and is waiting. Resolve it with an agent, or cancel the restore; your saved set is unchanged.`}>
    <ResolveActions busy={busy} onResolve={onResolve} onCancel={onCancel} />
  </Refusal>
}

function ResolveActions({ busy, onResolve, onCancel }) {
  return <div className="local-changes__actions">
    {onResolve && <Button size="sm" disabled={busy} onClick={onResolve}>Resolve with an agent</Button>}
    {onCancel && <Button variant="outline" size="sm" disabled={busy} onClick={onCancel}>Cancel restore</Button>}
  </div>
}

const MOVED = { code: 'version_changed', message: 'Your changes moved since you opened this. Review them again; nothing was changed.' }

// The confirmation stays bound to the summary it was opened for (`reviewed`):
// once the Version row reads a different one (`moved`), it asks to review
// again instead of offering to save changes nobody read.
export function ReturnPage({ view, reviewed, moved, outcome: answer, label, onReviewAgain }) {
  if (answer?.ok) return <Done>{returnDone(answer.body)}</Done>
  const local = reviewed || {}
  const outcome = moved ? MOVED : answer
  return <>
    <p>Your <b>{count(localChangeCount(local), 'local change')}</b> ({count(local.files || 0, 'file')}) will be
      saved as <b>“{label}”</b> and removed. Möbius then runs clean <b>{returnTarget(view)}</b>: the version you
      run now, without your changes. Review update brings anything newer as a separate step.</p>
    <p className="local-changes__meta">Uncommitted files are saved as one change. Files Möbius ignores, like the built app, stay as they are.</p>
    {outcome && <Refusal message={outcome.message}>
      {outcome.code === 'version_changed' && <div className="local-changes__actions">
        <Button variant="outline" size="sm" onClick={onReviewAgain}>Review again</Button>
      </div>}
    </Refusal>}
  </>
}

export function RestorePage({ view, set, outcome, busy, onResolve, onCancel }) {
  const result = outcome?.ok ? outcome.body : null
  if (result?.state === 'conflict') {
    return <Refusal message={restoreConflict(result.conflict_paths)}>
      <ResolveActions busy={busy} onResolve={onResolve} onCancel={onCancel} />
    </Refusal>
  }
  if (result) return <Done>{restoreDone(result)}</Done>
  return <>
    <p>Puts <b>“{savedLabel(set.name)}”</b> back on top of what runs now (<b>{returnTarget(view)}</b>). Your current local changes stay.</p>
    <ul className="local-changes__units" aria-label="What restoring does">
      {set.units.map((unit, index) => <li key={`${index}:${unit.subject}`}>
        <span>{unit.subject}</span><Pill {...savedUnitState(unit.state)} />
      </li>)}
    </ul>
    {outcome && <Refusal message={outcome.message} />}
  </>
}

export function DeletePage({ set, outcome }) {
  return <>
    <p>Delete <b>“{savedLabel(set.name)}”</b>? This can’t be undone.</p>
    {outcome && !outcome.ok && <Refusal message={outcome.message} />}
  </>
}

function SavedDiffPage({ set, shown }) {
  return <>
    <p className="local-changes__meta">{savedDetail(set)}</p>
    {shown.error ? <ReadFailed message={shown.error} onRetry={shown.retry} />
      : !shown.data ? <p className="urm__notice" role="status">Loading the changes…</p>
        : <UnifiedDiff diff={shown.data.diff} summaryOverrides={shown.data.files} diffTruncated={shown.data.diff_truncated} />}
  </>
}

const TITLES = {
  return: view => `Return to clean ${channelName(view.channel) || 'Latest'}`,
  restore: () => 'Restore saved changes',
  view: (_view, page) => savedLabel(page.set.name),
  delete: () => 'Delete saved changes?',
}

// The sheet's pages. Every change goes to the server once, its answer is
// shown where it was asked (a refusal says nothing was changed), and the
// Version row reads again after anything that may have changed it.
export function LocalChangesSheet({
  view, client = api.platform, readSummary, onChanged, onResolve, onCancel, restoring = null,
  onClose, onBusy, closeRef, titleId, now = () => new Date(),
}) {
  const [page, setPage] = useState({ name: 'list' })
  const [outcome, setOutcome] = useState(null)
  const [busy, setBusyState] = useState(false)
  const setBusy = value => { setBusyState(value); onBusy?.(value) }
  const [notice, setNotice] = useState('')
  const [cancelRefusal, setCancelRefusal] = useState('')
  const [reloads, setReloads] = useState(0)
  const [label, setLabel] = useState('')
  const diff = useLocalDiff(view.local, { enabled: hasLocalChanges(view), fetchDiff: client.versionDiff, readSummary })
  const saved = useRead(client.savedChanges, view.saved > 0 || reloads ? `${localChangesKey(view.local)}|${view.saved}|${reloads}` : null,
    'Could not read the saved changes. Try again.')
  const shownSet = useRead(() => client.savedChangesDiff(page.set?.name),
    page.name === 'view' ? page.set.name : null, 'Could not show these saved changes. Try again.')

  function go(name, set = null) {
    setOutcome(null)
    setNotice('')
    setCancelRefusal('')
    if (name === 'return') setLabel(savedLabel(now()))
    setPage({ name, set, reviewed: name === 'return' ? view.local : null })
  }

  async function send(request, fallback, { refresh } = {}) {
    setBusy(true)
    setOutcome(null)
    const result = await sendChange(request, fallback)
    // The answer shows before the row reads again, so a page never shows
    // the summary that changed under it.
    setOutcome(result)
    if (result.ok || refresh?.includes(result.code)) {
      setReloads(value => value + 1)
      await onChanged?.()
    }
    setBusy(false)
    return result
  }

  const local = view.local
  const reviewed = page.reviewed
  // Not while Save and return is with the server: its answer says.
  const moved = page.name === 'return' && !busy && localChangesKey(local) !== localChangesKey(reviewed)
  const actions = {
    return: () => send(() => client.returnToRelease({ head: reviewed.head_sha, comparison: reviewed.comparison_sha, tree: reviewed.tree_sha }),
      'Möbius could not return. Nothing was changed; try again.', { refresh: ['return_incomplete'] }),
    restore: () => send(() => client.restoreSavedChanges(page.set.name),
      'Möbius could not restore these changes. Your saved set is kept; try again.', { refresh: ['restore_incomplete'] }),
    delete: async () => {
      const result = await send(() => client.deleteSavedChanges(page.set.name), 'Could not delete these saved changes. Try again.')
      if (result.ok) {
        go('list')
        setNotice(`Deleted “${savedLabel(page.set.name)}”.`)
      }
    },
  }
  async function reviewAgain() {
    await onChanged?.()
    go('list')
  }
  function resolve() {
    onClose?.()
    onResolve?.()
  }
  async function cancel() {
    setBusy(true)
    setCancelRefusal('')
    const cancelled = await onCancel?.({ onRefused: setCancelRefusal })
    setBusy(false)
    if (!cancelled) return
    go('list')
    setReloads(value => value + 1)
    setNotice('Restore cancelled. Nothing changed; your saved set is kept.')
  }

  const settled = outcome?.ok
  const parked = outcome?.ok && outcome.body?.state === 'conflict'
  const title = page.name === 'list' ? 'Local changes' : TITLES[page.name](view, page)
  const back = <Button variant="outline" size="sm" disabled={busy} onClick={() => go('list')}>Back</Button>
  const close = <Button size="sm" disabled={busy} onClick={onClose}>Close</Button>
  const foot = page.name === 'list' ? <Button variant="outline" size="sm" onClick={onClose}>Close</Button>
    : page.name === 'view' ? back
      : settled ? (parked ? null : close)
        : page.name === 'return' ? <>{back}{!moved && <Button size="sm" disabled={busy} onClick={actions.return}>{busy ? 'Saving…' : 'Save and return'}</Button>}</>
          : page.name === 'restore' ? <>{back}<Button size="sm" disabled={busy} onClick={actions.restore}>{busy ? 'Restoring…' : 'Restore'}</Button></>
            : <>{back}<Button color="danger" size="sm" disabled={busy} onClick={actions.delete}>{busy ? 'Deleting…' : 'Delete'}</Button></>

  return <>
    <div className="urm__head">
      <h2 id={titleId} className="urm__title">{title}</h2>
      <button ref={closeRef} type="button" className="urm__close" onClick={onClose} aria-label="Close" disabled={busy}>
        <X width={20} height={20} />
      </button>
    </div>
    <div className="urm__body local-changes">
      {cancelRefusal && <Refusal message={cancelRefusal} />}
      {page.name === 'list' ? <>
        {restoring && <RestoringNotice name={restoring} busy={busy} onResolve={onResolve && resolve} onCancel={onCancel && cancel} />}
        {notice && <Done>{notice}</Done>}
        {hasLocalChanges(view)
          ? <LocalChangesBody view={view} shown={diff.current?.shown} error={diff.current?.error}
            onRetry={diff.current?.retry ? diff.retry : null} />
          : <p className="urm__notice">{local ? `No local changes. Möbius runs clean ${returnTarget(view)}.` : localChangesSummary(view)}</p>}
        {local?.files > 0 && <ReturnCard view={view} onReturn={() => go('return')} />}
        <SavedSection count={view.saved} saved={saved} restoring={restoring} onView={set => go('view', set)}
          onRestore={set => go('restore', set)} onDelete={set => go('delete', set)} />
      </>
        : page.name === 'return' ? <ReturnPage view={view} reviewed={reviewed} moved={moved} outcome={outcome} label={label} onReviewAgain={reviewAgain} />
          : page.name === 'restore' ? <RestorePage view={view} set={page.set} outcome={outcome} busy={busy}
            onResolve={onResolve && resolve} onCancel={onCancel && cancel} />
            : page.name === 'view' ? <SavedDiffPage set={page.set} shown={shownSet} />
              : <DeletePage set={page.set} outcome={outcome} />}
    </div>
    {foot && <div className="urm__foot">{foot}</div>}
  </>
}

export default function LocalChangesModal({ view, onClose, restoreFocusRef, onChanged, onResolve, onCancel, restoring }) {
  const queryClient = useQueryClient()
  const dialogRef = useRef(null)
  const closeRef = useRef(null)
  const titleId = useId()
  const overlay = useOverlayHost()
  const readSummary = useCallback(() => platformVersionQueries.current.read(queryClient), [queryClient])
  // While a change is with the server the sheet stays open to show its answer.
  const busy = useRef(false)
  const requestClose = useCallback(() => { if (!busy.current) onClose() }, [onClose])
  useDialogFocus({ containerRef: dialogRef, initialFocusRef: closeRef, restoreFocusRef, onClose: requestClose, ...overlay.focus })

  if (!overlay.host) return null
  return createPortal(
    <div className={`urm__overlay ${overlay.layerClass}`} role="presentation" onClick={requestClose}>
      <div ref={dialogRef} className="urm release-channel__changes" role="dialog" aria-modal="false"
        aria-labelledby={titleId} tabIndex={-1} onClick={event => event.stopPropagation()}>
        <LocalChangesSheet view={view} readSummary={readSummary} onChanged={onChanged} onResolve={onResolve}
          onCancel={onCancel} restoring={restoring} onClose={requestClose} onBusy={value => { busy.current = value }}
          closeRef={closeRef} titleId={titleId} />
      </div>
    </div>,
    overlay.host,
  )
}
