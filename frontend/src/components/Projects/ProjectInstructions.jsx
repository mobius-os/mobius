/* A project's instructions, the Instructions section of its settings. The
   instructions are an ordinary project file, so edits use the file endpoints
   (revision checks, a record of who changed what, live updates), and
   everyone on the project edits them alike. The owner's review of an
   imported repository is the only knowledge-specific call. Memory and skills
   are ordinary project files too, edited below the instructions the same
   way; reference files have no screen of their own. */
import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import ShieldAlert from 'lucide-react/dist/esm/icons/shield-alert.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import { writeProjectFile } from '../../api/projectFiles.js'
import './ProjectInstructions.css'

// How long a 'Saved' note stays (ProjectSettings uses the same).
const SAVED_NOTE_MS = 2500

export const KNOWLEDGE_COPY = 'What every agent in this project knows and follows, yours and collaborators’ alike: its instructions, its memory and its skills.'

const knowledgeKey = projectId => ['projects', 'knowledge', String(projectId)]

async function readText(projectId, path) {
  const response = await api.projects.readFile(projectId, path)
  if (response.status === 404) return { content: '', revision: null }
  const body = await jsonOrThrow(response, 'Could not open the file')
  return { content: body?.content ?? '', revision: body?.revision ?? null }
}

// One Markdown file, edited in place with a revision check so two people
// saving at once never overwrite each other silently.
// `name` is how the settings window's discard question refers to it, and
// onDirtyChange(path, name | null) tells the window while text is unsaved.
function FileEditor({ projectId, path, placeholder, onSaved, label, name = label, onDirtyChange = null, rows = 12 }) {
  const fileQuery = useQuery({
    queryKey: ['projects', 'knowledge-file', String(projectId), path],
    queryFn: () => readText(projectId, path),
    staleTime: 5_000,
  })
  const [draft, setDraft] = useState(null)
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)
  const loaded = fileQuery.data
  const value = draft ?? loaded?.content ?? ''
  const dirty = draft != null && draft !== (loaded?.content ?? '')
  useEffect(() => { setDraft(null); setStatus('') }, [path])
  useEffect(() => {
    onDirtyChange?.(path, dirty ? name : null)
    return () => onDirtyChange?.(path, null)
  }, [onDirtyChange, path, name, dirty])
  // 'Saved' clears by itself after a few seconds; errors stay until the next edit.
  useEffect(() => {
    if (status !== 'Saved') return undefined
    const timer = window.setTimeout(() => setStatus(current => (current === 'Saved' ? '' : current)), SAVED_NOTE_MS)
    return () => window.clearTimeout(timer)
  }, [status])

  async function save() {
    if (!dirty || busy) return
    setBusy(true); setStatus('')
    try {
      const saved = await jsonOrThrow(await writeProjectFile(projectId, path, draft, loaded?.revision ?? null), 'Save failed')
      await fileQuery.refetch()
      setDraft(null)
      setStatus('Saved')
      await onSaved?.(saved)
    } catch (error) {
      setStatus(error.status === 409 || error.status === 412
        ? 'Someone else changed this meanwhile. Copy your text, reload, and apply it again.'
        : error.message)
    } finally {
      setBusy(false)
    }
  }

  if (fileQuery.isLoading) return <p className="knowledge__muted" role="status">Loading…</p>
  if (fileQuery.isError) return <p className="projects-error" role="alert">{fileQuery.error.message}</p>
  return (
    <div className="knowledge__editor">
      <textarea
        aria-label={label}
        value={value}
        rows={rows}
        spellCheck
        placeholder={placeholder}
        onChange={event => { setDraft(event.target.value); setStatus('') }}
        onKeyDown={event => { if ((event.metaKey || event.ctrlKey) && event.key === 's') { event.preventDefault(); void save() } }}
      />
      <div className="knowledge__actions">
        <button type="button" className="knowledge__primary" disabled={!dirty || busy} onClick={() => void save()}>{busy ? 'Saving…' : 'Save'}</button>
        {dirty && <button type="button" disabled={busy} onClick={() => { setDraft(null); setStatus('') }}>Discard</button>}
        <span className="knowledge__status" role="status">{status || (dirty ? 'Unsaved changes' : '')}</span>
      </div>
    </div>
  )
}

const SKILL_TEMPLATE = name => `---\nname: ${name}\ndescription: When agents should use this skill, in one sentence.\n---\n\n# ${name}\n\nThe steps an agent follows.\n`

// The project's skills: each is a SKILL.md in its own folder that agents read
// when its description fits their task. Opening one edits it in place.
function SkillsSection({ projectId, knowledge, onChanged, onDirtyChange }) {
  const [open, setOpen] = useState(null)
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const skills = knowledge.skills || []
  const slug = name.trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '')

  async function create(event) {
    event.preventDefault()
    if (!slug || busy) return
    const path = `${knowledge.paths.skills}/${slug}/SKILL.md`
    setBusy(true); setError('')
    try {
      await jsonOrThrow(await writeProjectFile(projectId, path, SKILL_TEMPLATE(slug), null), 'Could not create the skill')
      setName('')
      setOpen(path)
      onChanged()
    } catch (err) { setError(err.status === 409 || err.status === 412 ? 'A skill with that name already exists.' : err.message) } finally { setBusy(false) }
  }

  return (
    <div className="knowledge__section">
      {skills.length === 0 && <p className="knowledge__muted">No skills yet. Agents in this project use a skill when its description fits their task.</p>}
      <ul className="knowledge__skills">
        {skills.map(skill => (
          <li key={skill.path}>
            <button type="button" className="knowledge__skill" aria-expanded={open === skill.path} onClick={() => setOpen(open === skill.path ? null : skill.path)}>
              <strong>{skill.name}</strong>
              <small>{skill.description}</small>
            </button>
            {open === skill.path && (
              <FileEditor key={skill.path} projectId={projectId} path={skill.path} label={`Skill ${skill.name}`} name={`the ${skill.name} skill`} rows={14} onSaved={onChanged} onDirtyChange={onDirtyChange} />
            )}
          </li>
        ))}
      </ul>
      <form className="knowledge__actions" onSubmit={create}>
        <input className="knowledge__name" aria-label="New skill name" placeholder="New skill name" value={name} maxLength={64} autoComplete="off" enterKeyHint="done" onChange={event => { setName(event.target.value); setError('') }} />
        <button type="submit" disabled={!slug || busy}>{busy ? 'Adding…' : 'Add skill'}</button>
      </form>
      {error && <p className="projects-error" role="alert">{error}</p>}
    </div>
  )
}

export default function ProjectInstructions({ project, isOwner = true, onDirtyChange = null }) {
  const projectId = project.id
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: knowledgeKey(projectId),
    queryFn: async ({ signal }) => jsonOrThrow(await api.projects.knowledge(projectId, { signal }), 'Instructions failed'),
    refetchInterval: 20_000,
  })
  const knowledge = query.data
  // Turning on an imported repository's knowledge changes what the editors show, so they reload too.
  const setKnowledge = value => {
    queryClient.setQueryData(knowledgeKey(projectId), value)
    void queryClient.invalidateQueries({ queryKey: ['projects', 'knowledge-file', String(projectId)] })
  }
  const [reviewBusy, setReviewBusy] = useState(false)

  if (query.isLoading) return <p className="knowledge__muted" role="status">Loading…</p>
  if (query.isError) return <div role="alert"><p className="projects-error">{query.error.message}</p><button type="button" onClick={() => query.refetch()}>Try again</button></div>
  return (
    <div className="knowledge knowledge__body">
      {knowledge.review_pending && (
        <div className="knowledge__review" role="status">
          <ShieldAlert size={18} aria-hidden="true" />
          <span>
            <strong>This project came from GitHub with its own instructions, memory or skills.</strong>
            <small>{isOwner
              ? 'Agents don’t use them until you turn them on, because someone else wrote them. You can read them in Files first.'
              : 'Agents don’t use them until the project owner turns them on.'}</small>
          </span>
          {isOwner && <button type="button" className="knowledge__primary" disabled={reviewBusy} onClick={async () => {
            setReviewBusy(true)
            try { setKnowledge(await jsonOrThrow(await api.projects.reviewKnowledge(projectId), 'Could not turn them on')) } finally { setReviewBusy(false) }
          }}>Use them</button>}
        </div>
      )}
      <h3 className="knowledge__heading knowledge__heading--first">Instructions</h3>
      <p className="knowledge__muted">What this project is and how to work on it. Agents always follow these.</p>
      <FileEditor
        key={knowledge.paths.instructions}
        projectId={projectId}
        path={knowledge.paths.instructions}
        label="Instructions"
        placeholder={'What is this project, and how should agents work on it?\n\nFor example:\n- This is a pixel-art platformer for phones.\n- Keep levels short; test every change on a narrow screen.\n- Ask before changing the save format.'}
        onSaved={() => query.refetch()}
        onDirtyChange={onDirtyChange}
      />
      <h3 className="knowledge__heading">Memory</h3>
      <p className="knowledge__muted">The project's shared notes: decisions, lessons, what was tried. Agents read its opening lines every time and add to it as they work.</p>
      <FileEditor
        key={knowledge.paths.memory}
        projectId={projectId}
        path={knowledge.paths.memory}
        label="Memory"
        rows={10}
        placeholder={'# Notes\n\n- What we decided, and why.\n- What worked, what did not.'}
        onSaved={() => query.refetch()}
        onDirtyChange={onDirtyChange}
      />
      <h3 className="knowledge__heading">Skills</h3>
      <SkillsSection projectId={projectId} knowledge={knowledge} onChanged={() => void query.refetch()} onDirtyChange={onDirtyChange} />
    </div>
  )
}
