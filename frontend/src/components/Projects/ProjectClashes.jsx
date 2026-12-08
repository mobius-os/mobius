/* The one small note someone gets when the newer of two clashing edits
   replaced theirs. Only the person whose edit was replaced sees it: "Bring mine back" lands
   their version again, "OK" closes it, and an unanswered note fades. */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import Split from 'lucide-react/dist/esm/icons/split.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import { noteLine, noteTitle } from '../../lib/replacedEditNote.js'
import './ProjectClashes.css'

export default function ProjectClashes({ projectId }) {
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const query = useQuery({
    queryKey: ['projects', 'clashes', projectId],
    queryFn: async () => (await jsonOrThrow(await api.projects.clashes(projectId), 'Notes failed:')).notes || [],
    refetchInterval: 15_000,
    refetchOnWindowFocus: true,
  })
  const notes = Array.isArray(query.data) ? query.data : []
  if (!notes.length) return null

  async function answer(note, action) {
    if (busy) return
    setBusy(`${note.id}:${action}`); setError('')
    try {
      await jsonOrThrow(await api.projects.answerClash(projectId, note.id, action), 'That didn’t work:')
    } catch (cause) {
      setError(cause?.message || 'That didn’t work. Try again.')
    } finally {
      setBusy('')
      void query.refetch()
    }
  }

  return (
    <section className="project-clashes" aria-label="Replaced edits">
      {notes.map(note => (
        <article key={note.id} className="project-clashes__note" title={note.path}>
          <span className="project-clashes__icon" aria-hidden="true"><Split size={16} strokeWidth={1.8} /></span>
          <div className="project-clashes__copy">
            <strong>{noteTitle(note)}</strong>
            <small>{noteLine(note)}</small>
          </div>
          <div className="project-clashes__actions">
            <button type="button" disabled={!!busy} onClick={() => void answer(note, 'restore')}>
              {busy === `${note.id}:restore` ? 'Bringing back…' : 'Bring mine back'}
            </button>
            <button type="button" className="project-clashes__quiet" disabled={!!busy} onClick={() => void answer(note, 'dismiss')}>OK</button>
          </div>
        </article>
      ))}
      {error && <p className="projects-error" role="alert">{error}</p>}
    </section>
  )
}
