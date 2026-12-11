/* A project's settings: a window over the project with its sections listed
   down the side, one shown at a time. General holds the name and the danger
   zone, People the sharing and Version control GitHub (both owner only), and
   Activity who is working where. A member of someone else's project sees
   Activity alone. */
import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import ActivityIcon from 'lucide-react/dist/esm/icons/activity.mjs'
import GitBranch from 'lucide-react/dist/esm/icons/git-branch.mjs'
import SlidersHorizontal from 'lucide-react/dist/esm/icons/sliders-horizontal.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import X from 'lucide-react/dist/esm/icons/x.mjs'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import ProjectActivity from './ProjectActivityPanel.jsx'
import ProjectCollaborationPanel, { COLLABORATOR_INTRO } from './ProjectCollaborationPanel.jsx'
import ProjectGitPanel from './ProjectGitPanel.jsx'
import './ProjectSettings.css'

function GeneralSection({ project, onRename, onDelete }) {
  const [name, setName] = useState(project.name)
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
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
      // The shell closes the project (and this window) once it is gone.
      if (await onDelete() === false) setError('This project could not be deleted.')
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
        // The window's Escape handler (useDialogFocus) reverts instead of closing while this reads 'true'.
        data-renaming={onRename && name !== project.name ? 'true' : undefined}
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
            <small>Removes its chats, files and results. You can recover it for 7 days.</small>
          </span>
          {confirming ? (
            <span className="project-settings__confirm">
              <button type="button" className="project-settings__button" disabled={deleting} onClick={() => setConfirming(false)}>Cancel</button>
              <button type="button" className="project-settings__button project-settings__button--danger is-solid" disabled={deleting} onClick={() => void remove()}>{deleting ? 'Deleting…' : 'Delete project'}</button>
            </span>
          ) : (
            <button type="button" className="project-settings__button project-settings__button--danger" onClick={() => setConfirming(true)}>Delete</button>
          )}
        </div>
      </div>
    </>}
  </>
}

// The window's card; the default export shows it over the page.
export function ProjectSettingsCard({
  project,
  // The section to show: general, people, version-control or activity.
  section = 'general',
  onSection,
  onClose,
  onRename = null,
  onDelete = null,
  // People and Version control belong to the project's own owner, not a live copy.
  canShare = true,
  // Version control: a contribution chat opens beside it.
  onOpenChat = null,
  // A member's view of someone else's project (ProjectWorkspace): Activity only.
  membership = null,
  cardRef = null,
}) {
  const activity = { id: 'activity', label: 'Activity', Icon: ActivityIcon, copy: `Who and what is working in ${project.name} right now.` }
  const sections = membership != null ? [activity] : [
    { id: 'general', label: 'General', Icon: SlidersHorizontal, copy: `The basics of ${project.name}.` },
    ...(canShare ? [
      { id: 'people', label: 'People', Icon: Users, copy: COLLABORATOR_INTRO },
      { id: 'version-control', label: 'Version control', Icon: GitBranch, copy: `GitHub for ${project.name}. Nothing is committed or pushed on its own.` },
    ] : []),
    activity,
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
          {current.id === 'people' && <ProjectCollaborationPanel project={project} onOpenVersionControl={() => onSection('version-control')} />}
          {current.id === 'activity' && <ProjectActivity project={project} membership={membership} />}
          {current.id === 'version-control' && <ProjectGitPanel key={project.id} project={project} onOpenChat={onOpenChat} onClose={onClose} />}
        </div>
      </div>
    </section>
  )
}

export default function ProjectSettings(props) {
  const cardRef = useRef(null)
  useDialogFocus({
    containerRef: cardRef,
    initialFocusRef: cardRef,
    onClose: props.onClose,
    // While the Name field holds an unsaved edit, the first Escape reverts it
    // (handled on the input) rather than closing the whole window.
    shouldCloseOnEscape: event => event.target?.dataset?.renaming !== 'true',
  })
  return createPortal(
    <div className="project-settings__overlay" onPointerDown={event => { if (event.target === event.currentTarget) props.onClose() }}>
      <ProjectSettingsCard {...props} cardRef={cardRef} />
    </div>,
    document.body,
  )
}
