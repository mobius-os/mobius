import { useEffect, useId, useMemo, useRef } from 'react'
import { fileDraftKeeper } from '../lib/projectFileDrafts.js'
import { reportUnsavedText } from '../lib/unsavedText.js'

// Typing goes to storage after this pause; a file starting or ending its
// unsaved typing goes at once. Typing a co-editing session is still sending
// (`settling`) is usually confirmed well within the pause, so it only ever
// waits for it (or for the page to be hidden or left).
export const KEEP_TYPING_AFTER_MS = 1_000

/**
 * Keeps the project file editor's unsaved typing outside the screen
 * (lib/projectFileDrafts.js): in browser storage, written after a pause and
 * whenever the page is hidden or left (iOS rarely sends beforeunload, so
 * pagehide and visibilitychange carry it), and in this tab's unsaved-text list
 * for a link guest's end screen (lib/unsavedText.js). While any is held, the
 * browser asks before the tab closes or reloads.
 *
 * `unsaved`: { [path]: { content, baseline, revision } }, a new object only
 * when it changes. `onHidden` runs when the page is hidden, to send a pending
 * save now. Returns the keeper, to `adopt` a draft reopened from storage.
 */
export default function useKeptFileDrafts(scope, unsaved, onHidden) {
  const keeper = useMemo(() => fileDraftKeeper(scope), [scope])
  const owner = useId()
  const onHiddenRef = useRef(onHidden)
  onHiddenRef.current = onHidden

  const pathsRef = useRef('')
  useEffect(() => {
    keeper.note(unsaved)
    // With the records this editor's text supersedes, so the guest's end
    // screen offers those copies once, and every other kept copy too.
    reportUnsavedText(owner, Object.entries(unsaved).map(([path, draft]) => ({
      path, label: 'File', text: draft.content, writer: keeper.writer, adopted: keeper.adoptedKey(path),
    })))
    const paths = Object.keys(unsaved).filter(path => !unsaved[path].settling).sort().join('\n')
    if (paths !== pathsRef.current) {
      pathsRef.current = paths
      keeper.flush()
      return undefined
    }
    const timer = setTimeout(() => keeper.flush(), KEEP_TYPING_AFTER_MS)
    return () => clearTimeout(timer)
  }, [keeper, owner, unsaved])
  useEffect(() => () => reportUnsavedText(owner, []), [owner])

  // A closed project, or another file source, writes what it still holds.
  useEffect(() => {
    const onPageHide = () => keeper.flush()
    const onVisibility = () => {
      if (document.visibilityState !== 'hidden') return
      keeper.flush()
      onHiddenRef.current?.()
    }
    window.addEventListener('pagehide', onPageHide)
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      window.removeEventListener('pagehide', onPageHide)
      document.removeEventListener('visibilitychange', onVisibility)
      keeper.flush()
    }
  }, [keeper])

  const holding = Object.keys(unsaved).length > 0
  useEffect(() => {
    if (!holding) return undefined
    const onBeforeUnload = event => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => window.removeEventListener('beforeunload', onBeforeUnload)
  }, [holding])

  return keeper
}
