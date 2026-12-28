/* The one small note someone gets when the newer of two clashing edits
   replaced theirs. Only the person whose edit was replaced sees it: "Bring
   mine back" lands their version again, "Keep theirs" closes it, and an
   unanswered note fades. Several notes are answered one after another, so
   they never fill a phone's screen. */
import { useLayoutEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, jsonOrThrow } from '../../api/client.js'
import { noteLine, notePlaces, noteTitle } from '../../lib/replacedEditNote.js'
import Button from '../ui/Button.jsx'
import Notice from '../ui/Notice.jsx'
import { knowledgeQuery } from './ProjectInstructions.jsx'
import './ProjectClashes.css'

// What was replaced: the first place, cut to a few lines, and the rest on
// request. The answers stay in view below, so a long text scrolls on its own.
function ReplacedText({ places, cut }) {
  const [open, setOpen] = useState(false)
  const [clipped, setClipped] = useState(false)
  const listRef = useRef(null)
  useLayoutEffect(() => {
    if (open) return undefined
    const measure = () => setClipped([...listRef.current.querySelectorAll('dd')].some(text => text.scrollHeight > text.clientHeight + 1))
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(listRef.current)
    return () => observer.disconnect()
  }, [open])
  return (
    <div className="project-clashes__text" data-open={open || undefined}>
      <div ref={listRef} className="project-clashes__places" tabIndex={open ? 0 : undefined} role={open ? 'group' : undefined} aria-label={open ? 'Everything that was replaced' : undefined}>
        {(open ? places : places.slice(0, 1)).map((lines, index) => (
          <dl key={index}>
            {lines.map(([label, text]) => <div key={label}><dt>{label}</dt><dd>{text}</dd></div>)}
          </dl>
        ))}
        {open && cut && <p className="project-clashes__quiet">This is only the first part of what was replaced.</p>}
      </div>
      {(open || clipped || places.length > 1 || cut) && (
        <Button size="sm" variant="ghost" className="project-clashes__toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? 'Show less' : 'Show all'}
        </Button>
      )}
    </div>
  )
}

export default function ProjectClashes({ projectId }) {
  const [busy, setBusy] = useState('')
  // A failed answer, and which note it was for: { id, message }.
  const [failed, setFailed] = useState(null)
  const query = useQuery({
    queryKey: ['projects', 'clashes', projectId],
    queryFn: async () => (await jsonOrThrow(await api.projects.clashes(projectId), 'Notes failed:')).notes || [],
    refetchInterval: 15_000,
    refetchOnWindowFocus: true,
  })
  const notes = Array.isArray(query.data) ? query.data : []
  const [note] = notes
  // What the project's instructions, memory and skills are called.
  const { data: knowledge } = useQuery({ ...knowledgeQuery(projectId), enabled: !!note })
  if (!note) return null
  const places = notePlaces(note)

  async function answer(action) {
    if (busy) return
    setBusy(action); setFailed(null)
    try {
      await jsonOrThrow(await api.projects.answerClash(projectId, note.id, action), 'That didn’t work:')
    } catch (cause) {
      setFailed({ id: note.id, message: cause?.message || 'That didn’t work. Try again.' })
    } finally {
      setBusy('')
      void query.refetch()
    }
  }

  return (
    <section className="project-clashes" aria-label="Replaced edits">
      <Notice
        title={noteTitle(note, knowledge)}
        aside={notes.length > 1 && <span className="project-clashes__quiet project-clashes__count">1 of {notes.length}</span>}
      >
        <p className="project-clashes__quiet">{noteLine(note)}</p>
        {places.length > 0 && <ReplacedText key={note.id} places={places} cut={note.text.cut} />}
        <div className="project-clashes__actions">
          <Button size="sm" disabled={!!busy} onClick={() => void answer('restore')}>{busy === 'restore' ? 'Bringing back…' : 'Bring mine back'}</Button>
          <Button size="sm" variant="outline" disabled={!!busy} onClick={() => void answer('dismiss')}>Keep theirs</Button>
        </div>
        {failed?.id === note.id && <p className="projects-error" role="alert">{failed.message}</p>}
      </Notice>
    </section>
  )
}
