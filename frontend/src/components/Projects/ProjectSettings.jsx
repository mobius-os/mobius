/* A project's settings: one page, opened as the project's own tab and built
   from Möbius's Settings parts (SettingsView/SettingsPage.css). The first page
   lists everything there is to change; each row opens its own page, with Back
   at the top. People and History and GitHub belong to the owner of a project
   that is not a live copy. A member of someone else's project sees what its
   agents know, and who is in it. */
import { useCallback, useId, useLayoutEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import BookOpen from 'lucide-react/dist/esm/icons/book-open.mjs'
import ChevronDown from 'lucide-react/dist/esm/icons/chevron-down.mjs'
import FileText from 'lucide-react/dist/esm/icons/file-text.mjs'
import GitBranch from 'lucide-react/dist/esm/icons/git-branch.mjs'
import LogOut from 'lucide-react/dist/esm/icons/log-out.mjs'
import Pencil from 'lucide-react/dist/esm/icons/pencil.mjs'
import Sparkles from 'lucide-react/dist/esm/icons/sparkles.mjs'
import Trash2 from 'lucide-react/dist/esm/icons/trash-2.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import { confirmDialog } from '../../lib/confirmDialog.js'
import { projectDraftStore } from '../../lib/projectDraftStore.js'
import { roleAllows } from '../../lib/projectMembership.js'
import SettingsSubhead from '../SettingsView/SettingsSubhead.jsx'
import Button from '../ui/Button.jsx'
import GeneralMemorySwitch from './GeneralMemorySwitch.jsx'
import ProjectCollaborationPanel, { COLLABORATOR_INTRO } from './ProjectCollaborationPanel.jsx'
import ProjectGitPanel from './ProjectGitPanel.jsx'
import ProjectInstructions, { draftName, knowledgeQuery } from './ProjectInstructions.jsx'
import { isNotePath } from './notes/notesModel.js'
import '../SettingsView/settingsButtons.css'
import '../SettingsView/SettingsView.css'
import '../SettingsView/SettingsPage.css'
import './ProjectSettings.css'

// The pages Settings opens: each one's icon, on its row and beside its title,
// and the line under its name.
const PAGES = {
  instructions: { Icon: FileText, title: 'Instructions', copy: 'Agents always follow these.' },
  memory: { Icon: BookOpen, title: 'Memory', copy: 'Notes agents add as they work here.' },
  skills: { Icon: Sparkles, title: 'Skills', copy: 'An agent uses one when its description fits the task.' },
  people: { Icon: Users, title: 'People', copy: COLLABORATOR_INTRO },
  'version-control': { Icon: GitBranch, title: 'History and GitHub', copy: 'Nothing is sent to GitHub on its own.' },
}
const KNOWLEDGE_PAGES = ['instructions', 'memory', 'skills']

// 'Memory', 'Instructions and Memory', 'Instructions, Memory and the x skill'.
function listNames(names) {
  return names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`
}

// Whether unsaved text may go: true when there is none, or once the person
// agrees to discard it.
export async function confirmDiscard(entries, ask = confirmDialog) {
  if (!entries.length) return true
  return ask({
    title: `Discard unsaved changes to ${listNames(entries.map(entry => entry.name))}?`,
    // A save already sent can still land after Settings closes.
    message: entries.some(entry => entry.sending)
      ? 'A save is still being sent and may still finish. Anything else you typed hasn’t been saved.'
      : 'Your edits haven’t been saved.',
    confirmLabel: 'Discard',
    tone: 'danger',
  })
}

// Whether the Settings tab may close. It asks about the project's kept drafts,
// not the page: a restored tab closes without ever having drawn it.
export async function settingsMayClose(projectId, knowledge, ask) {
  const store = projectDraftStore(projectId)
  const mayClose = await confirmDiscard(Object.entries(store.get())
    .map(([path, draft]) => ({ name: draftName(path, knowledge), sending: Boolean(draft.pending) })), ask)
  if (mayClose) store.clear()
  return mayClose
}

// One row of the first page. With `onClick` it opens its page; Möbius's
// Settings marks no such row, so an arrow only ever means "expands here".
function Row({ Icon, title, sub, onClick, children, ...rest }) {
  const Tag = onClick ? 'button' : 'div'
  return (
    <Tag type={onClick ? 'button' : undefined} className="settings-item settings-item--icon-row" onClick={onClick} {...rest}>
      <span className="settings-item__icon" aria-hidden="true"><Icon size={18} /></span>
      <span className="settings-item__body">
        <span className="settings-item__title">{title}</span>
        {sub && <span className="settings-item__sub">{sub}</span>}
      </span>
      {children}
    </Tag>
  )
}

function Group({ title, children }) {
  const id = useId()
  return (
    <section className="settings-group" aria-labelledby={id}>
      <div className="settings-group__head"><div className="settings-group__heading"><h2 className="settings-group__title" id={id}>{title}</h2></div></div>
      <div className="settings-list">{children}</div>
    </section>
  )
}

// The project's name, changed under its own row.
function NameRow({ project, onRename }) {
  const [open, setOpen] = useState(false)
  const [name, setName] = useState(project.name)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const panelId = useId()
  const toggle = () => { setOpen(value => !value); setName(project.name); setError('') }

  async function save(event) {
    event.preventDefault()
    const next = name.trim()
    if (saving || !next) return
    if (next === project.name) { setOpen(false); return }
    setSaving(true); setError('')
    try {
      await onRename(next)
      setOpen(false)
    } catch (cause) {
      setError(cause?.message || 'Could not rename this project.')
    } finally { setSaving(false) }
  }

  if (!onRename) return <Row Icon={Pencil} title="Name" sub={project.name} />
  return <>
    <Row Icon={Pencil} title="Name" sub={project.name} aria-expanded={open} aria-controls={panelId} onClick={toggle}>
      <ChevronDown className="settings-item__chevron" size={16} aria-hidden="true" />
    </Row>
    {open && (
      <div className="settings-item-panel" id={panelId}>
        <form className="settings-actions" onSubmit={save}>
          <input
            className="m-input project-settings__name"
            aria-label="Project name"
            value={name}
            maxLength={256}
            autoFocus
            disabled={saving}
            enterKeyHint="done"
            onChange={event => { setName(event.target.value); setError('') }}
            onKeyDown={event => { if (event.key === 'Escape') { event.preventDefault(); toggle() } }}
          />
          <Button type="submit" className="settings__btn" disabled={saving || !name.trim() || name.trim() === project.name}>{saving ? 'Saving…' : 'Save'}</Button>
        </form>
        {error && <p className="settings-message settings-message--error" role="alert">{error}</p>}
      </div>
    )}
  </>
}

// An action that ends something, asked once more in its own row.
function ConfirmRow({ Icon, title, ask, sub, action, busyLabel, onConfirm }) {
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function run() {
    if (busy) return
    setBusy(true); setError('')
    try {
      await onConfirm()
    } catch (cause) {
      setError(cause?.message || 'That did not work. Try again.')
    } finally { setBusy(false) }
  }

  return <>
    <div className="settings-item settings-item--icon-row">
      <span className="settings-item__icon" aria-hidden="true"><Icon size={18} /></span>
      <span className="settings-item__body">
        <span className="settings-item__title settings-item__title--wrap">{confirming ? ask : title}</span>
        <span className="settings-item__sub settings-item__sub--wrap">{sub}</span>
      </span>
      <span className="settings-item__trail">
        {confirming && <Button variant="outline" size="sm" className="settings__btn settings__btn--sm" disabled={busy} onClick={() => setConfirming(false)}>Cancel</Button>}
        <Button variant="outline" color="danger" size="sm" className="settings__btn settings__btn--sm" disabled={busy} onClick={() => (confirming ? void run() : setConfirming(true))}>{busy ? busyLabel : action}</Button>
      </span>
    </div>
    {error && <div className="settings-item-panel"><p className="settings-message settings-message--error" role="alert">{error}</p></div>}
  </>
}

function initials(name) { return String(name || '?').replace(/^@/, '').trim().split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase() }

// A member's read-only view of who is in the project, and the way to leave it,
// which asks first.
function MemberPeople({ people, onLeave = null }) {
  return <>
    {people.length === 0 ? <p className="settings-message">Only you so far.</p> : <div className="settings-list">
      {people.map(person => (
        <div key={person.id} className="settings-item settings-item--icon-row">
          <span className="settings-item__icon settings-item__icon--round" aria-hidden="true">{initials(person.display_name)}</span>
          <span className="settings-item__body">
            <span className="settings-item__title">{person.you ? `${person.display_name} · You` : person.display_name}</span>
            <span className="settings-item__sub">{`${person.role === 'owner' ? 'Owner' : 'Member'}${person.online ? ' · online' : ''}`}</span>
          </span>
        </div>
      ))}
    </div>}
    {onLeave && <Group title="Leave">
      <Row Icon={LogOut} title="Leave project" sub="You’ll need a new invitation to come back.">
        <Button variant="outline" color="danger" size="sm" className="settings__btn settings__btn--sm" onClick={onLeave}>Leave</Button>
      </Row>
    </Group>}
  </>
}

// 'deploy, review' or, past what a row can show, a count.
function skillsLine(skills) {
  if (!skills) return ''
  if (!skills.length) return 'None yet'
  return skills.length > 3 ? `${skills.length} skills` : skills.map(skill => skill.name).join(', ')
}

export default function ProjectSettings({
  project,
  // The page in front: '' (the list), or one of PAGES.
  section = '',
  onSection,
  onRename = null,
  onDelete = null,
  // A member leaving the project (it asks first): People offers it.
  onLeave = null,
  // People and GitHub belong to the project's own owner, not a live copy.
  canShare = true,
  // GitHub: a contribution chat opens beside Settings.
  onOpenChat = null,
  // Its tab is in front: what a page opens over the project closes with it.
  shown = true,
  // Starts a chat about one memory note; null for who cannot chat here.
  onDiscussNote = null,
  // A member's view of someone else's project (ProjectWorkspace).
  membership = null,
}) {
  const member = membership != null
  const pages = [...KNOWLEDGE_PAGES, ...(member ? ['people'] : canShare ? ['people', 'version-control'] : [])]
  const page = pages.includes(section) ? section : ''
  const PageIcon = PAGES[page]?.Icon
  const copy = page === 'people' && member ? `The owner decides who is in ${project.name}.` : PAGES[page]?.copy
  const queryClient = useQueryClient()
  const knowledge = useQuery(knowledgeQuery(project.id)).data
  // A refresh that began before the save would bring the old choice back.
  const saveKnowledge = async value => {
    const { queryKey } = knowledgeQuery(project.id)
    await queryClient.cancelQueries({ queryKey, exact: true })
    queryClient.setQueryData(queryKey, value)
  }
  // Editors holding unsaved text, by file, with the name the question uses.
  const [unsaved, setUnsaved] = useState(() => new Map())
  const onDirtyChange = useCallback((path, name) => setUnsaved(current => {
    const next = new Map(current)
    if (name) next.set(path, name)
    else next.delete(path)
    return next
  }), [])
  const unsavedNames = [...unsaved.values()]
  const unsavedPages = new Set([...unsaved].map(([path, name]) => (
    name === 'Memory' || isNotePath(path) ? 'memory' : name === 'Instructions' ? 'instructions' : 'skills')))

  // A page opens at its top with its Back in reach of the keyboard, and Back
  // returns to the row that opened it, where the list was.
  const scrollRef = useRef(null)
  const listTopRef = useRef(0)
  const shownRef = useRef(page)
  useLayoutEffect(() => {
    const before = shownRef.current
    if (before === page) return
    shownRef.current = page
    const root = scrollRef.current
    if (!root) return
    root.scrollTop = page ? 0 : listTopRef.current
    root.querySelector(page ? '.settings-back__link' : `[data-page="${before}"]`)?.focus({ preventScroll: true })
    // On a phone the project's bar holds Back, so the page itself takes focus.
    if (!root.contains(document.activeElement)) root.focus({ preventScroll: true })
  }, [page])
  const openPage = id => { listTopRef.current = scrollRef.current?.scrollTop || 0; onSection(id) }
  const [actionsNode, setActionsNode] = useState(null)
  const row = (id, sub) => <Row data-page={id} Icon={PAGES[id].Icon} title={PAGES[id].title} sub={unsavedPages.has(id) ? 'Unsaved changes' : KNOWLEDGE_PAGES.includes(id) && knowledge?.review_pending ? 'Off until the owner turns it on' : sub} onClick={() => openPage(id)} />

  return (
    <div className="project-settings">
      <div ref={scrollRef} className={page === 'memory' ? 'settings memory-page' : 'settings'} tabIndex={-1}>
        <div className="settings__content">
          {page ? (
            <SettingsSubhead
              title={PAGES[page].title}
              logo={<PageIcon strokeWidth={1.75} />}
              // Only the owner's own view says whether general memory is on; the
              // switch then says who can see the notes.
              status={page === 'memory' && knowledge?.general_memory
                ? <GeneralMemorySwitch key={project.id} project={project} value={knowledge.general_memory} onSaved={saveKnowledge} />
                : page === 'memory' && (member || project.shared) ? `${copy} Everyone in this project can see them.` : copy}
              onBack={() => onSection('')}
              actions={<div ref={setActionsNode} className="project-settings__actions" />}
            />
          ) : <>
            <header className="settings__header"><h1 className="settings__title">Settings</h1></header>
            {!member && <Group title="Project"><NameRow key={project.id} project={project} onRename={onRename} /></Group>}
            <Group title="What agents know">
              {row('instructions', 'What agents always follow')}
              {row('memory', 'Shared notes agents add to')}
              {row('skills', skillsLine(knowledge?.skills))}
            </Group>
            {pages.includes('people') && <Group title={member ? 'People' : 'Sharing'}>
              {row('people', 'Who works on this project')}
              {pages.includes('version-control') && row('version-control', 'Sending work to GitHub')}
            </Group>}
            {!member && onDelete && <Group title="Danger zone">
              {/* The shell closes the project once it is gone, and throws the
                  server's reason when it could not delete it. */}
              <ConfirmRow Icon={Trash2} title="Delete project" ask={`Delete ${project.name}?`} sub={`Removes its chats, files and artifacts. You can recover it for 7 days.${unsavedNames.length ? ` Your unsaved changes to ${listNames(unsavedNames)} will be lost.` : ''}`} action="Delete" busyLabel="Deleting…" onConfirm={onDelete} />
            </Group>}
          </>}
          <div hidden={!KNOWLEDGE_PAGES.includes(page)}>
            <ProjectInstructions
              key={project.id}
              project={project}
              isOwner={!member}
              readOnly={member && !roleAllows(membership.role, 'editor')}
              onDirtyChange={onDirtyChange}
              view={page}
              shown={shown}
              onDiscuss={onDiscussNote}
              actionsNode={actionsNode}
            />
          </div>
          {page === 'people' && (member
            ? <MemberPeople people={membership.members || []} onLeave={onLeave} />
            : <ProjectCollaborationPanel project={project} onOpenVersionControl={() => onSection('version-control')} />)}
          {page === 'version-control' && <ProjectGitPanel key={project.id} project={project} onOpenChat={onOpenChat} />}
        </div>
      </div>
    </div>
  )
}
