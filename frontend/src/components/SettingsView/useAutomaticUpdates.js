/** Server state stays in the query cache; only Save schedule writes a draft. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client.js'
import { platformAutoUpdateQueries } from '../../hooks/queries.js'
import { deviceTimeZone, isScheduleTime, scheduleRule } from '../../lib/platformAutoUpdate.js'

// A dismissed/unmounted editor may still have an explicitly requested write in
// flight. Do not let a second editor race that write on this query client.
const writing = new WeakSet()
const EDITABLE = ['enabled', 'frequency', 'weekday', 'day_of_month', 'time']
const CHANGED_ELSEWHERE = 'This schedule changed somewhere else; the sheet now shows the latest one.'
const ALREADY_INCLUDED = 'This schedule changed somewhere else and already includes your changes.'
const SAVED_FIELDS = [...EDITABLE, 'timezone']

// The schedule the sheet shows, in the zone this editor will save.
const intended = draft => ({ ...draft.base, ...draft.patch, timezone: draft.zone })
const sameSchedule = (a, b) => SAVED_FIELDS.every(field => a[field] === b[field])

// The editor keeps only the fields the owner changed, on top of a base schedule.
function rebase(base, patch) {
  const next = {}
  for (const [field, value] of Object.entries(patch)) if (value !== base[field]) next[field] = value
  // Updates that are off keep their saved time: the time field is disabled then,
  // and the server needs a full HH:mm even for a schedule that is off.
  const shown = { ...base, ...next }
  if (!shown.enabled && !isScheduleTime(shown.time)) delete next.time
  return next
}

async function readBody(response, fallback) {
  const body = await response.json().catch(() => null)
  if (response.ok && body?.schedule) return body
  const detail = body?.detail
  throw new Error(detail?.message || (typeof detail === 'string' && detail) || fallback)
}

export default function useAutomaticUpdates({ active }) {
  const queryClient = useQueryClient()
  const query = platformAutoUpdateQueries.current.useQuery({ enabled: active })
  const view = query.data || null
  const key = platformAutoUpdateQueries.current.key
  const [editor, setEditor] = useState(null)
  const editorRef = useRef(null)
  const session = useRef(0)
  const mounted = useRef(false)
  const busy = useRef(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [savedAt, setSavedAt] = useState(0)

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; session.current += 1 }
  }, [])

  const dismiss = useCallback(() => {
    session.current += 1
    editorRef.current = null
    setEditor(null)
    setError('')
  }, [])
  useEffect(() => { if (!active) dismiss() }, [active, dismiss])

  const beginEdit = useCallback(() => {
    const current = queryClient.getQueryData(key)
    if (!active || !current?.schedule || busy.current) return
    session.current += 1
    // Times are wall-clock times on this device, as before: saving adopts its zone.
    const zone = deviceTimeZone()
    const next = { base: { ...current.schedule }, patch: zone === current.schedule.timezone ? {} : { timezone: zone }, zone }
    editorRef.current = next
    setEditor(next)
    setError('')
  }, [active, queryClient, key])

  const change = useCallback(patch => {
    if (!editorRef.current || busy.current) return
    const current = editorRef.current
    const edits = {}
    for (const field of EDITABLE) if (Object.hasOwn(patch, field)) edits[field] = patch[field]
    const next = { ...current, patch: rebase(current.base, { ...current.patch, ...edits }) }
    editorRef.current = next
    setEditor(next)
    setError('')
  }, [])

  const save = useCallback(async () => {
    const draft = editorRef.current
    if (!active || !draft || !Object.keys(draft.patch).length || busy.current) return false
    if (writing.has(queryClient)) {
      setError('A schedule is still being saved. Try again in a moment.')
      return false
    }
    busy.current = true
    writing.add(queryClient)
    const started = session.current
    setSaving(true)
    setError('')
    try {
      // Cached/persisted data and a focus refetch may be stale. Rebase only the
      // owner's edited fields and this device's zone on a fresh schedule,
      // preserving every unknown server field. Never optimistically publish a draft.
      await queryClient.cancelQueries({ queryKey: key, exact: true })
      const seen = queryClient.getQueryData(key)
      // An answer can be older than a run that finished while it was on its way.
      // It settles the schedule; run state read since this Save began stays, and a
      // fresh read (which may fail without failing the Save) has the last word.
      const publish = async answer => {
        await queryClient.cancelQueries({ queryKey: key, exact: true })
        queryClient.setQueryData(key, latest => latest && latest !== seen
          ? { ...latest, schedule: answer.schedule, next_run: answer.next_run }
          : answer)
        void platformAutoUpdateQueries.current.refresh(queryClient)
      }
      const current = await readBody(await api.platform.autoUpdate(), 'Could not refresh the schedule. Try saving again.')
      const wanted = intended(draft)
      // Never save a schedule other than the one the sheet showed. When the fresh
      // copy changes what this edit means (another tab switched weekly to monthly,
      // say), show the fresh schedule with the edits on top and let the owner
      // review it before saving again.
      const fresh = { ...current.schedule, ...draft.patch, timezone: draft.zone }
      if (scheduleRule(fresh) !== scheduleRule(wanted)) {
        await publish(current)
        if (mounted.current && started === session.current) {
          // Keep the zone this editor saves in, so the refreshed sheet shows the
          // same time zone the next Save writes.
          const next = { base: { ...current.schedule }, patch: rebase(current.schedule, { ...draft.patch, timezone: draft.zone }), zone: draft.zone }
          editorRef.current = next
          setEditor(next)
          setError(Object.keys(next.patch).length ? CHANGED_ELSEWHERE : ALREADY_INCLUDED)
        }
        return false
      }
      // A save whose reply was lost (or the same choice made elsewhere) is already
      // done: writing it again would move the server's last-handled mark and can
      // skip a run that is due now. Compare with the schedule this Save would
      // write (the fresh copy with the edits on top), not with the opening draft:
      // a field changed in another tab is part of what the first Save wrote.
      if (sameSchedule(current.schedule, fresh)) {
        await publish(current)
        if (mounted.current && started === session.current) {
          setSavedAt(Date.now())
          editorRef.current = null
          setEditor(null)
        }
        return mounted.current && started === session.current
      }
      const schedule = fresh
      const body = await readBody(await api.platform.saveAutoUpdate(schedule), 'Möbius could not save the schedule. Try again.')
      // A read begun during the PUT must not land after the saved response.
      await publish(body)
      if (mounted.current && started === session.current) {
        setSavedAt(Date.now())
        editorRef.current = null
        setEditor(null)
      }
      return mounted.current && started === session.current
    } catch (cause) {
      // Keep exactly this draft for retry, without rolling the query cache back
      // to an old snapshot or closing a newer editing session.
      if (mounted.current && started === session.current) setError(cause?.message || 'Could not save the schedule. Try again.')
      return false
    } finally {
      writing.delete(queryClient)
      busy.current = false
      if (mounted.current) setSaving(false)
    }
  }, [active, queryClient, key])

  const loadError = query.isError ? 'Could not refresh the schedule. Try again.' : ''
  return {
    view, loadError, error, savedAt, saving,
    loading: query.isFetching || (!view && !query.isError),
    draft: editor ? { ...editor.base, ...editor.patch } : null,
    dirty: !!editor && Object.keys(editor.patch).length > 0,
    beginEdit, change, dismiss, save,
    retryLoading: query.refetch,
  }
}
