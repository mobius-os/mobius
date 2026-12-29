/* What a project's agents know: the Instructions, Memory and Skills pages of
   its settings. The instructions are an ordinary project file, so edits are
   saved like any other file's typing (lib/projectTextSave.js: combined with
   what others changed meanwhile, with a record of who changed what), and
   everyone on the project who may write files edits them alike; a viewer
   reads them (`readOnly`). The owner's review of an imported repository is
   the only knowledge-specific call. Memory and skills are ordinary project
   files too, edited the same way; reference files have no screen of their
   own. */
import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { createPortal, flushSync } from 'react-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import ChevronDown from 'lucide-react/dist/esm/icons/chevron-down.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import { projectKnowledge } from '../../api/projectKnowledge.js'
import { settingsQueries } from '../../hooks/queries.js'
import { keepProjectVersion, writeProjectFile } from '../../api/projectFiles.js'
import { fromTextarea, toTextarea } from '../../lib/lineBreaks.js'
import { projectDraftStore } from '../../lib/projectDraftStore.js'
import { openSaves, saveTypedText, textRevision } from '../../lib/projectTextSave.js'
import { knowledgeFileQuery, readKnowledgeFile } from '../../lib/projectKnowledgeFile.js'
import { mergeText } from '../../lib/textMerge.js'
import { reportUnsavedKnowledge } from '../../lib/unsavedKnowledge.js'
import Button from '../ui/Button.jsx'
import LoadError from './LoadError.jsx'
import { errorText } from '../../lib/errorText.js'
import Notice from '../ui/Notice.jsx'
import ProjectNotes from './notes/ProjectNotes.jsx'
import { isNotePath } from './notes/notesModel.js'
import SteadyTextarea from './SteadyTextarea.jsx'
import './ProjectInstructions.css'

// How long a 'Saved' note stays.
const SAVED_NOTE_MS = 2500

// The project's knowledge manifest: where its files are, its skills, and
// whether an imported one still waits for the owner's review.
export const knowledgeQuery = projectId => ({
  queryKey: ['projects', 'knowledge', String(projectId)],
  queryFn: async ({ signal }) => jsonOrThrow(await projectKnowledge.read(projectId, { signal }), 'Instructions failed'),
  refetchInterval: 20_000,
})

// The project's memory as linked notes, for its graph and list. Its key is
// under the manifest's, so whatever reads one again reads both.
const notesQuery = projectId => ({
  queryKey: [...knowledgeQuery(projectId).queryKey, 'notes'],
  queryFn: async ({ signal }) => jsonOrThrow(await projectKnowledge.notes(projectId, { signal }), 'Could not open the notes'),
  // Filing new facts into notes takes a minute or so; the page follows it.
  refetchInterval: ({ state }) => (state.data?.filing ? 3_000 : 20_000),
})

// A draft is text that is not confirmed on the server: the text being typed
// and the file as it stood when typing began ({ text, revision, base }). The
// save sends that revision, so a collaborator's newer save is combined with
// the typing instead of being overwritten, and a refetch never moves it.
//
// Its lifetime has one rule: a draft goes only when the person presses
// Discard, or when the server acknowledges a save of exactly its text. Reads
// never clear a draft: a refresh can be late, cancelled or older than a
// conflict, so matching one proves nothing. The one exception is plain undo:
// typing back to where the draft began, before any save of it was tried,
// while the editor still shows that same version.
export function editDraft(draft, text, loaded) {
  // While a save is in flight (`pending`) every edit is kept: the save may
  // commit something else, and draftAfterSave compares against what it did.
  if (draft?.pending) return { ...draft, text, error: null }
  if (draft == null) {
    // Typing that leaves the file as shown starts nothing.
    if (loaded != null && text === (loaded.content ?? '')) return null
    return { text, revision: loaded?.revision ?? null, base: loaded?.content ?? '' }
  }
  const undone = !draft.tried && loaded != null && loaded.revision === draft.revision && text === draft.base
  return undone ? null : { ...draft, text, error: null }
}

// The draft while the save `saveId` of it is in flight, and with null once
// that save failed. A draft whose save was tried is never undone by typing
// (editDraft): only an acknowledged save or Discard ends it.
export function draftSaving(draft, saveId) {
  if (draft == null) return draft
  const { pending: _pending, ...rest } = draft
  return saveId ? { ...rest, pending: saveId, tried: true } : rest
}

// Each save sent from this browser tab. Its outcome belongs to the draft it
// was sent from and to edits of that draft: once that draft is discarded, a
// new one for the same file is not its to change.
let lastSaveId = 0

// Unsaved: every kept draft, sending or not, by the lifetime rule above. The
// settings window's leave question, the tab-close prompt and a removed guest's
// copy screen all use this same answer.
export function draftIsDirty(draft) {
  return draft != null
}

// Lines both sides add at one place are both kept: these files are prose.
const combine = (base, mine, theirs) => mergeText(base, mine, theirs, { keepBothAdditions: true })

// `draft` with what was typed after `text` (typed on `base`) put on top of
// the file as it is now. Where that replaced lines someone else changed, the
// draft keeps the text the typing started from (`typedFrom`): the save names
// it, so the server sees whose lines they were and tells that person.
function draftOnTop(draft, { text, base }, { content, revision }) {
  const from = fromTextarea(text, base)
  const typed = combine(from, fromTextarea(draft.text, base), content)
  const { saves: _saves, typedFrom: _typedFrom, ...rest } = draft
  return { ...rest, text: toTextarea(typed.text), base: content, revision, ...(typed.clashes.length && { typedFrom: from }) }
}

// After `sent` was saved (acknowledged by the server) and the file holds
// `saved` as `revision`: nothing is left when the text is still what was
// sent. Typing that came meanwhile stays unsaved, now on top of the saved
// text, even when it went back to the text from before the save.
export function draftAfterSave(draft, saveId, sent, { saved, revision }) {
  if (draft?.pending !== saveId) return draft
  if (draft.text === sent.text) return null
  return { ...draftOnTop(draftSaving(draft, null), sent, { content: saved, revision }), error: null }
}

// After a save was refused, or its answer never came, with `message`: the
// draft stays, no longer sending, and carries the reason, so a skill closed
// meanwhile still shows why when it is opened again. Nothing was confirmed,
// so the text is kept whatever it says, and with it the `saves` whose answers
// never came: the next one first asks the project whether they landed.
export function draftAfterRefusal(draft, saveId, message) {
  return draft?.pending === saveId ? { ...draftSaving(draft, null), error: message } : draft
}

export const UNCONFIRMED_MESSAGE = 'The connection dropped, so this may not be saved. Your text is still here: press Save again.'
// Nothing can tell what the file holds of this text (projectTextSave.js, `choice`).
export const UNCLEAR_MESSAGE = 'This file changed in a way your text can’t be combined with. Copy your text, then press Discard to see the file as it is now.'
export const KEPT_CHANGING_MESSAGE = 'This file kept changing while saving. Your text is still here: press Save again.'

// The file was removed or renamed since the draft began (its revision is
// gone): the draft can only be saved as a new file, never over another one.
// `began` is what it was typed on, should that very file come back: then it
// is saved over that file as before, not added to it.
export function draftAsNewFile(draft) {
  if (draft == null) return draft
  const { saves: _saves, typedFrom, ...rest } = draftSaving(draft, null)
  return { ...rest, revision: null, base: '', error: null, began: { revision: draft.revision, base: draft.base, typedFrom } }
}

// How a file's text reaches the project: as typing in Files does, except that
// lines added at one place are combined as above.
const fileSource = projectId => ({
  readFile: path => api.projects.readFile(projectId, path),
  writeFile: (path, text, revision, options) => writeProjectFile(projectId, path, text, revision, options),
  changes: after => api.projects.changes(projectId, after),
  keepVersion: (revision, text) => keepProjectVersion(projectId, revision, text),
  keepBothAdditions: true,
})

// One Markdown file, edited in place. Save combines the text with what others
// saved since it was opened; where both changed the same line the newer save
// stands, and the person it replaced is told (ProjectClashes.jsx).
// `name` is how Settings' discard question refers to it, and
// onDirtyChange(path, name | null) tells Settings while text is unsaved.
// A parent that keeps the draft while the editor is closed (skills) passes
// `draft` and `onDraft(update)` and reports unsaved text itself. `readOnly`
// shows the file to someone whose role cannot save it. `actionsNode`, when a
// page passes one, is where Save and Discard draw (its header, always in
// view), and the text then is the page itself rather than a box on it.
export function FileEditor({ projectId, path, placeholder, onSaved, label, name = label, onDirtyChange = null, rows = 12, draft: keptDraft = null, onDraft = null, readOnly = false, actionsNode }) {
  const fileQuery = useQuery(knowledgeFileQuery(projectId, path))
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
  const saving = busy || Boolean(draft?.pending)
  const loaded = fileQuery.data
  // A kept draft always shows, even to someone who can no longer save it, so
  // its text can still be read and copied before it is discarded.
  const value = draft?.text ?? loaded?.content ?? ''
  const dirty = draftIsDirty(draft)
  // The file this draft began from is gone (removed or renamed meanwhile).
  const removed = draft != null && loaded != null && loaded.revision == null && draft.revision != null
  useEffect(() => {
    onDirtyChange?.(path, dirty ? name : null)
    return () => onDirtyChange?.(path, null)
  }, [onDirtyChange, path, name, dirty])
  // 'Saved' clears by itself after a few seconds; why a save failed stays with
  // the draft until the next edit.
  useEffect(() => {
    if (status !== 'Saved') return undefined
    const timer = window.setTimeout(() => setStatus(current => (current === 'Saved' ? '' : current)), SAVED_NOTE_MS)
    return () => window.clearTimeout(timer)
  }, [status])

  async function save() {
    if (!dirty || saving || removed) return
    const source = fileSource(projectId)
    let sent = draftSaving(draft, null)
    // Those of this text the draft has not taken in yet (openSaves). They stay
    // with it until one is known to have landed, or it is discarded.
    const saves = sent.saves ?? openSaves()
    const saveId = ++lastSaveId
    // Settings can close with Discard while a save is sent. If that save is
    // then refused, the discarded text must not go in again. (An editor that
    // keeps its own draft cannot discard while saving.)
    const discarded = () => {
      if (!onDraft) return false
      let kept = false
      onDraft(current => { kept = current?.pending === saveId; return current })
      return !kept
    }
    setBusy(true); setStatus('')
    setDraft(current => draftSaving(current && { ...current, saves }, saveId))
    try {
      if (sent.began && (await readKnowledgeFile(projectId, path)).revision === sent.began.revision) {
        const back = ({ began, ...rest }) => ({ ...rest, ...began })
        sent = back(sent)
        setDraft(current => (current?.pending === saveId ? back(current) : current))
      }
      // Where the project's changes stand before this save: should its answer
      // be lost, the changes since tell whether it landed.
      const { cursor: since } = await jsonOrThrow(await source.changes(null), 'Save failed:')
      if (discarded()) return
      const from = sent.typedFrom ?? sent.base
      const typedFrom = sent.revision && { text: from, revision: sent.typedFrom == null ? sent.revision : await textRevision(from) }
      const result = await saveTypedText(source, {
        path, text: fromTextarea(sent.text, sent.base), base: sent.base, baseRevision: sent.revision,
        typedFrom, since, saves, overtaken: discarded,
      })
      await fileQuery.refetch()
      const left = draftAfterSave(draftRef.current, saveId, sent, result)
      // Shown before the next key can land: typed into the text from before
      // the save, it would take the other person's change out again.
      flushSync(() => setDraft(current => draftAfterSave(current, saveId, sent, result)))
      setStatus(left ? '' : 'Saved')
      await onSaved?.()
    } catch (error) {
      // No answer at all (the connection dropped): the save may or may not
      // have landed, so the text stays and says so.
      const lost = (error.status == null && !error.code) || [502, 503, 504].includes(error.status)
      const message = lost ? UNCONFIRMED_MESSAGE
        : error.code === 'kept_changing' ? KEPT_CHANGING_MESSAGE
          : error.code === 'file_changed' ? UNCLEAR_MESSAGE : errorText(error, 'Could not save this file.')
      setDraft(current => draftAfterRefusal(current, saveId, message))
      // The file is gone: the refreshed read offers saving it as a new one.
      if (error.code === 'file_removed' || error.code === 'file_moved') void fileQuery.refetch()
    } finally {
      setBusy(false)
    }
  }

  // Only a file that never loaded blocks the editor: a failed refresh keeps
  // the text box, and with it any draft, and says so beside it.
  if (loaded == null) {
    if (fileQuery.isError) return <LoadError error={fileQuery.error} otherwise="Couldn’t load this file." onRetry={fileQuery.refetch} />
    return <p className="knowledge__muted" role="status">Loading…</p>
  }
  const refreshFailed = fileQuery.isError
  // A removed file has its own note, with what to do about it.
  const failed = !saving && !removed && draft?.error
  const message = failed || status || (dirty && !saving ? 'Unsaved changes' : '')
  const saveButton = !readOnly && <Button size="sm" disabled={!dirty || saving || removed} onClick={() => void save()}>{saving ? 'Saving…' : 'Save'}</Button>
  const discardButton = draft != null && <Button size="sm" variant="outline" disabled={saving} onClick={() => { setDraft(null); setStatus('') }}>Discard</Button>
  // On a page of its own, the header has room for a word; why a save failed
  // sits above the text.
  const isPage = actionsNode !== undefined
  const pageNote = isPage && !readOnly && failed
  return (
    <div className={`knowledge__editor${isPage ? ' knowledge__editor--page' : ''}`}>
      {refreshFailed && (
        <div className="knowledge__refresh-error" role="alert">
          <p className="projects-error">{errorText(fileQuery.error, 'Couldn’t refresh this file.')}</p>
          <Button size="sm" variant="outline" onClick={() => void fileQuery.refetch()}>Try again</Button>
        </div>
      )}
      {/* Kept in view beside Save on a page, so a long file never hides why it
          could not be saved. */}
      <div className="knowledge__notes">
        {readOnly && draft != null && (
          <p className="knowledge__file-note" role="status">You can no longer edit here, so this text can’t be saved. Copy it if you need it, then discard it.</p>
        )}
        {!readOnly && removed && !saving && (
          <div className="knowledge__file-note" role="status">
            <span>This file was removed or renamed since you started. Your text is still here: copy it, or save it as a new file at <code>{path}</code>.</span>
            <Button size="sm" variant="outline" onClick={() => setDraft(current => draftAsNewFile(current))}>Save as a new file here</Button>
          </div>
        )}
        {pageNote && <div className="knowledge__file-note" role="alert">{failed}</div>}
      </div>
      <SteadyTextarea
        aria-label={label}
        value={value}
        rows={rows}
        spellCheck={!readOnly}
        readOnly={readOnly}
        placeholder={readOnly ? 'Nothing here yet.' : placeholder}
        onChange={event => { if (readOnly) return; const text = event.target.value; setDraft(current => editDraft(current, text, loaded)); setStatus('') }}
        onKeyDown={event => { if (!readOnly && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') { event.preventDefault(); void save() } }}
      />
      {!isPage ? (saveButton || discardButton) && (
        <div className="knowledge__actions">
          {saveButton}
          {discardButton}
          {!readOnly && <span className="knowledge__status" role="status">{message}</span>}
        </div>
      ) : actionsNode && createPortal(
        <div className="knowledge__actions">
          {!readOnly && <span className="knowledge__status" role="status">{pageNote ? '' : message}</span>}
          {discardButton}
          {saveButton}
        </div>,
        actionsNode,
      )}
    </div>
  )
}

// Every Knowledge draft lives here, keyed by the file it was typed for, until
// it is saved or discarded: an editor that closes, a file that stops being the
// one shown (another instructions file takes over, a skill leaves the list) or
// a project that leaves the page (`projectId`'s own store, projectDraftStore)
// never takes a draft with it. Settings' question about unsaved text is told
// about every draft from this one place.
export function useKeptDrafts(onDirtyChange, labelFor, projectId = null) {
  const [store] = useState(() => projectDraftStore(projectId))
  const [drafts, setDrafts] = useState(store.get)
  useEffect(() => {
    setDrafts(store.get())
    return store.subscribe(setDrafts)
  }, [store])
  // The same unsaved text, held outside the screen for a link guest whose
  // session ends (lib/unsavedKnowledge.js): it is all they can still copy.
  const owner = useId()
  const unsavedText = JSON.stringify(Object.keys(drafts).filter(path => draftIsDirty(drafts[path]))
    .map(path => ({ path, label: labelFor(path), text: drafts[path].text })))
  useEffect(() => {
    reportUnsavedKnowledge(owner, JSON.parse(unsavedText))
    return () => reportUnsavedKnowledge(owner, [])
  }, [owner, unsavedText])
  const unsaved = JSON.stringify(Object.keys(drafts).filter(path => draftIsDirty(drafts[path]))
    .map(path => [path, labelFor(path), Boolean(drafts[path].pending)]))
  useEffect(() => {
    if (!onDirtyChange) return undefined
    const entries = JSON.parse(unsaved)
    for (const [path, label, sending] of entries) onDirtyChange(path, label, { sending })
    return () => { for (const [path] of entries) onDirtyChange(path, null) }
  }, [onDirtyChange, unsaved])
  const updaterFor = useCallback(path => update => store.update(path, update), [store])
  return { drafts, updaterFor }
}

const isSkillPath = path => path.endsWith('/SKILL.md')
const skillFolderName = path => path.split('/').slice(-2, -1)[0] || 'skill'

// How a question about unsaved text names a file. `knowledge` may not have
// loaded yet; the memory file's own place (project_knowledge.py) names it then.
export function draftName(path, knowledge) {
  if (path === (knowledge?.paths.memory ?? '.mobius/memory.md')) return 'Memory'
  if (isNotePath(path)) return `the ${path.split('/').pop().replace(/\.md$/, '')} note`
  if (!isSkillPath(path)) return 'Instructions'
  const skill = knowledge?.skills?.find(entry => entry.path === path)
  return `the ${skill?.name || skillFolderName(path)} skill`
}

const SKILL_TEMPLATE = name => `---\nname: ${name}\ndescription: When agents should use this skill, in one sentence.\n---\n\n# ${name}\n\nThe steps an agent follows.\n`

// The project's skills: each is a SKILL.md in its own folder that agents read
// when its description fits their task. Opening one edits it in place; its
// draft is kept here by path, so closing it loses nothing and Settings still
// asks before discarding it.
export function SkillsSection({ projectId, knowledge, onChanged, drafts, draftFor, readOnly = false }) {
  const [open, setOpen] = useState(null)
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const listed = knowledge.skills || []
  // A skill with a draft that left the list (renamed, moved or removed by
  // someone else) stays here with its draft until it is saved or discarded.
  const orphans = Object.keys(drafts).filter(path => isSkillPath(path) && !listed.some(skill => skill.path === path))
    .map(path => ({
      path, name: skillFolderName(path), orphan: true,
      description: readOnly
        ? 'No longer one of this project’s skills. Open it to copy your text.'
        : 'No longer one of this project’s skills. Open it to save or copy your text.',
    }))
  const skills = [...listed, ...orphans]
  const slug = name.trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '')

  async function create(event) {
    event.preventDefault()
    if (!slug || busy) return
    // Agents use the first skill of a name, so a second one would be ignored
    // (or hide the one already there).
    if (listed.some(skill => skill.name === slug || skillFolderName(skill.path) === slug)
      || Object.keys(drafts).some(path => isSkillPath(path) && skillFolderName(path) === slug)) {
      setError('A skill with that name already exists.')
      return
    }
    const path = `${knowledge.paths.skills}/${slug}/SKILL.md`
    setBusy(true); setError('')
    try {
      await jsonOrThrow(await writeProjectFile(projectId, path, SKILL_TEMPLATE(slug), null), 'Could not create the skill')
      setName('')
      setOpen(path)
      onChanged()
    } catch (err) { setError(err.status === 409 || err.status === 412 ? 'A skill with that name already exists.' : errorText(err, 'Could not create the skill.')) } finally { setBusy(false) }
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
              <ChevronDown className="knowledge__chevron" size={16} aria-hidden="true" />
              {open !== skill.path && draftIsDirty(drafts[skill.path]) && <small className="knowledge__unsaved">Unsaved changes</small>}
            </button>
            {open === skill.path && (
              <FileEditor key={skill.path} projectId={projectId} path={skill.path} label={`Skill ${skill.name}`} name={`the ${skill.name} skill`} rows={14} onSaved={onChanged} readOnly={readOnly} draft={drafts[skill.path] ?? null} onDraft={draftFor(skill.path)} />
            )}
          </li>
        ))}
      </ul>
      {!readOnly && (
        <form className="knowledge__actions" onSubmit={create}>
          <input className="m-input knowledge__name" aria-label="New skill name" placeholder="New skill name" value={name} maxLength={64} autoComplete="off" enterKeyHint="done" onChange={event => { setName(event.target.value); setError('') }} />
          <Button type="submit" size="lg" disabled={!slug || busy}>{busy ? 'Adding…' : 'Add skill'}</Button>
        </form>
      )}
      {error && <p className="projects-error" role="alert">{error}</p>}
    </div>
  )
}

// The project's memory: its linked notes over the whole page.
function MemoryPage({ projectId, isOwner, knowledge, kept, readOnly, shown, actionsNode, onDiscuss }) {
  const query = useQuery(notesQuery(projectId))
  const { memory } = knowledge.paths
  const draftPaths = Object.keys(kept.drafts).filter(path => path === memory || isNotePath(path)).sort().join('\n')
  const drafts = useMemo(() => (draftPaths ? draftPaths.split('\n') : []), [draftPaths])
  if (query.data == null) {
    return query.isError
      ? <LoadError error={query.error} otherwise="Couldn’t load the project’s memory." onRetry={query.refetch} />
      : <p className="knowledge__muted" role="status">Loading…</p>
  }
  return (
    <ProjectNotes
      projectId={projectId}
      data={query.data}
      shown={shown}
      draftPaths={drafts}
      canEdit={!readOnly}
      onFileFacts={isOwner ? async () => {
        await jsonOrThrow(await projectKnowledge.fileFacts(projectId), 'Could not start filing')
        await query.refetch()
      } : null}
      onRemoveFact={readOnly ? null : async fact => {
        const response = await projectKnowledge.removeFact(projectId, fact.id)
        try { if (!response.ok) await jsonOrThrow(response, 'Could not remove this fact') } finally { await query.refetch() }
      }}
      actionsNode={actionsNode}
      renderEditor={note => (
        <FileEditor
          key={note.path}
          projectId={projectId}
          path={note.path}
          label={note.title}
          rows={16}
          placeholder={note.path === memory ? '# Overview\n\nWhat matters most in this project, in a few lines.' : undefined}
          onSaved={() => query.refetch()}
          draft={kept.drafts[note.path] ?? null}
          onDraft={kept.updaterFor(note.path)}
          readOnly={readOnly}
        />
      )}
      onDiscuss={onDiscuss}
    />
  )
}

// `view` is the page in front (instructions, memory or skills) and
// `actionsNode` its header's place for Save, or for Memory's choice of view.
// Every draft, and a save still being sent, is kept in the project's draft
// store, so both survive moving between them.
export default function ProjectInstructions({ project, isOwner = true, readOnly = false, onDirtyChange = null, view = 'instructions', shown = true, actionsNode, onDiscuss = null }) {
  const projectId = project.id
  const queryClient = useQueryClient()
  const query = useQuery(knowledgeQuery(projectId))
  const knowledge = query.data
  // Turning on an imported repository's knowledge changes what the editors show, so they reload too.
  const setKnowledge = value => {
    queryClient.setQueryData(knowledgeQuery(projectId).queryKey, value)
    void queryClient.invalidateQueries({ queryKey: ['projects', 'knowledge-file', String(projectId)] })
  }
  // Claude's own skill loading (an owner setting, off by default) reads skills straight from the files,
  // so the owner is told only while it is on. Members can't read the owner's settings and get the plain line.
  const claudeLoadsSkills = settingsQueries.owner.useQuery({ enabled: isOwner && Boolean(knowledge?.review_pending) }).data?.skills_enabled === true
  const [reviewBusy, setReviewBusy] = useState(false)
  const [reviewError, setReviewError] = useState('')
  const memoryPath = knowledge?.paths.memory
  const labelFor = useCallback(path => draftName(path, knowledge), [knowledge])
  const kept = useKeptDrafts(onDirtyChange, labelFor, projectId)
  // The instructions file the editor shows. It follows the project's current
  // one (AGENTS.md, or CLAUDE.md when only that exists), except while a draft
  // typed for another file is kept: that draft stays on its own file until it
  // is saved or discarded, and the editor says which file it will write.
  const currentInstructions = knowledge?.paths.instructions
  const shownInstructions = Object.keys(kept.drafts).find(path => path !== memoryPath && !isNotePath(path) && !isSkillPath(path)) ?? currentInstructions
  // Only the page in front draws in the header; without a header (undefined)
  // every editor keeps its own buttons.
  const slot = id => (actionsNode === undefined ? undefined : view === id ? actionsNode : null)

  // The blocking error is for a first load only. A failed background refresh
  // keeps the editors mounted, so their drafts and the leave warning survive,
  // and shows the error with Try again above them.
  if (knowledge == null) {
    if (query.isError) return <LoadError error={query.error} otherwise="Couldn’t load what agents know." onRetry={query.refetch} />
    return <p className="knowledge__muted" role="status">Loading…</p>
  }
  return (
    <div className="knowledge knowledge__body">
      {query.isError && (
        <div className="knowledge__refresh-error" role="alert">
          <p className="projects-error">{errorText(query.error, 'Couldn’t refresh this.')} Your unsaved text is kept.</p>
          <Button size="sm" variant="outline" onClick={() => void query.refetch()}>Try again</Button>
        </div>
      )}
      {knowledge.review_pending && (
        <Notice tone="warning" className="knowledge__review" role="status" title="This project came from someone else, with its own instructions, memory or skills.">
          <p>{isOwner
              ? `Möbius doesn’t give them to agents until you turn them on, because someone else wrote them. You can read them in Files first.${claudeLoadsSkills ? ' Claude’s own skill loading is on, so Claude can still find them in the files.' : ''}`
              : 'Möbius doesn’t give them to agents until the project owner turns them on.'}</p>
          {isOwner && <Button size="sm" disabled={reviewBusy} onClick={async () => {
            setReviewBusy(true); setReviewError('')
            try { setKnowledge(await jsonOrThrow(await projectKnowledge.review(projectId), 'Could not turn them on')) } catch (error) { setReviewError(errorText(error, 'Could not turn them on.')) } finally { setReviewBusy(false) }
          }}>Use them</Button>}
          {reviewError && <p className="settings-message settings-message--error" role="alert">{reviewError}</p>}
        </Notice>
      )}
      <div hidden={view !== 'instructions'}>
      {shownInstructions !== currentInstructions && (
        <p className="knowledge__file-note" role="status">
          {readOnly
            ? <>These unsaved edits are for <code>{shownInstructions}</code>; agents now follow <code>{currentInstructions}</code>.</>
            : shownInstructions === 'AGENTS.md' && currentInstructions === 'CLAUDE.md'
              ? <>Your unsaved edits are for <code>AGENTS.md</code>, which doesn’t exist yet; agents now follow <code>CLAUDE.md</code>. Saving creates <code>AGENTS.md</code>, and agents then follow it instead of <code>CLAUDE.md</code>. Discard your edits to open <code>CLAUDE.md</code>.</>
              : <>Your unsaved edits are for <code>{shownInstructions}</code>, but agents now follow <code>{currentInstructions}</code>. Save to update <code>{shownInstructions}</code> anyway, or discard your edits to open <code>{currentInstructions}</code>.</>}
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
        actionsNode={slot('instructions')}
      />
      </div>
      {view === 'memory' && <MemoryPage projectId={projectId} isOwner={isOwner} knowledge={knowledge} kept={kept} readOnly={readOnly} shown={shown} actionsNode={actionsNode} onDiscuss={onDiscuss} />}
      <div hidden={view !== 'skills'}>
      <SkillsSection projectId={projectId} knowledge={knowledge} onChanged={() => void query.refetch()} drafts={kept.drafts} draftFor={kept.updaterFor} readOnly={readOnly} />
      </div>
    </div>
  )
}
