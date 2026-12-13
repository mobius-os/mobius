/* A project's instructions, the Instructions section of its settings. The
   instructions are an ordinary project file, so edits use the file endpoints
   (revision checks, a record of who changed what, live updates), and
   everyone on the project who may write files edits them alike; a viewer
   reads them (`readOnly`). The owner's review of an
   imported repository is the only knowledge-specific call. Memory and skills
   are ordinary project files too, edited below the instructions the same
   way; reference files have no screen of their own. */
import { useCallback, useEffect, useRef, useState } from 'react'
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

// A draft is the text being typed and the file as it stood when typing began
// ({ text, revision, base }). The save sends that revision, so a collaborator's
// newer save is reported as a conflict instead of being overwritten, and a
// refetch while typing never moves it.
export function editDraft(draft, text, loaded) {
  // While a save is in flight (`pending`) every edit is kept, even one back to
  // the old text: the save may commit something else, and draftAfterSave
  // compares against what it committed.
  if (draft?.pending) return { ...draft, text }
  const revision = loaded?.revision ?? null
  const content = loaded?.content ?? ''
  // Typing back to the file as it is now leaves nothing to save.
  if (text === content && (draft == null || draft.revision === revision)) return null
  return draft ? { ...draft, text } : { text, revision, base: content }
}

// The draft while its save is in flight, and again once that save failed.
export function draftSaving(draft, saving) {
  if (draft == null) return draft
  const { pending: _pending, ...rest } = draft
  return saving ? { ...rest, pending: true } : rest
}

// Unsaved: different from the file it was typed on, or sent but not yet
// confirmed. A save in flight can still be refused (a collaborator saved
// first), so until it succeeds the draft is the only copy: the settings
// window's leave question uses this same answer.
export function draftIsDirty(draft) {
  if (draft == null) return false
  return draft.pending === true || draft.text !== draft.base
}

// After `sent` was saved as `revision`: nothing is left when the text is still
// what was sent; typing that came meanwhile stays unsaved, now on top of the
// saved text, even when it went back to the text from before the save.
export function draftAfterSave(draft, sent, revision) {
  if (draft == null || draft.text === sent.text) return null
  const kept = draftSaving(draft, false)
  if (kept.revision !== sent.revision) return kept
  return { ...kept, revision, base: sent.text }
}

// One Markdown file, edited in place with a revision check so two people
// saving at once never overwrite each other silently.
// `name` is how the settings window's discard question refers to it, and
// onDirtyChange(path, name | null) tells the window while text is unsaved.
// A parent that keeps the draft while the editor is closed (skills) passes
// `draft` and `onDraft(update)` and reports unsaved text itself. `readOnly`
// shows the file to someone whose role cannot save it.
export function FileEditor({ projectId, path, placeholder, onSaved, label, name = label, onDirtyChange = null, rows = 12, draft: keptDraft = null, onDraft = null, readOnly = false }) {
  const fileQuery = useQuery({
    queryKey: ['projects', 'knowledge-file', String(projectId), path],
    queryFn: () => readText(projectId, path),
    staleTime: 5_000,
  })
  const [ownDraft, setOwnDraft] = useState(null)
  const draft = onDraft ? keptDraft : ownDraft
  const setDraft = onDraft || setOwnDraft
  // The draft as last drawn, for deciding what a finished save leaves.
  const draftRef = useRef(draft)
  draftRef.current = draft
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)
  // A save is in flight when this editor sent one, or when the kept draft is
  // still pending from an editor that closed (a skill collapsed mid-save):
  // either way no second save goes out until that one settles.
  const saving = busy || draft?.pending === true
  const loaded = fileQuery.data
  const value = readOnly ? (loaded?.content ?? '') : (draft?.text ?? loaded?.content ?? '')
  const dirty = !readOnly && draftIsDirty(draft)
  // A collaborator saved since this draft began: saving it will say so.
  const behind = dirty && loaded != null && loaded.revision !== draft.revision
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
    if (!dirty || saving) return
    const sent = draftSaving(draft, false)
    setBusy(true); setStatus('')
    setDraft(current => draftSaving(current, true))
    try {
      const saved = await jsonOrThrow(await writeProjectFile(projectId, path, sent.text, sent.revision), 'Save failed')
      const fresh = await fileQuery.refetch()
      const revision = saved?.revision ?? fresh?.data?.revision ?? null
      const left = draftAfterSave(draftRef.current, sent, revision)
      setDraft(current => draftAfterSave(current, sent, revision))
      setStatus(left ? '' : 'Saved')
      await onSaved?.(saved)
    } catch (error) {
      setDraft(current => draftSaving(current, false))
      setStatus(error.status === 409 || error.status === 412
        ? 'Someone else changed this meanwhile. Copy your text, reload, and apply it again.'
        : error.message)
    } finally {
      setBusy(false)
    }
  }

  // Only a file that never loaded blocks the editor: a failed refresh keeps
  // the text box, and with it any draft, and says so beside it.
  if (loaded == null) {
    if (fileQuery.isError) return <div role="alert"><p className="projects-error">{fileQuery.error.message}</p><button type="button" onClick={() => void fileQuery.refetch()}>Try again</button></div>
    return <p className="knowledge__muted" role="status">Loading…</p>
  }
  const refreshFailed = fileQuery.isError
  return (
    <div className="knowledge__editor">
      {refreshFailed && (
        <div className="knowledge__refresh-error" role="alert">
          <p className="projects-error">Couldn’t refresh this file: {fileQuery.error.message}</p>
          <button type="button" onClick={() => void fileQuery.refetch()}>Try again</button>
        </div>
      )}
      <textarea
        aria-label={label}
        value={value}
        rows={rows}
        spellCheck={!readOnly}
        readOnly={readOnly}
        placeholder={readOnly ? 'Nothing here yet.' : placeholder}
        onChange={event => { if (readOnly) return; const text = event.target.value; setDraft(current => editDraft(current, text, loaded)); setStatus('') }}
        onKeyDown={event => { if (!readOnly && (event.metaKey || event.ctrlKey) && event.key === 's') { event.preventDefault(); void save() } }}
      />
      {!readOnly && (
        <div className="knowledge__actions">
          <button type="button" className="knowledge__primary" disabled={!dirty || saving} onClick={() => void save()}>{saving ? 'Saving…' : 'Save'}</button>
          {draft != null && <button type="button" disabled={saving} onClick={() => { setDraft(null); setStatus('') }}>Discard</button>}
          <span className="knowledge__status" role="status">{status || (saving ? '' : behind ? 'Unsaved changes. Someone else saved this since you started.' : dirty ? 'Unsaved changes' : '')}</span>
        </div>
      )}
    </div>
  )
}

// Every Knowledge draft lives here, keyed by the file it was typed for, until
// it is saved or discarded: an editor that closes, or a file that stops being
// the one shown (another instructions file takes over, a skill leaves the
// list), never takes a draft with it. The settings window's leave question
// is told about every unsaved draft from this one place.
export function useKeptDrafts(onDirtyChange, labelFor) {
  const [drafts, setDrafts] = useState({})
  const unsaved = JSON.stringify(Object.keys(drafts).filter(path => draftIsDirty(drafts[path]))
    .map(path => [path, labelFor(path)]))
  useEffect(() => {
    if (!onDirtyChange) return undefined
    const entries = JSON.parse(unsaved)
    for (const [path, label] of entries) onDirtyChange(path, label)
    return () => { for (const [path] of entries) onDirtyChange(path, null) }
  }, [onDirtyChange, unsaved])
  const updaterFor = useCallback(path => update => setDrafts(all => {
    const next = typeof update === 'function' ? update(all[path] ?? null) : update
    if (next === (all[path] ?? null)) return all
    const copy = { ...all }
    if (next == null) delete copy[path]
    else copy[path] = next
    return copy
  }), [])
  return { drafts, updaterFor }
}

const isSkillPath = path => path.endsWith('/SKILL.md')
const skillFolderName = path => path.split('/').slice(-2, -1)[0] || 'skill'

const SKILL_TEMPLATE = name => `---\nname: ${name}\ndescription: When agents should use this skill, in one sentence.\n---\n\n# ${name}\n\nThe steps an agent follows.\n`

// The project's skills: each is a SKILL.md in its own folder that agents read
// when its description fits their task. Opening one edits it in place; its
// draft is kept here by path, so closing it loses nothing and the settings
// window still asks before discarding it.
export function SkillsSection({ projectId, knowledge, onChanged, drafts, draftFor, readOnly = false }) {
  const [open, setOpen] = useState(null)
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const listed = knowledge.skills || []
  // A skill with a draft that left the list (renamed, moved or removed by
  // someone else) stays here with its draft until it is saved or discarded.
  const orphans = Object.keys(drafts).filter(path => isSkillPath(path) && !listed.some(skill => skill.path === path))
    .map(path => ({ path, name: skillFolderName(path), description: 'No longer in this project’s skills. Save to write it back, or discard your changes.', orphan: true }))
  const skills = [...listed, ...orphans]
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
      {listed.length === 0 && orphans.length === 0 && <p className="knowledge__muted">{readOnly ? 'No skills yet.' : 'No skills yet. Agents in this project use a skill when its description fits their task.'}</p>}
      <ul className="knowledge__skills">
        {skills.map(skill => (
          <li key={skill.path}>
            <button type="button" className={`knowledge__skill${skill.orphan ? ' knowledge__skill--orphan' : ''}`} aria-expanded={open === skill.path} onClick={() => setOpen(open === skill.path ? null : skill.path)}>
              <strong>{skill.name}</strong>
              <small>{skill.description}</small>
              {!readOnly && open !== skill.path && draftIsDirty(drafts[skill.path]) && <small className="knowledge__unsaved">Unsaved changes</small>}
            </button>
            {open === skill.path && (
              <FileEditor key={skill.path} projectId={projectId} path={skill.path} label={`Skill ${skill.name}`} name={`the ${skill.name} skill`} rows={14} onSaved={onChanged} readOnly={readOnly} draft={drafts[skill.path] ?? null} onDraft={draftFor(skill.path)} />
            )}
          </li>
        ))}
      </ul>
      {!readOnly && (
        <form className="knowledge__actions" onSubmit={create}>
          <input className="knowledge__name" aria-label="New skill name" placeholder="New skill name" value={name} maxLength={64} autoComplete="off" enterKeyHint="done" onChange={event => { setName(event.target.value); setError('') }} />
          <button type="submit" disabled={!slug || busy}>{busy ? 'Adding…' : 'Add skill'}</button>
        </form>
      )}
      {error && <p className="projects-error" role="alert">{error}</p>}
    </div>
  )
}

export default function ProjectInstructions({ project, isOwner = true, readOnly = false, onDirtyChange = null }) {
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
  const skills = knowledge?.skills
  const memoryPath = knowledge?.paths.memory
  const labelFor = useCallback(path => {
    if (path === memoryPath) return 'Memory'
    if (!isSkillPath(path)) return 'Instructions'
    const skill = (skills || []).find(entry => entry.path === path)
    return `the ${skill?.name || skillFolderName(path)} skill`
  }, [skills, memoryPath])
  const kept = useKeptDrafts(onDirtyChange, labelFor)
  // The instructions file the editor shows. It follows the project's current
  // one (AGENTS.md, or CLAUDE.md when only that exists), except while a draft
  // typed for another file is kept: that draft stays on its own file until it
  // is saved or discarded, and the editor says which file it will write.
  const currentInstructions = knowledge?.paths.instructions
  const [instructionsPath, setInstructionsPath] = useState(null)
  const shownInstructions = instructionsPath && kept.drafts[instructionsPath] != null ? instructionsPath : currentInstructions
  useEffect(() => {
    if (shownInstructions && shownInstructions !== instructionsPath) setInstructionsPath(shownInstructions)
  }, [shownInstructions, instructionsPath])

  // The blocking error is for a first load only. A failed background refresh
  // keeps the editors mounted, so their drafts and the leave warning survive,
  // and shows the error with Try again above them.
  if (knowledge == null) {
    if (query.isError) return <div role="alert"><p className="projects-error">{query.error.message}</p><button type="button" onClick={() => query.refetch()}>Try again</button></div>
    return <p className="knowledge__muted" role="status">Loading…</p>
  }
  return (
    <div className="knowledge knowledge__body">
      {query.isError && (
        <div className="knowledge__refresh-error" role="alert">
          <p className="projects-error">Couldn’t refresh Knowledge: {query.error.message} Your unsaved text is kept.</p>
          <button type="button" onClick={() => void query.refetch()}>Try again</button>
        </div>
      )}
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
      {shownInstructions !== currentInstructions && (
        <p className="knowledge__file-note" role="status">
          Your unsaved edits are for <code>{shownInstructions}</code>. Agents now follow <code>{currentInstructions}</code>: save to update <code>{shownInstructions}</code>, or discard your edits to open <code>{currentInstructions}</code>.
        </p>
      )}
      <FileEditor
        key={shownInstructions}
        projectId={projectId}
        path={shownInstructions}
        label="Instructions"
        placeholder={'What is this project, and how should agents work on it?\n\nFor example:\n- This is a pixel-art platformer for phones.\n- Keep levels short; test every change on a narrow screen.\n- Ask before changing the save format.'}
        onSaved={() => query.refetch()}
        draft={kept.drafts[shownInstructions] ?? null}
        onDraft={kept.updaterFor(shownInstructions)}
        readOnly={readOnly}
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
        draft={kept.drafts[knowledge.paths.memory] ?? null}
        onDraft={kept.updaterFor(knowledge.paths.memory)}
        readOnly={readOnly}
      />
      <h3 className="knowledge__heading">Skills</h3>
      <SkillsSection projectId={projectId} knowledge={knowledge} onChanged={() => void query.refetch()} drafts={kept.drafts} draftFor={kept.updaterFor} readOnly={readOnly} />
    </div>
  )
}
