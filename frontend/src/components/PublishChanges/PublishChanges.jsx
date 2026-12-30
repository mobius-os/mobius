/* What a publication sends, for the owner to read before approving it: every changed file, and each file's patch on request, read from Git and drawn as plain text. */
import { memo, useEffect, useId, useMemo, useRef, useState } from 'react'
import { ChevronDown } from '@openai/apps-sdk-ui/components/Icon'
import { api } from '../../api/client.js'
import { changesTotals } from './LazyPublishChanges.jsx'

// A long list draws in steps, so a thousand files never freeze a phone.
const FIRST_ROWS = 20
const MORE_ROWS = 200
const STATUS_WORDS = { added: 'New file', deleted: 'Deleted', modified: 'Changed', type_changed: 'Changed type' }
// A path only earlier commits touch: the final version leaves it as it was, but the push sends those commits.
const EARLIER_WORDS = { removed_again: 'Added, then removed again', changed_back: 'Changed, then changed back' }
const CHANGED = 'owner_grant_changed'

export function sizeWords(bytes) {
  if (!Number.isFinite(bytes)) return 'size unknown'
  if (bytes < 1024) return `${bytes} ${bytes === 1 ? 'byte' : 'bytes'}`
  const kb = bytes / 1024
  return kb < 1024 ? `${kb.toFixed(kb < 10 ? 1 : 0)} KB` : `${(kb / 1024).toFixed(1)} MB`
}

/** One file's line under its path, in plain words. */
export function fileWords(file) {
  const status = STATUS_WORDS[file.status] || 'Changed'
  if (file.submodule) return `${status} · a link to another repository (submodule), shown by its version only`
  if (file.binary) return `${status} · not text (${sizeWords(file.size)}), so it can’t be shown`
  const counts = [file.added && `+${file.added.toLocaleString()}`, file.removed && `−${file.removed.toLocaleString()}`]
  return [status, counts.filter(Boolean).join(' ') || 'no lines changed'].join(' · ')
}

const lineClass = line => (line.startsWith('+') && !line.startsWith('+++') ? 'publish-changes__line--added'
  : line.startsWith('-') && !line.startsWith('---') ? 'publish-changes__line--removed'
    : line.startsWith('@@') ? 'publish-changes__line--hunk' : undefined)

// Each line a text node in its own span (never HTML), coloured by its sign.
function PatchText({ text }) {
  const lines = useMemo(() => text.split('\n'), [text])
  return lines.map((line, index) => (
    <span key={index} className={lineClass(line)}>{line}{index < lines.length - 1 ? '\n' : ''}</span>
  ))
}

/**
 * One file's patch, a page at a time. A failure says so and offers a retry;
 * a record that changed tells the host (`onChanged`), which shows it again.
 */
function PatchView({ id, source, file, onChanged, onClose }) {
  const [pages, setPages] = useState([])
  const [total, setTotal] = useState(1)
  const [state, setState] = useState({ status: 'loading' })
  const controller = useRef(null)
  const load = page => {
    controller.current?.abort()
    const abort = controller.current = new AbortController()
    setState({ status: 'loading' })
    api.ownerGrants.publishChanges({ ...source, path: file.path, page }, { signal: abort.signal }).then(read => {
      if (abort.signal.aborted) return
      setPages(shown => [...shown.slice(0, page - 1), read.patch ?? ''])
      setTotal(read.pages || 1)
      setState({ status: 'ready' })
    }, error => {
      if (abort.signal.aborted || error?.name === 'AbortError') return
      if (error?.code === CHANGED) {
        setState({ status: 'changed' })
        onChanged()
      } else {
        setState({ status: 'error', gone: error?.status === 404,
          message: error?.status ? error.message : 'Could not reach Möbius.' })
      }
    })
  }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { load(1); return () => controller.current?.abort() }, [])
  const next = pages.length + 1
  return (
    <div className="publish-changes__patch-box" id={id}>
      {pages.length > 0 && (
        // Long lines scroll sideways inside it; the page keeps its own up and down.
        <pre className="publish-changes__patch" tabIndex={0} aria-label={`Changes in ${file.path}`}>
          <PatchText text={pages.join('')} />
        </pre>
      )}
      {state.status === 'loading' && (
        <p className="publish-changes__note" role="status">
          {pages.length ? `Loading part ${next} of ${total}…` : 'Loading this file’s changes…'}
        </p>
      )}
      {state.status === 'changed' && (
        <p className="publish-changes__note publish-changes__note--warn" role="alert">This changed after you looked.</p>
      )}
      {state.status === 'error' && (
        <p className="publish-changes__note publish-changes__note--error" role="alert">
          {state.gone ? 'This file is no longer part of the changes.' : `Couldn’t load this file. ${state.message}`}
          {!state.gone && (
            <button type="button" className="publish-changes__link" onClick={() => load(next)}>Try again</button>
          )}
        </p>
      )}
      <div className="publish-changes__patch-foot">
        {state.status === 'ready' && next <= total && (
          <button type="button" className="publish-changes__link" onClick={() => load(next)}>
            Show more of this file (part {next} of {total})
          </button>
        )}
        <button type="button" className="publish-changes__link" onClick={onClose}>Close this file</button>
      </div>
    </div>
  )
}

function FileRow({ file, baseId, index, open, onToggle, source, onChanged }) {
  const toggle = useRef(null)
  const words = fileWords(file)
  const label = (
    <>
      <span className="publish-changes__path">{file.path}</span>
      <span className="publish-changes__meta">{words}</span>
    </>
  )
  // Not text: nothing to open, and the row says why.
  if (file.binary || file.submodule) return <li className="publish-changes__file"><div className="publish-changes__row">{label}</div></li>
  const patchId = `${baseId}-patch-${index}`
  return (
    <li className="publish-changes__file">
      <button type="button" ref={toggle} className="publish-changes__row publish-changes__row--open"
        aria-expanded={open} aria-controls={open ? patchId : undefined} onClick={() => onToggle(file.path)}>
        {label}
        <ChevronDown className="publish-changes__chevron" width={16} height={16} aria-hidden="true" />
      </button>
      {open && (
        <PatchView id={patchId} source={source} file={file} onChanged={onChanged}
          onClose={() => { onToggle(file.path); toggle.current?.focus() }} />
      )}
    </li>
  )
}

function EarlierPaths({ entries }) {
  return (
    <>
      <p className="publish-changes__note publish-changes__note--warn">
        Also sent in the history, though not in the final version:
      </p>
      <ul className="publish-changes__files publish-changes__files--earlier">
        {entries.map(entry => (
          <li key={entry.path} className="publish-changes__file">
            <div className="publish-changes__row">
              <span className="publish-changes__path">{entry.path}</span>
              <span className="publish-changes__meta">{EARLIER_WORDS[entry.status] || 'Changed, then undone'}</span>
            </div>
          </li>
        ))}
      </ul>
    </>
  )
}

/**
 * Props:
 *   source   — {app_id, record_id, approval_sha256}: what the owner's changes
 *              read opens, the record exactly as the sheet pins it
 *   changes  — {files, added, removed, list, earlier, earlier_list}, read
 *              with the sheet: `earlier_list` names the paths only earlier
 *              commits touch, which the push sends too
 *   onStatus — 'ready' or 'changed': the host offers its approval only while
 *              it is 'ready'
 */
function PublishChanges({ source, changes, onStatus }) {
  const baseId = useId()
  const [changed, setChanged] = useState(false)
  const [shown, setShown] = useState(FIRST_ROWS)
  const [openPaths, setOpenPaths] = useState(() => new Set())
  const statusRef = useRef(onStatus)
  statusRef.current = onStatus
  useEffect(() => { statusRef.current?.(changed ? 'changed' : 'ready') }, [changed])

  const files = changes.list
  const toggle = path => setOpenPaths(open => {
    const next = new Set(open)
    if (!next.delete(path)) next.add(path)
    return next
  })
  const left = files.length - shown
  return (
    <section className="publish-changes" aria-label="Changed files">
      {changesTotals(changes)}
      {changed && <p className="publish-changes__note publish-changes__note--warn" role="alert">This changed after you looked.</p>}
      {changes.earlier_list?.length > 0 && !changed && <EarlierPaths entries={changes.earlier_list} />}
      {files.length > 0 && !changed && (
        <>
          <ul className="publish-changes__files">
            {files.slice(0, shown).map((file, index) => (
              <FileRow key={file.path} file={file} baseId={baseId} index={index} open={openPaths.has(file.path)}
                onToggle={toggle} source={source} onChanged={() => setChanged(true)} />
            ))}
          </ul>
          {left > 0 && (
            <button type="button" className="publish-changes__link publish-changes__more"
              onClick={() => setShown(shown + MORE_ROWS)}>
              Show {Math.min(left, MORE_ROWS).toLocaleString()} more {left === 1 ? 'file' : 'files'}
              {left > MORE_ROWS ? ` (${left.toLocaleString()} not shown yet)` : ''}
            </button>
          )}
        </>
      )}
    </section>
  )
}

export default memo(PublishChanges)
