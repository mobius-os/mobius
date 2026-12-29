import { useCallback, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Plus, Folder } from '@openai/apps-sdk-ui/components/Icon'
import AtSign from 'lucide-react/dist/esm/icons/at-sign.mjs'
import Brain from 'lucide-react/dist/esm/icons/brain.mjs'
import Check from 'lucide-react/dist/esm/icons/check.mjs'
import ChevronDown from 'lucide-react/dist/esm/icons/chevron-down.mjs'
import Copy from 'lucide-react/dist/esm/icons/copy.mjs'
import Download from 'lucide-react/dist/esm/icons/download.mjs'
import FolderGit2 from 'lucide-react/dist/esm/icons/folder-git-2.mjs'
import Layers from 'lucide-react/dist/esm/icons/layers.mjs'
import Link2 from 'lucide-react/dist/esm/icons/link-2.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import X from 'lucide-react/dist/esm/icons/x.mjs'
import { api, jsonOrThrow } from '../../api/client.js'
import { projectKnowledge } from '../../api/projectKnowledge.js'
import { projectQueries } from '../../hooks/queries.js'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import { useMobiusAccountSummary } from '../../hooks/mobiusAccountQueries.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import AppIcon from '../AppIcon.jsx'
import { defaultProjectName, globalProjectTemplates, projectTypeKind, shortTypeName } from '../../lib/projectTypes.js'
import ProjectIdentityIcon from './ProjectIdentityIcon.jsx'
import ProjectTypeIcon from './ProjectTypeIcon.jsx'
import { BackLink } from './BackLink.jsx'
import useMenuKeys from './useMenuKeys.js'
import { useDownloadedTemplate, useProjectTypeDownloads } from './useProjectTypeDownloads.js'
import { AppConsentRequest } from '../AppCanvas/AppConsentPanel.jsx'
import Upload from 'lucide-react/dist/esm/icons/upload.mjs'
import { entriesFromFolder, entriesFromZip, prepareImport, takeChosenFiles } from '../../lib/projectImportFiles.js'
import { inviteHandle } from '../../lib/mobiusAccount.js'
import { inviteToNewProject } from '../../lib/newProjectInvites.js'
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import { errorText } from '../../lib/errorText.js'
import Button from '../ui/Button.jsx'
import '../ui/Switch.css'
import './ProjectCreateMenu.css'
import './ProjectNewDialog.css'

const FALLBACK_TEMPLATES = [{
  key: 'blank',
  name: 'Blank project',
  description: 'Start with an empty folder.',
}]

export default function ProjectCreateMenu({
  templates,
  onCreate,
  onImportGithub,
  onImportSource,
  onImportFiles,
  // Says something after the window has closed.
  onNotice = null,
  // Opens Settings on the Möbius account, where signing in and the @handle are.
  onOpenAccount = null,
  // Given the function that opens New project, for another button that does.
  openRef,
  className = '',
  label = 'Create project',
}) {
  // The New project dialog is a document-wide modal, like the drawer's install sheet.
  const windowHost = useOverlayHost('window').host
  const [open, setOpen] = useState(false)
  const [busyKey, setBusyKey] = useState(null)
  const [error, setError] = useState('')
  const [view, setView] = useState('types')
  const [importOpen, setImportOpen] = useState(false)
  const closeImport = useCallback(() => setImportOpen(false), [])
  const importRef = useRef(null)
  const { menuRef: importMenuRef, onKeyDown: onImportKeyDown } = useMenuKeys(importOpen, closeImport)
  // Shown as it mounts, before useMenuKeys puts focus in it.
  const showImportMenu = useCallback(node => { importMenuRef.current = node; node?.showPopover() }, [importMenuRef])
  const [repository, setRepository] = useState('')
  const [projectName, setProjectName] = useState('')
  // Import from computer: the prepared files and upload progress.
  const [picked, setPicked] = useState(null)
  const [progress, setProgress] = useState(null)
  const folderInputRef = useRef(null)
  const zipInputRef = useRef(null)
  const sourcesQuery = projectQueries.importSources.useQuery(open && view === 'sources')
  const sources = sourcesQuery.data
  const sourcesLoading = sourcesQuery.isFetching
  const cardRef = useRef(null)
  const triggerRef = useRef(null)
  const firstItemRef = useRef(null)
  const nameInputRef = useRef(null)
  const availableTemplates = useMemo(
    () => globalProjectTemplates(templates?.length ? templates : FALLBACK_TEMPLATES),
    [templates],
  )

  const downloads = useProjectTypeDownloads(availableTemplates)
  const coreTemplates = availableTemplates.filter(template => template.source_app_id == null)
  // One order by app, so a type keeps its place once its app is installed.
  const appTypes = [...availableTemplates.filter(template => template.source_app_id != null), ...downloads]
    .sort((a, b) => String(a.source_app_name || '').localeCompare(String(b.source_app_name || '')))

  // New project: name, type and who works on it, chosen together.
  const [templateKey, setTemplateKey] = useState('')
  const [newName, setNewName] = useState('')
  const [sharing, setSharing] = useState('private')
  const [handles, setHandles] = useState([])
  const [handleDraft, setHandleDraft] = useState('')
  const [wantLink, setWantLink] = useState(false)
  // General memory is the owner's own, so a project made with others starts
  // without it, whatever is chosen here.
  const [generalMemory, setGeneralMemory] = useState(true)
  // Once the project exists and invitations went out: who was invited (with
  // delivery), what failed, and the private link.
  const [summary, setSummary] = useState(null)
  const [copied, setCopied] = useState(false)
  // 'creating' while the project is made, 'inviting' while invitations go out.
  const [phase, setPhase] = useState(null)
  const downloadedTemplate = useDownloadedTemplate(templateKey, availableTemplates)
  const selectedDownload = downloads.find(download => download.key === templateKey) || null
  const selectedTemplate = selectedDownload ? null
    : availableTemplates.find(template => template.key === templateKey) || downloadedTemplate || availableTemplates[0]
  const selectedType = selectedDownload || selectedTemplate
  // The download whose access request is wanted: once installed it asks at
  // once, and Not now puts it off.
  const [askingKey, setAskingKey] = useState('')
  const asking = view === 'types' && selectedDownload?.state === 'needs-access' && askingKey === selectedDownload.key

  // The send-by-handle route refuses every handle when this Möbius has no
  // @handle of its own or isn't signed in to a Möbius account, so adding
  // people by handle would create the project and then fail every invitation.
  // In those two predictable cases offer only the private invite link, which
  // needs neither. Other states (loading, unavailable) leave the handle field
  // in place and let the server have the final say.
  const account = useMobiusAccountSummary()
  const signedIn = account.status === 'linked' || account.status === 'managed'
  const handleInviteBlock = account.status === 'signed_out'
    ? 'signed_out'
    : signedIn && !account.handle
      ? 'no_handle'
      : null

  function openDialog() {
    setOpen(true); setView('types'); setError(''); setSummary(null); setCopied(false)
    setTemplateKey(''); setAskingKey(''); setNewName(''); setSharing('private'); setHandles([]); setHandleDraft(''); setWantLink(false); setGeneralMemory(true); setImportOpen(false)
  }
  function closeDialog() {
    if (busyKey) return
    setOpen(false)
  }
  useImperativeHandle(openRef, () => openDialog)
  // A press outside the open Import menu closes only the menu.
  function pressOverlay(event) {
    if (importOpen) { if (!importRef.current.contains(event.target)) closeImport() }
    else if (event.target === event.currentTarget) closeDialog()
  }
  useDialogFocus({ open, containerRef: cardRef, initialFocusRef: nameInputRef, restoreFocusRef: triggerRef, onClose: importOpen ? closeImport : closeDialog })
  // Each screen replaces the one before it, focused control included: going on
  // focuses the new screen's first control, and going back the control that
  // opened the screen just left (its `data-opens`). An open Import menu goes
  // with its screen, also when a finished install replaces it.
  const screen = summary ? 'summary' : asking ? 'access' : view
  const shownScreenRef = useRef(null)
  useLayoutEffect(() => {
    const left = shownScreenRef.current
    shownScreenRef.current = open ? screen : null
    if (!open || !left || left === screen) return
    closeImport()
    const opener = cardRef.current.querySelector(`[data-opens~="${left}"]:not(:disabled)`)
    const target = opener || firstItemRef.current || cardRef.current
    target.focus({ preventScroll: true })
    target.scrollIntoView({ block: 'nearest' })
  }, [open, screen, closeImport])

  // A typed @handle, normalised, or null with the reason shown when it isn't one.
  function checkedHandle(raw) {
    const { handle, error: problem } = inviteHandle(raw, account.handle)
    if (problem) setError(problem)
    return handle || null
  }

  function addHandle(raw = handleDraft) {
    const clean = checkedHandle(raw)
    if (!clean) return
    setError('')
    setHandles(current => (current.includes(clean) ? current : [...current, clean]))
    setHandleDraft('')
  }

  // Runs once a project is made and before it opens, so its first chat already
  // follows the choice. The project exists by then, so a choice that did not
  // save is said, not thrown: trying again would make a second one.
  const keepingMemory = wanted => async project => {
    if (wanted) return
    try {
      await jsonOrThrow(await projectKnowledge.setGeneralMemory(project.id, false), 'Could not save this')
    } catch {
      onNotice?.(`General memory is still on for ${project.name}. Turn it off on the project’s Memory page.`, { variant: 'error' })
    }
  }

  async function createProject(event) {
    event?.preventDefault()
    if (selectedDownload) { continueDownload(selectedDownload); return }
    if (busyKey || !selectedTemplate) return
    // A handle still in the box counts, but only once it is a real @handle:
    // nothing is created while the box holds something that is not.
    // Handle invitations are offered only when this Möbius can actually send
    // them; otherwise the box is hidden and nothing by handle is attempted.
    const byHandle = sharing === 'team' && !handleInviteBlock
    const draft = byHandle && handleDraft.trim() ? checkedHandle(handleDraft) : null
    if (byHandle && handleDraft.trim() && !draft) return
    const pending = byHandle ? (draft ? [...new Set([...handles, draft])] : handles) : []
    const inviting = sharing === 'team' && (pending.length > 0 || wantLink)
    setBusyKey(selectedTemplate.key)
    setPhase('creating')
    setError('')
    try {
      const project = await onCreate?.(selectedTemplate, { name: newName.trim() || null, beforeOpen: keepingMemory(generalMemory && sharing === 'private') })
      if (!inviting || !project?.id) { setOpen(false); return }
      setPhase('inviting')
      const { invited, failed, link } = await inviteToNewProject(api.projects, project.id, { handles: pending, wantLink })
      setSummary({ name: project.name, invited, failed, link })
    } catch (cause) {
      setError(errorText(cause, 'Could not create that project.'))
    } finally {
      setBusyKey(null)
      setPhase(null)
    }
  }

  // Get, Try again or Review access: the next step toward a type not usable yet.
  function continueDownload(download) {
    if (download.state !== 'missing' && download.state !== 'needs-access') return
    setAskingKey(download.key)
    if (download.state === 'missing') void download.get()
  }

  async function copyLink() {
    try { await navigator.clipboard.writeText(summary.link); setCopied(true) }
    catch { setError('Copy failed. Select the link and copy it manually.') }
  }

  async function importRepository(event) {
    event.preventDefault()
    if (busyKey || !repository.trim()) return
    setBusyKey('github')
    setError('')
    try {
      await onImportGithub?.({
        repository: repository.trim(),
        name: projectName.trim() || null,
        beforeOpen: keepingMemory(generalMemory),
      })
      setOpen(false)
      setView('types')
      setRepository('')
      setProjectName('')
    } catch (cause) {
      setError(errorText(cause, cause?.status === 422 ? 'That isn’t a GitHub repository. Write it as owner/repository.' : 'Could not import that repository.'))
    } finally {
      setBusyKey(null)
    }
  }

  async function pickFolder(event) {
    const list = takeChosenFiles(event.target)
    if (!list.length) {
      setPicked(null)
      setError('No files were received from that folder. If your computer asked for permission, allow it and try again.')
      return
    }
    setError('')
    const prepared = prepareImport(entriesFromFolder(list))
    setPicked({ ...prepared, source: `${prepared.rootName} folder` })
    setProjectName(prepared.rootName)
  }

  async function pickZip(event) {
    const [file] = takeChosenFiles(event.target)
    if (!file) return
    setError('')
    try {
      const fallback = file.name.replace(/\.zip$/i, '') || 'Imported project'
      const prepared = prepareImport(entriesFromZip(await file.arrayBuffer()), fallback)
      setPicked({ ...prepared, source: file.name })
      setProjectName(prepared.rootName)
    } catch (cause) {
      setPicked(null)
      setError(cause?.message || 'Could not read that file.')
    }
  }

  async function importPicked(event) {
    event.preventDefault()
    if (busyKey || !picked || picked.problem) return
    setBusyKey('computer')
    setError('')
    setProgress({ done: 0, total: picked.files.length })
    try {
      await onImportFiles?.({
        name: projectName.trim() || picked.rootName,
        files: picked.files,
        beforeOpen: keepingMemory(generalMemory),
        onProgress: done => setProgress({ done, total: picked.files.length }),
      })
      setOpen(false)
      setView('types')
      setPicked(null)
      setProjectName('')
    } catch (cause) {
      setError(errorText(cause, 'Could not import those files.'))
    } finally {
      setBusyKey(null)
      setProgress(null)
    }
  }

  function openSources() {
    setView('sources')
    setError('')
    if (view === 'sources') void sourcesQuery.refetch()
  }

  async function importSource(source) {
    if (busyKey || sources?.management !== 'linked') return
    const key = source.kind === 'artifact'
      ? `artifact:${source.catalog_app_id}:${source.id}`
      : `${source.kind}:${source.id}`
    setBusyKey(key)
    setError('')
    try {
      await onImportSource?.(source, { beforeOpen: keepingMemory(generalMemory) })
      setOpen(false)
      setView('types')
    } catch (cause) {
      setError(errorText(cause, 'Could not import that work.'))
    } finally {
      setBusyKey(null)
    }
  }

  const artifactSources = sources?.management === 'linked' && Array.isArray(sources?.artifacts) ? sources.artifacts : []
  const appSources = sources?.management === 'linked' && Array.isArray(sources?.apps) ? sources.apps : []

  const typeIcon = (type, size) => <ProjectIdentityIcon project={{ kind: projectTypeKind(type) }} size={size} />
  const typeCard = template => {
    const aboutId = template.description ? `project-new-about-${template.key}` : undefined
    const needsDownload = template.state === 'missing' || template.state === 'installing'
    return <button
      key={template.key}
      type="button"
      role="radio"
      aria-checked={selectedType?.key === template.key}
      aria-label={[template.name, template.source_app_name, needsDownload && 'needs a download'].filter(Boolean).join(' · ')}
      aria-describedby={aboutId}
      className="project-new__type"
      disabled={busyKey != null}
      onClick={() => setTemplateKey(template.key)}
    >
      {typeIcon(template, 40)}
      <span>{shortTypeName(template)}</span>
      {needsDownload && <Download className="project-new__download" size={12} strokeWidth={2.25} aria-hidden="true" />}
      {aboutId && <span id={aboutId} hidden>{template.description}</span>}
    </button>
  }
  const aboutType = !selectedDownload
    ? [downloadedTemplate && selectedTemplate === downloadedTemplate ? 'Ready to use' : selectedTemplate?.source_app_name, selectedTemplate?.description].filter(Boolean).join(' · ')
    : selectedDownload.state === 'missing' ? `${selectedDownload.description} Needs the ${selectedDownload.source_app_name} app.`
      : selectedDownload.state === 'installing' ? `Getting the ${selectedDownload.source_app_name} app…`
        : selectedDownload.state === 'needs-access' ? `${selectedDownload.source_app_name} is installed. Allow its access to start projects with it.`
          : `Getting ${selectedDownload.source_app_name} ready…`
  const downloadAction = selectedDownload && ({
    missing: selectedDownload.error ? 'Try again' : `Get ${selectedDownload.source_app_name}`,
    installing: 'Installing…',
    'needs-access': 'Review access',
    checking: 'Getting ready…',
  })[selectedDownload.state]
  const importChoices = [
    onImportGithub && { id: 'github', Icon: FolderGit2, label: 'From GitHub', choose: () => setView('github') },
    onImportFiles && { id: 'computer', Icon: Upload, label: 'From your computer', choose: () => { setView('computer'); setPicked(null); setProjectName('') } },
    onImportSource && { id: 'sources', Icon: Layers, label: 'Existing work', choose: openSources },
  ].filter(Boolean)
  const memoryRow = shared => <div className="project-new__check">
    <Brain size={18} aria-hidden="true" />
    <span id="project-new-memory-label">General memory <small>{shared ? 'Always off when you invite people.' : generalMemory ? 'Agents also use what Möbius knows about you.' : 'Agents use only what’s in this project.'}</small></span>
    <Switch className="settings-switch" aria-labelledby="project-new-memory-label" checked={generalMemory && !shared} disabled={busyKey != null || shared} onCheckedChange={setGeneralMemory} />
  </div>
  // An imported project starts private, whoever New project was set to invite.
  const importMemory = <div className="project-new__options">{memoryRow(false)}</div>
  // An import under way keeps its screen: its progress and its answer belong there.
  const back = view === 'types' ? null : {
    to: 'New project',
    ref: view === 'sources' ? firstItemRef : null,
    disabled: busyKey != null,
    onClick: () => { setView('types'); setError(''); setPicked(null) },
  }

  const createView = asking ? (
    <AppConsentRequest
      key={selectedDownload.appId}
      appId={selectedDownload.appId}
      appName={selectedDownload.source_app_name}
      request={selectedDownload.request}
      titleId="project-new-title"
      onDecline={() => setAskingKey('')}
    />
  ) : summary ? (
    <div className="project-new__summary" role="status">
      <span className="project-new__done" aria-hidden="true"><Check size={20} /></span>
      <h3>{summary.name} is ready</h3>
      {summary.invited.some(row => row.delivery === 'delivered') && <p>Invited {summary.invited.filter(row => row.delivery === 'delivered').map(row => `@${row.handle}`).join(', ')}. They’ll get a notification in their Möbius.</p>}
      {summary.invited.filter(row => row.delivery === 'unconfirmed').map(row => <p key={`unconfirmed-${row.handle}`} className="project-new__failed">Couldn’t confirm @{row.handle} received it. The invitation may still have arrived, so it stays under Pending invitations — revoke it from People in the project’s settings if they don’t see it.</p>)}
      {summary.link && <>
        <p>Send this private link to someone. It works once and expires in 7 days.</p>
        <div className="project-new__link">
          <input className="m-input" readOnly value={summary.link} aria-label="Invitation link" onFocus={event => event.currentTarget.select()} />
          <Button size="lg" className="project-new__primary" onClick={copyLink}>{copied ? <><Check size={14} /> Copied</> : <><Copy size={14} /> Copy link</>}</Button>
        </div>
      </>}
      {summary.failed.map((row, index) => <p key={index} className="project-new__failed">{row.handle ? `@${row.handle}: ` : ''}{row.message}</p>)}
      <small>You can manage people any time from People in the project’s settings.</small>
      <div className="project-new__actions"><Button size="lg" className="project-new__primary" onClick={() => setOpen(false)}>Done</Button></div>
    </div>
  ) : (
    <form className="project-new__form" onSubmit={createProject}>
      <div className="project-new__name">
        {typeIcon(selectedType, 44)}
        <input ref={nameInputRef} className="m-input" aria-label="Name" value={newName} maxLength={256} placeholder={defaultProjectName(selectedType)} disabled={busyKey != null} onChange={event => setNewName(event.target.value)} />
      </div>

      <div className="project-new__group">
        <div className="project-new__types" role="radiogroup" aria-label="Project type">
          {coreTemplates.map(typeCard)}
          {appTypes.map(typeCard)}
        </div>
        {selectedType && <p className="project-new__about" aria-live="polite">{aboutType}</p>}
      </div>

      <div className="project-new__options">
        <div className="project-new__check">
          <Users size={18} aria-hidden="true" />
          <span id="project-new-sharing-label">Invite people <small>{sharing === 'team' ? 'They can see and edit everything in it. Your own chats stay private unless you share them, but facts agents save from them to Memory don’t.' : 'Only you for now. You can share it later.'}</small></span>
          <Switch className="settings-switch" aria-labelledby="project-new-sharing-label" checked={sharing === 'team'} disabled={busyKey != null} onCheckedChange={on => { setSharing(on ? 'team' : 'private'); setError('') }} />
        </div>
        {sharing === 'team' && (
          <div className="project-new__invite">
            {handleInviteBlock
              ? <p className="project-new__notice" role="note">
                {handleInviteBlock === 'no_handle' ? 'To invite people by @handle, choose yours in ' : 'To invite people by @handle, sign in to your Möbius account in '}
                {onOpenAccount
                  ? <button type="button" disabled={busyKey != null} onClick={() => { setOpen(false); onOpenAccount() }}>Settings › Accounts › Möbius</button>
                  : 'Settings › Accounts › Möbius'}. You can still create a private invite link below.
              </p>
              : <div className="m-input-box project-new__handles" onClick={event => event.currentTarget.querySelector('input')?.focus()}>
                <AtSign size={15} aria-hidden="true" />
                {handles.map(handle => (
                  <span key={handle} className="project-new__chip">@{handle}<button type="button" aria-label={`Remove @${handle}`} onClick={() => setHandles(current => current.filter(item => item !== handle))}><X size={12} /></button></span>
                ))}
                <input
                  value={handleDraft}
                  placeholder={handles.length ? 'Add another' : 'Add people by their Möbius @handle'}
                  aria-label="Collaborator @handle"
                  autoCapitalize="none" autoCorrect="off" spellCheck={false} maxLength={40}
                  disabled={busyKey != null}
                  onChange={event => setHandleDraft(event.target.value)}
                  onKeyDown={event => {
                    if (['Enter', ',', ' ', 'Tab'].includes(event.key) && handleDraft.trim()) { event.preventDefault(); addHandle() }
                    if (event.key === 'Backspace' && !handleDraft && handles.length) setHandles(current => current.slice(0, -1))
                  }}
                  onBlur={() => { if (handleDraft.trim()) addHandle() }}
                />
              </div>}
            <div className="project-new__check">
              <Link2 size={15} aria-hidden="true" />
              <span id="project-new-link-label">{handleInviteBlock ? 'Create' : 'Also create'} a private invite link <small>For someone without Möbius. Works once and expires in 7 days. Their chats here use your AI subscription.</small></span>
              <Switch className="settings-switch" aria-labelledby="project-new-link-label" checked={wantLink} disabled={busyKey != null} onCheckedChange={setWantLink} />
            </div>
          </div>
        )}
        {memoryRow(sharing === 'team')}
      </div>

      {(error || selectedDownload?.error) && <p role="alert" className="project-new__error">{error || selectedDownload.error}</p>}
      <div className="project-new__actions">
        {importChoices.length > 0 && <div ref={importRef} className="project-new__import">
          <button type="button" data-opens={importChoices.map(choice => choice.id).join(' ')} aria-haspopup="menu" aria-expanded={importOpen} disabled={busyKey != null} onClick={() => setImportOpen(value => !value)}>Import <ChevronDown size={16} aria-hidden="true" /></button>
          {importOpen && <div ref={showImportMenu} popover="manual" className="m-menu" role="menu" aria-label="Import" onKeyDown={onImportKeyDown}>
            {importChoices.map(({ id, Icon, label: name, choose }) => (
              <button key={id} type="button" role="menuitem" className="m-menu__row" onClick={() => { closeImport(); setError(''); choose() }}><Icon size={18} aria-hidden="true" />{name}</button>
            ))}
          </div>}
        </div>}
        <Button type="submit" size="lg" className="project-new__primary" data-opens="access" disabled={busyKey != null || !selectedType || selectedDownload?.state === 'installing' || selectedDownload?.state === 'checking'}>
          {downloadAction || (busyKey
            ? (phase === 'inviting' ? 'Inviting…' : 'Creating…')
            : sharing === 'team' && ((!handleInviteBlock && (handles.length || handleDraft.trim())) || wantLink) ? 'Create and invite' : 'Create project')}
        </Button>
      </div>
    </form>
  )

  return (
    <div className={`project-create-menu ${className}`.trim()}>
      <Button
        ref={triggerRef}
        size="lg"
        data-project-create-trigger=""
        aria-label={label}
        title={label}
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={openDialog}
      >
        <Plus width={20} height={20} aria-hidden="true" /><span>New project</span>
      </Button>
      {open && createPortal(
        <div className="project-new__overlay" onPointerDown={pressOverlay}>
          <section ref={cardRef} className="project-new" role="dialog" aria-modal="true" aria-labelledby="project-new-title" tabIndex={-1}>
            <header className="project-new__head" data-access={asking ? '' : undefined}>
              {/* The access request brings its own title. */}
              {!asking && (
                <div className="project-new__heading">
                  {back && <BackLink {...back} />}
                  <h2 id="project-new-title">{view === 'types' ? (summary ? 'Project created' : 'New project') : view === 'sources' ? 'Add existing work' : view === 'computer' ? 'Import from your computer' : 'Import from GitHub'}</h2>
                </div>
              )}
              <button type="button" className="project-new__close" aria-label="Close" disabled={busyKey != null} onClick={closeDialog}><X size={18} /></button>
            </header>
            <div className="project-new__body">
              {view === 'types' ? createView : <div className="project-create-menu__popover project-new__legacy">{view === 'sources' ? <div className="project-create-menu__sources">
            <p className="project-create-menu__privacy">Apps, websites and LaTeX documents not yet in Projects. Your existing work stays in place.</p>
            {importMemory}
            {sourcesLoading ? <p className="project-create-menu__state" role="status">Loading your work…</p> : (
              <div className="project-create-menu__source-list">
                {artifactSources.length > 0 && <>
                  <h3>Websites & documents</h3>
                  {artifactSources.map(source => <button key={`artifact:${source.catalog_app_id}:${source.id}`} type="button" disabled={busyKey != null} onClick={() => void importSource(source)}>
                    <span className="project-create-menu__icon" aria-hidden="true"><ProjectTypeIcon value={{ kind: source.template_kind }} size={19} /></span>
                    <span><strong>{busyKey === `artifact:${source.catalog_app_id}:${source.id}` ? 'Adding…' : source.name}</strong><small>{source.description || 'Manage existing builder work'}</small></span>
                  </button>)}
                </>}
                {appSources.length > 0 && <>
                  <h3>Apps</h3>
                  {appSources.map(source => <button key={`app:${source.id}`} type="button" disabled={busyKey != null} onClick={() => void importSource(source)}>
                    <AppIcon item={source} label={source.name} className="project-create-menu__icon" />
                    <span><strong>{busyKey === `app:${source.id}` ? 'Adding…' : source.name}</strong><small>{source.description || 'Manage the installed app'}</small></span>
                  </button>)}
                </>}
                {!sourcesLoading && artifactSources.length === 0 && appSources.length === 0 && !error && !sourcesQuery.error && <p className="project-create-menu__state">{sources?.management === 'linked' ? 'Nothing to add. Work already in Projects and apps installed from the Store aren’t listed here.' : 'You can add existing work once Möbius has finished updating.'}</p>}
              </div>
            )}
          </div> : view === 'computer' ? <form className="project-create-menu__import" onSubmit={importPicked}>
            <div className="project-create-menu__pick">
              <Button ref={firstItemRef} size="lg" variant="outline" disabled={busyKey != null} onClick={() => folderInputRef.current?.click()}><Folder width={16} height={16} aria-hidden="true" /> Choose a folder</Button>
              <Button size="lg" variant="outline" disabled={busyKey != null} onClick={() => zipInputRef.current?.click()}><Upload width={16} height={16} aria-hidden="true" /> Choose a .zip file</Button>
              <input ref={folderInputRef} type="file" hidden multiple webkitdirectory="" directory="" onChange={pickFolder} />
              <input ref={zipInputRef} type="file" hidden accept=".zip,application/zip" onChange={pickZip} />
            </div>
            {picked && (
              <p className={`project-create-menu__picked${picked.problem ? ' project-create-menu__picked--problem' : ''}`} role="status">
                <strong>{picked.source}</strong>
                <span>{picked.problem || `${picked.files.length.toLocaleString()} ${picked.files.length === 1 ? 'file' : 'files'} · ${picked.bytes < 1048576 ? `${Math.max(1, Math.ceil(picked.bytes / 1024))} KB` : `${(picked.bytes / 1048576).toFixed(1)} MB`}${picked.ignored ? ` · ${picked.ignored} skipped (.git, node_modules, system files)` : ''}`}</span>
              </p>
            )}
            {picked && !picked.problem && <label>Project name
              <input className="m-input" value={projectName} onChange={event => setProjectName(event.target.value)} placeholder={picked.rootName} maxLength={256} disabled={busyKey != null} />
            </label>}
            {progress && <div className="project-create-menu__progress" role="progressbar" aria-valuemin={0} aria-valuemax={progress.total} aria-valuenow={progress.done} aria-label="Import progress"><span style={{ width: `${progress.total ? (progress.done / progress.total) * 100 : 0}%` }} /></div>}
            {importMemory}
            <p className="project-create-menu__privacy">Files are copied into a new private project. Nothing on your computer changes.</p>
            <Button type="submit" size="lg" block disabled={busyKey != null || !picked || !!picked.problem}>{progress ? `Importing ${progress.done} of ${progress.total}…` : 'Import project'}</Button>
          </form> : <form className="project-create-menu__import" onSubmit={importRepository}>
            <label>Repository
              <input ref={firstItemRef} className="m-input" value={repository} onChange={event => setRepository(event.target.value)} placeholder="owner/repository" autoComplete="off" disabled={busyKey != null} />
            </label>
            <label>Project name <span>optional</span>
              <input className="m-input" value={projectName} onChange={event => setProjectName(event.target.value)} placeholder="Uses the repository name" maxLength={256} disabled={busyKey != null} />
            </label>
            {importMemory}
            <p className="project-create-menu__privacy">Imports a private local copy. Nothing is pushed or published.</p>
            <Button type="submit" size="lg" block disabled={busyKey != null || !repository.trim()}>{busyKey ? 'Importing…' : 'Import repository'}</Button>
          </form>}</div>}
              {!(view === 'types' && !summary) && (error || (view === 'sources' && sourcesQuery.error)) && <div role="alert" className="project-create-menu__error"><p>{error || errorText(sourcesQuery.error, 'Couldn’t load your existing work.')}</p>{view === 'sources' && <Button size="sm" variant="outline" onClick={() => void openSources()}>Try again</Button>}</div>}
            </div>
          </section>
        </div>,
        windowHost,
      )}
    </div>
  )
}
