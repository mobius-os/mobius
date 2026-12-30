/* The project's linked notes on its Memory page, laid out as the Memory app
   (mobius-os/app-memory) lays out its own: a graph or a list over the
   whole page, and one note at a time beside it. The notes are ordinary project
   files (backend project_notes), so Edit is the page's own editor
   (`renderEditor`), which keeps unsaved text while the note is closed. */
import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQuery } from '@tanstack/react-query'
import DOMPurify from 'dompurify'
import { Marked } from 'marked'
import { ArrowLeft, Chat, ChevronDown, FileDocument, WebsiteNetwork, X } from '@openai/apps-sdk-ui/components/Icon'
import useDialogFocus from '../../../hooks/useDialogFocus.js'
import { useHistoryDismiss } from '../../../hooks/useHistoryDismiss.jsx'
import { knowledgeFileQuery } from '../../../lib/projectKnowledgeFile.js'
import { confirmDialog } from '../../../lib/confirmDialog.js'
import { scrollWideTables } from '../../FileView/fileDocument.js'
import '../../FileView/fileDocument.css'
import Button from '../../ui/Button.jsx'
import { useOverlayHost } from '../../ui/PaneHost.jsx'
import NotesGraph from './NotesGraph.jsx'
import { HUB_COLOR, NOTE_LINK, noteBody, noteDate, notesAround, notesModel, sortedNotes, withNoteLinks } from './notesModel.js'
import './ProjectNotes.css'

const MARKDOWN = new Marked({ gfm: true, breaks: false })
// Notes are text: nothing in one may load from, or send to, another site.
const TEXT_ONLY = {
  USE_PROFILES: { html: true },
  FORBID_TAGS: ['img', 'picture', 'source', 'video', 'audio', 'iframe', 'object', 'embed', 'form', 'input', 'button', 'style'],
  FORBID_ATTR: ['style', 'id', 'class'],
  RETURN_DOM: true,
}
const VIEWS = [['graph', 'Graph'], ['list', 'List']]
const COLUMNS = [['title', 'Note'], [null, 'Type'], ['links', 'Links'], ['updated', 'Updated']]
const DEPTHS = [1, 2, 3, 4]

const count = (number, noun) => `${number} ${noun}${number === 1 ? '' : 's'}`

function Dot({ color }) {
  return <span className="notes__dot" style={color ? { background: color } : undefined} aria-hidden="true" />
}

function Legend({ topics, onLight, onOpen }) {
  const [open, setOpen] = useState(false)
  return (
    <div className={`notes-legend${open ? ' is-open' : ''}`}>
      <button type="button" className="notes-legend__toggle" aria-expanded={open} aria-controls="notes-legend-body" onClick={() => setOpen(value => !value)}>
        <span>Map colors</span>
        <span className="notes-legend__count">{topics.length + 1}</span>
        <ChevronDown aria-hidden="true" />
      </button>
      <div id="notes-legend-body" className="notes-legend__body" hidden={!open}>
        <p className="notes-legend__row"><Dot color={HUB_COLOR} />Overview</p>
        {topics.map(topic => (
          <button key={topic.id} type="button" className="notes-legend__row" onMouseEnter={() => onLight(topic.id)} onMouseLeave={() => onLight(null)} onClick={() => onOpen(topic.id)}>
            <Dot color={topic.color} /><span>{topic.title}</span>
          </button>
        ))}
      </div>
    </div>
  )
}

function Graph({ model, selectedId, onOpen }) {
  const [lit, setLit] = useState(null)
  // The hint teaches the graph once; the first touch retires it.
  const [touched, setTouched] = useState(false)
  const touch = () => setTouched(true)
  return (
    <div className="notes__fill" onPointerDownCapture={touch} onWheelCapture={touch}>
      <NotesGraph graph={model.graph} litId={lit} selectedId={selectedId} onOpen={onOpen} />
      <p className={`notes-graph__hint${touched ? ' is-dismissed' : ''}`} aria-hidden={touched || undefined}>
        <span className="notes-graph__hint-mouse">Drag to pan · scroll to zoom · drag a note to move it</span>
        <span className="notes-graph__hint-touch">Drag to pan · pinch to zoom · tap a note</span>
      </p>
      {model.topics.length > 0 && <Legend topics={model.topics} onLight={setLit} onOpen={onOpen} />}
    </div>
  )
}

function List({ model, isUnsaved, onOpen }) {
  const [[column, descending], setOrder] = useState(['links', true])
  const rows = useMemo(() => sortedNotes(model, column, descending), [model, column, descending])
  return (
    <div className="notes__fill notes-list">
      <table>
        <thead><tr>
          {COLUMNS.map(([id, label]) => {
            const active = id === column
            return (
              <th key={label} scope="col" className={`notes-list__${label.toLowerCase()}`} aria-sort={!id ? undefined : active ? (descending ? 'descending' : 'ascending') : 'none'}>
                {id ? <button type="button" onClick={() => setOrder(active ? [id, !descending] : [id, id !== 'title'])}>{label}{active && <span aria-hidden="true">{descending ? '↓' : '↑'}</span>}</button> : label}
              </th>
            )
          })}
        </tr></thead>
        <tbody>
          {rows.map(note => (
            <tr key={note.id} onClick={() => onOpen(note.id)}>
              <td className="notes-list__note">
                <button type="button" onClick={event => { event.stopPropagation(); onOpen(note.id) }}><Dot color={note.color} /><span>{note.title}</span></button>
                {isUnsaved(note.path) && <span className="notes__unsaved">Unsaved changes</span>}
              </td>
              <td className="notes-list__type"><span className={note.type === 'note' ? undefined : 'is-hub'}>{note.type === 'note' ? 'note' : 'hub'}</span></td>
              <td className="notes-list__links">{model.linkCount(note.id)}</td>
              <td className="notes-list__updated">{note.updated ? noteDate(note.updated) : '—'}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

/** Saved facts behind one line that says what became of them. */
function Facts({ facts, onRemove = null, children }) {
  return (
    <details>
      <summary><ChevronDown aria-hidden="true" /><span role="status">{children}</span></summary>
      <ul>{facts.map(fact => (
        <li key={fact.id}>
          <div>{fact.text}{fact.why && <p>{fact.why}</p>}</div>
          {onRemove && <button type="button" aria-label="Remove this fact" title="Remove this fact" onClick={() => onRemove(fact)}><X aria-hidden="true" /></button>}
        </li>
      ))}</ul>
    </details>
  )
}

/** Facts agents saved that are not notes yet: they are filed overnight, or
 *  when the owner asks. Until then, whoever may edit the notes can take one
 *  back. */
function Waiting({ facts, filing, failed, onFile, onRemove }) {
  const [asking, setAsking] = useState(false)
  const [error, setError] = useState('')
  const busy = filing || asking
  const several = facts.length !== 1
  async function file() {
    setAsking(true); setError('')
    try { await onFile() } catch (cause) { setError(cause.message) } finally { setAsking(false) }
  }
  async function remove(fact) {
    if (!await confirmDialog({ title: 'Remove this fact?', message: 'It won’t become a note, and agents no longer see it.', confirmLabel: 'Remove', tone: 'danger' })) return
    setError('')
    try { await onRemove(fact) } catch (cause) { setError(cause.message) }
  }
  return (
    <div className="notes-waiting">
      <Facts facts={facts} onRemove={onRemove && !busy ? remove : null}>
        {busy ? `Turning ${count(facts.length, 'new fact')} into notes…`
          : `${count(facts.length, 'new fact')} ${several ? 'become notes' : 'becomes a note'} tonight`}
      </Facts>
      {onFile && !busy && <Button variant="outline" onClick={file}>Do it now</Button>}
      {!busy && (error || failed) && <p role={error ? 'alert' : undefined}>{error || 'The last try didn’t work. Agents can still see these facts, and Möbius tries again tonight.'}</p>}
    </div>
  )
}

function Empty({ onOpen }) {
  return (
    <div className="notes__fill notes-empty">
      <svg width="132" height="96" viewBox="0 0 132 96" fill="none" aria-hidden="true">
        <path d="M66 48 30 26M66 48l38-18M66 48 42 74M66 48l30 22" stroke="var(--border)" strokeWidth="1.2" />
        <path d="m30 26 12 48" stroke="var(--border)" strokeWidth=".8" strokeDasharray="2 3" />
        <path d="M30 22.5a3.5 3.5 0 1 0 0 7 3.5 3.5 0 0 0 0-7ZM104 27a3 3 0 1 0 0 6 3 3 0 0 0 0-6ZM42 71a3 3 0 1 0 0 6 3 3 0 0 0 0-6ZM96 67.4a2.6 2.6 0 1 0 0 5.2 2.6 2.6 0 0 0 0-5.2Z" fill="var(--muted)" />
        <circle cx="66" cy="48" r="7" fill="var(--accent)" />
        <circle cx="66" cy="48" r="11" stroke="var(--accent)" opacity=".35" />
      </svg>
      <h2>No linked notes yet</h2>
      <p>Agents save what matters as you work here: what you decided and why, and what worked. Each night it becomes notes. Until then, this project’s memory is one overview.</p>
      <Button variant="outline" onClick={onOpen}>Open the overview</Button>
    </div>
  )
}

function NoteText({ projectId, note, model, onOpen }) {
  const file = useQuery(knowledgeFileQuery(projectId, note.path))
  const text = file.data?.content
  const html = useMemo(() => {
    const body = noteBody(text ?? '', note.title)
    if (!body || body === note.description) return ''
    const page = DOMPurify.sanitize(MARKDOWN.parse(withNoteLinks(body, model)), TEXT_ONLY)
    scrollWideTables(page)
    return page.innerHTML
  }, [text, note.title, note.description, model])
  if (text == null) {
    return file.isError
      ? <div role="alert"><p className="projects-error">{file.error.message}</p><Button variant="outline" onClick={() => void file.refetch()}>Try again</Button></div>
      : <p className="notes__muted" role="status">Loading…</p>
  }
  const follow = event => {
    const link = event.target.closest('a[href]')
    if (!link) return
    const href = link.getAttribute('href')
    if (href.startsWith(NOTE_LINK)) {
      event.preventDefault()
      onOpen(decodeURIComponent(href.slice(NOTE_LINK.length)))
    } else {
      // Another site opens beside Möbius, never in its place.
      link.target = '_blank'
      link.rel = 'noopener noreferrer'
    }
  }
  if (!html) return note.description && note.type !== 'overview' ? null : <p className="notes__muted">Nothing here yet.</p>
  return <div className="file-document" onClick={follow} dangerouslySetInnerHTML={{ __html: html }} />
}

function NoteReader({ projectId, note, model, before, onBack, onOpen, onClose, canEdit, isUnsaved, renderEditor, onDiscuss }) {
  const layerRef = useRef(null)
  const closeRef = useRef(null)
  const scrollRef = useRef(null)
  const overlay = useOverlayHost()
  const unsaved = isUnsaved(note.path)
  const [view, setView] = useState('text')
  const [depth, setDepth] = useState(1)
  // Unsaved text opens where it can be saved or discarded.
  const [editing, setEditing] = useState(unsaved)
  const around = useMemo(() => notesAround(model, note.id, depth), [model, note.id, depth])
  useDialogFocus({ containerRef: layerRef, initialFocusRef: closeRef, onClose, shouldCloseOnEscape: () => !unsaved, ...overlay.focus })
  useEffect(() => { scrollRef.current?.scrollTo(0, 0) }, [editing])
  if (!overlay.host) return null
  const hub = note.type !== 'note'
  return createPortal(
    <div ref={layerRef} className={`note-reader ${overlay.layerClass}`} onPointerDown={event => { if (event.target === event.currentTarget) onClose() }}>
      <section className="note-reader__panel" role="dialog" aria-modal="true" aria-label={note.title}>
        <header className="note-reader__head">
          <button type="button" className="note-reader__icon" aria-label={before ? `Back to ${before.title}` : 'No previous note'} disabled={!before} onClick={onBack}><ArrowLeft aria-hidden="true" /></button>
          <div className="note-reader__title">
            <h2>{note.title}</h2>
            <p><span>{hub ? 'Hub' : 'Note'}</span><span>{count(model.linkCount(note.id), 'link')}</span>{note.updated && <span>{noteDate(note.updated)}</span>}</p>
          </div>
          <div className="notes__toggle" role="group" aria-label="Show">
            <button type="button" aria-label="Note text" title="Note text" aria-pressed={view === 'text'} onClick={() => setView('text')}><FileDocument aria-hidden="true" /></button>
            <button type="button" aria-label="Linked notes" title="Linked notes" aria-pressed={view === 'graph'} onClick={() => setView('graph')}><WebsiteNetwork aria-hidden="true" /></button>
          </div>
          <button ref={closeRef} type="button" className="note-reader__icon" aria-label="Close note" onClick={onClose}><X aria-hidden="true" /></button>
        </header>
        {view === 'graph' ? <>
          <div className="note-reader__around">
            <span>{count(around.nodes.length, 'note')} · {count(around.links.length, 'link')}</span>
            <div className="notes__toggle" role="group" aria-label="How many links away">
              {DEPTHS.map(steps => <button key={steps} type="button" aria-pressed={depth === steps} title={`Up to ${count(steps, 'link')} away`} onClick={() => setDepth(steps)}>{steps}</button>)}
            </div>
          </div>
          <div className="note-reader__graph"><NotesGraph graph={around} local selectedId={note.id} onOpen={id => { if (id !== note.id) onOpen(id) }} /></div>
        </> : (
          <div ref={scrollRef} className="note-reader__scroll">
            {editing ? renderEditor(note) : <>
              {note.type !== 'overview' && note.description && <div className="note-reader__summary"><h3>Summary</h3><p>{note.description}</p></div>}
              <NoteText projectId={projectId} note={note} model={model} onOpen={onOpen} />
            </>}
          </div>
        )}
        {(canEdit || onDiscuss) && <footer className="note-reader__foot">
          {editing ? view === 'text' && <Button variant="outline" onClick={() => setEditing(false)}>{unsaved ? 'Back to reading' : 'Done'}</Button>
            : canEdit && <Button variant="outline" onClick={() => { setView('text'); setEditing(true) }}>{unsaved ? 'Continue editing' : 'Edit'}</Button>}
          {onDiscuss && <Button onClick={() => { onClose(); onDiscuss(note) }}><Chat aria-hidden="true" />Discuss in a new chat</Button>}
        </footer>}
      </section>
    </div>,
    overlay.host,
  )
}

/** `data` is the project's graph of notes; `shown` is whether the page is in
 *  view (a note never covers another tab); `draftPaths` are the notes holding
 *  unsaved text; `onFileFacts` files new facts now and `onRemoveFact` takes
 *  one back; `actionsNode` is the page header's place for the choice of
 *  view. */
export default function ProjectNotes({ projectId, data, shown = true, draftPaths, canEdit = false, onFileFacts = null, onRemoveFact = null, renderEditor, onDiscuss = null, actionsNode }) {
  const [view, setView] = useState('graph')
  // The open note, last, after the ones whose links led to it.
  const [trail, setTrail] = useState([])
  const { open: holdBack, close } = useHistoryDismiss(() => setTrail([]))
  const model = useMemo(() => notesModel(data, draftPaths), [data, draftPaths])
  const isUnsaved = path => draftPaths.includes(path)
  const openNote = id => { holdBack(); setTrail(ids => [...ids, id]) }
  const openId = trail.at(-1)
  const note = openId == null ? null : model.byId.get(openId)
  const lost = openId != null && !note
  useEffect(() => { if (lost) close() }, [lost, close])

  return <>
    {actionsNode && createPortal(<div className="knowledge__actions">
      <span className="knowledge__status">{count(model.nodes.length, 'note')} · {count(model.edges.length, 'link')}</span>
      <div className="notes__toggle" role="group" aria-label="View">
        {VIEWS.map(([id, label]) => <button key={id} type="button" aria-pressed={view === id} onClick={() => setView(id)}>{label}</button>)}
      </div>
    </div>, actionsNode)}
    <div className="notes">
      {data.truncated && <p className="notes__muted">There are more notes than this page can show. The rest are in Files.</p>}
      {data.waiting?.length > 0 && <Waiting facts={data.waiting} filing={data.filing} failed={data.filing_failed} onFile={onFileFacts} onRemove={onRemoveFact} />}
      {/* Without a new fact, what failed is the look through the chats. */}
      {data.filing_failed && !data.filing && !data.waiting?.length && <div className="notes-waiting"><p>Möbius couldn’t look through this project’s chats for new notes last time. It tries again tonight.</p></div>}
      {data.left_out?.length > 0 && <div className="notes-waiting">
        <Facts facts={data.left_out}>{count(data.left_out.length, 'saved fact')} recently left out of the notes</Facts>
      </div>}
      <div className="notes__view">
        {view === 'list' ? <List model={model} isUnsaved={isUnsaved} onOpen={openNote} />
          : model.nodes.length > 1 ? <Graph model={model} selectedId={openId ?? null} onOpen={openNote} />
            : <Empty onOpen={() => openNote(model.nodes[0].id)} />}
      </div>
    </div>
    {shown && note && (
      <NoteReader
        key={note.id}
        projectId={projectId}
        note={note}
        model={model}
        before={model.byId.get(trail.at(-2))}
        onBack={() => setTrail(ids => ids.slice(0, -1))}
        onOpen={openNote}
        onClose={close}
        canEdit={canEdit}
        isUnsaved={isUnsaved}
        renderEditor={renderEditor}
        onDiscuss={onDiscuss}
      />
    )}
  </>
}
