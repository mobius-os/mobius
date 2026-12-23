/* A project's settings: a window over the project with its sections listed
   down the side, one shown at a time. General holds the name and the danger
   zone, People the sharing and Version control GitHub (both owner only), and
   Activity who is working where. A member of someone else's project sees
   Activity alone. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import GitBranch from 'lucide-react/dist/esm/icons/git-branch.mjs'
import SlidersHorizontal from 'lucide-react/dist/esm/icons/sliders-horizontal.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import X from 'lucide-react/dist/esm/icons/x.mjs'
import BookOpen from 'lucide-react/dist/esm/icons/book-open.mjs'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import { confirmDialog } from '../../lib/confirmDialog.js'
import { roleAllows } from '../../lib/projectMembership.js'
import ProjectCollaborationPanel, { COLLABORATOR_INTRO } from './ProjectCollaborationPanel.jsx'
import ProjectGitPanel from './ProjectGitPanel.jsx'
import ProjectInstructions, { KNOWLEDGE_COPY } from './ProjectInstructions.jsx'
import Button from '../ui/Button.jsx'
import './ProjectSettings.css'
import './ProjectCollaborationPanel.css'

// How long a 'Saved' note stays before it clears by itself.
export const SAVED_NOTE_MS = 2500

// Shows 'Saved' briefly: true now, false again after SAVED_NOTE_MS.
export function useSavedNote() {
  const [saved, setSaved] = useState(false)
  useEffect(() => {
    if (!saved) return undefined
    const timer = window.setTimeout(() => setSaved(false), SAVED_NOTE_MS)
    return () => window.clearTimeout(timer)
  }, [saved])
  return [saved, setSaved]
}

// Text boxes keep Escape for themselves (the Name field reverts with it), so
// it never closes the whole window over something being typed.
const TEXT_ENTRY = 'textarea, [contenteditable="true"], input:not([type="checkbox"]):not([type="radio"]):not([type="button"]):not([type="submit"])'
export function escapeClosesSettings(target) {
  return !target?.closest?.(TEXT_ENTRY)
}

// 'Memory', 'Instructions and Memory', 'Instructions, Memory and the x skill'.
function listNames(names) {
  return names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`
}

function GeneralSection({ project, onRename, onDelete }) {
  const [name, setName] = useState(project.name)
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useSavedNote()
  const [error, setError] = useState('')
  const [confirming, setConfirming] = useState(false)
  const [deleting, setDeleting] = useState(false)
  useEffect(() => { if (!saving) setName(project.name) }, [project.name, saving])

  async function saveName() {
    const next = name.trim()
    if (!onRename || saving || !next || next === project.name) { setName(project.name); return }
    setSaving(true); setError(''); setSaved(false)
    try {
      await onRename(next)
      setSaved(true)
    } catch (cause) {
      setError(cause?.message || 'Could not rename this project.')
    } finally { setSaving(false) }
  }

  async function remove() {
    if (deleting) return
    setDeleting(true); setError('')
    try {
      // The shell closes the project (and this window) once it is gone, and
      // throws the server's reason when it could not delete it.
      await onDelete()
    } catch (cause) {
      setError(cause?.message || 'This project could not be deleted.')
    } finally { setDeleting(false) }
  }

  return <>
    <label className="project-settings__field">
      <span>Name</span>
      <input
        value={name}
        maxLength={256}
        readOnly={!onRename}
        disabled={saving}
        onChange={event => { setName(event.target.value); setSaved(false) }}
        onBlur={() => void saveName()}
        onKeyDown={event => {
          if (event.key === 'Enter') { event.preventDefault(); event.currentTarget.blur() }
          if (event.key === 'Escape' && name !== project.name) { event.preventDefault(); setName(project.name) }
        }}
      />
      {(saving || saved) && <small role="status">{saving ? 'Saving…' : 'Saved'}</small>}
    </label>
    {error && <p className="projects-error" role="alert">{error}</p>}

    {onDelete && <>
      <h3 className="project-settings__danger-label">Danger zone</h3>
      <div className="project-settings__danger">
        <div className="project-settings__row">
          <span>
            <strong>{confirming ? `Delete ${project.name}?` : 'Delete project'}</strong>
            <small>Removes its chats, files and artifacts. You can recover it for 7 days.</small>
          </span>
          {confirming ? (
            <span className="project-settings__confirm">
              <Button variant="outline" className="project-settings__button" disabled={deleting} onClick={() => setConfirming(false)}>Cancel</Button>
              <Button variant="outline" color="danger" className="project-settings__button" disabled={deleting} onClick={() => void remove()}>{deleting ? 'Deleting…' : 'Delete project'}</Button>
            </span>
          ) : (
            <Button variant="outline" color="danger" className="project-settings__button" onClick={() => setConfirming(true)}>Delete</Button>
          )}
        </div>
      </div>
    </>}
  </>
}

// The window's card; the default export shows it over the page.
export function ProjectSettingsCard({
  project,
  // The section to show: general, instructions, people, version-control or activity.
  section = 'general',
  onSection,
  onClose,
  onRename = null,
  onDelete = null,
  // A link member leaving the project (it asks first): People offers it.
  onLeave = null,
  // People and Version control belong to the project's own owner, not a live copy.
  canShare = true,
  // Version control: a contribution chat opens beside it.
  onOpenChat = null,
  // A member's view of someone else's project (ProjectWorkspace): Activity only.
  membership = null,
  cardRef = null,
  // Knowledge reports each editor with unsaved text: (key, name) or (key, null).
  onDirtyChange = null,
}) {
  const knowledge = { id: 'knowledge', label: 'Knowledge', Icon: BookOpen, copy: KNOWLEDGE_COPY }
  // A member works on the project like the owner: its Knowledge, and who is in it.
  const sections = membership != null ? [
    knowledge,
    { id: 'people', label: 'People', Icon: Users, copy: `Who works on ${project.name}. The owner decides who is in it.` },
  ] : [
    { id: 'general', label: 'General', Icon: SlidersHorizontal, copy: `The basics of ${project.name}.` },
    knowledge,
    ...(canShare ? [
      { id: 'people', label: 'People', Icon: Users, copy: COLLABORATOR_INTRO },
      { id: 'version-control', label: 'Version control', Icon: GitBranch, copy: `GitHub for ${project.name}. Nothing is committed or pushed on its own.` },
    ] : []),
  ]
  const current = sections.find(item => item.id === section) || sections[0]

  return (
    <section ref={cardRef} className="project-settings" role="dialog" aria-modal="true" aria-label={`${project.name} settings`} tabIndex={-1}>
      <nav className="project-settings__nav" aria-label="Settings sections">
        <div className="project-settings__nav-title">{project.name}</div>
        {sections.map(({ id, label, Icon }) => (
          <button key={id} type="button" className="project-settings__nav-item" aria-current={id === current.id ? 'page' : undefined} onClick={() => onSection(id)}>
            <Icon size={18} aria-hidden="true" /><span>{label}</span>
          </button>
        ))}
      </nav>
      <div className="project-settings__pane">
        <header className="project-settings__head">
          <div><h2>{current.label}</h2><p>{current.copy}</p></div>
          <button type="button" className="project-settings__close" aria-label="Close settings" onClick={onClose}><X size={18} aria-hidden="true" /></button>
        </header>
        <div className="project-settings__body">
          {current.id === 'general' && <GeneralSection key={project.id} project={project} onRename={onRename} onDelete={onDelete} />}
          {current.id === 'knowledge' && <ProjectInstructions key={project.id} project={project} isOwner={membership == null} readOnly={membership != null && !roleAllows(membership.role, 'editor')} onDirtyChange={onDirtyChange} />}
          {current.id === 'people' && (membership != null
            ? <MemberPeople people={membership.members || []} onLeave={onLeave} />
            : <ProjectCollaborationPanel project={project} onOpenVersionControl={() => onSection('version-control')} />)}
          {current.id === 'version-control' && <ProjectGitPanel key={project.id} project={project} onOpenChat={onOpenChat} onClose={onClose} />}
        </div>
      </div>
    </section>
  )
}

function initials(name) { return String(name || '?').replace(/^@/, '').trim().split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase() }

// A member's read-only view of who is in the project, and (for a link
// member) the way to leave it.
function MemberPeople({ people, onLeave = null }) {
  const leave = onLeave && <>
    <h3 className="project-settings__danger-label">Leave</h3>
    <div className="project-settings__danger">
      <div className="project-settings__row">
        <span>
          <strong>Leave project</strong>
          <small>Ends your access here. You’ll need a new invitation to come back.</small>
        </span>
        <Button variant="outline" color="danger" className="project-settings__button" onClick={onLeave}>Leave</Button>
      </div>
    </div>
  </>
  if (people.length === 0) return <><p className="project-collab__empty">Only you so far.</p>{leave}</>
  return (
    <>
    <div className="project-collab__claims">
      {people.map(person => (
        <div key={person.id} className="project-collab__claim">
          <span className="project-collab__avatar">{initials(person.display_name)}</span>
          <span><strong>{person.you ? `${person.display_name} · You` : person.display_name}</strong><small>{`${person.role === 'owner' ? 'Owner' : 'Member'}${person.online ? ' · online' : ''}`}</small></span>
        </div>
      ))}
    </div>
    {leave}
    </>
  )
}

// What the browser's Back does to the settings window. With nothing unsaved
// it closes at once. Otherwise the window stays (keepOpen puts its history
// entry back) and asks; it closes only if the person discards.
export function dismissSettingsFromHistory(guard, { closeNow, keepOpen, closeAfterDiscard }) {
  if (!guard?.hasUnsaved()) { closeNow(); return Promise.resolve(true) }
  keepOpen()
  return guard.confirm().then(discard => {
    if (discard) closeAfterDiscard()
    return discard
  })
}

export default function ProjectSettings(props) {
  // Window-scoped by design (PaneHost.jsx): the settings window spans the
  // whole workspace. The window host resolves to the document body.
  const windowHost = useOverlayHost('window').host
  const cardRef = useRef(null)
  // Editors holding unsaved text, by key, with the name the question uses.
  const dirtyRef = useRef(new Map())
  const onDirtyChange = useCallback((key, name, { sending = false } = {}) => {
    if (name) dirtyRef.current.set(key, { name, sending })
    else dirtyRef.current.delete(key)
  }, [])
  // Whether the window may go: true when nothing is unsaved, or once the
  // person agrees to discard it.
  const confirmLeave = useCallback(async () => {
    const entries = [...dirtyRef.current.values()]
    if (!entries.length) return true
    const discard = await confirmDialog({
      title: `Discard unsaved changes to ${listNames(entries.map(entry => entry.name))}?`,
      // A save already sent can still land after the window closes.
      message: entries.some(entry => entry.sending)
        ? 'A save is still being sent and may still finish. Anything else you typed hasn’t been saved.'
        : 'Your edits haven’t been saved.',
      confirmLabel: 'Discard',
      tone: 'danger',
    })
    if (discard) dirtyRef.current.clear()
    return discard
  }, [])
  // The browser's Back closes the window through the page around it, which
  // checks for unsaved edits and asks the same question here (leaveRef).
  const { leaveRef } = props
  useEffect(() => {
    if (!leaveRef) return undefined
    const guard = { hasUnsaved: () => dirtyRef.current.size > 0, confirm: confirmLeave }
    leaveRef.current = guard
    return () => { if (leaveRef.current === guard) leaveRef.current = null }
  }, [leaveRef, confirmLeave])
  // Closing or reloading the browser tab gets the browser's own leave
  // question while an edit is unsaved.
  useEffect(() => {
    const onBeforeUnload = event => {
      if (dirtyRef.current.size === 0) return
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => window.removeEventListener('beforeunload', onBeforeUnload)
  }, [])
  // Leaving a section or the window asks first when an edit would be lost.
  async function leave(action) {
    if (await confirmLeave()) action()
  }
  const close = () => void leave(props.onClose)
  const showSection = id => {
    if (id === props.section) return
    void leave(() => props.onSection(id))
  }
  useDialogFocus({
    containerRef: cardRef,
    initialFocusRef: cardRef,
    onClose: close,
    shouldCloseOnEscape: event => escapeClosesSettings(event.target),
  })
  return createPortal(
    <div className="project-settings__overlay" onPointerDown={event => { if (event.target === event.currentTarget) close() }}>
      <ProjectSettingsCard {...props} onClose={close} onSection={showSection} onDirtyChange={onDirtyChange} cardRef={cardRef} />
    </div>,
    windowHost,
  )
}
