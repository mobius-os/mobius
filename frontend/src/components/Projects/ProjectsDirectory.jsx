import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Check, PinFilled, Search, X } from '@openai/apps-sdk-ui/components/Icon'
import ArrowUpDown from 'lucide-react/dist/esm/icons/arrow-up-down.mjs'
import PinOff from 'lucide-react/dist/esm/icons/pin-off.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import Button from '../ui/Button.jsx'
import ProjectCreateMenu from './ProjectCreateMenu.jsx'
import ProjectActions from './ProjectActions.jsx'
import ProjectIdentityIcon from './ProjectIdentityIcon.jsx'
import ProjectTypeIcon from './ProjectTypeIcon.jsx'
import ProjectInvitations from './ProjectInvitations.jsx'
import { parseApiTimestamp } from '../../lib/dateTimeFormat.js'
import { formatProjectDate } from '../../lib/relativeTime.js'
import { listedProjectChats } from '../../lib/projectChats.js'
import { confirmDialog } from '../../lib/confirmDialog.js'
import useMenuKeys from './useMenuKeys.js'
import usePopoverDismiss from './usePopoverDismiss.js'
// The page title and each row's name and line are Möbius Settings' own.
import '../SettingsView/SettingsPage.css'
import './Projects.css'

const SORTS = [
  { key: 'name', label: 'Name' },
  { key: 'created', label: 'Date created' },
  { key: 'activity', label: 'Recent activity' },
]
const SORT_STORAGE_KEY = 'mobius.projects.sort'

function readSort() {
  try {
    const saved = localStorage.getItem(SORT_STORAGE_KEY)
    return SORTS.some(sort => sort.key === saved) ? saved : 'activity'
  } catch { return 'activity' }
}

function stampOf(value) {
  const time = parseApiTimestamp(value)
  return Number.isFinite(time) ? time : 0
}

// Pinned projects lead every ordering; the chosen sort orders the rest.
function sortProjects(projects, sort) {
  const compare = {
    activity: (a, b) => stampOf(b.updated_at) - stampOf(a.updated_at),
    created: (a, b) => stampOf(b.created_at) - stampOf(a.created_at),
    name: (a, b) => String(a.name || '').localeCompare(String(b.name || ''), undefined, { sensitivity: 'base' }),
  }[sort]
  return [...projects].sort((a, b) => (Boolean(b.pinned_at) - Boolean(a.pinned_at)) || compare(a, b))
}

// Pinned projects come first under their own heading; the rest follow in the
// chosen order, headed Recent when ordered by activity.
function directorySections(projects, sort) {
  const pinned = projects.filter(project => project.pinned_at)
  const rest = projects.filter(project => !project.pinned_at)
  if (!pinned.length) return [{ id: 'all', title: '', projects: rest }]
  return [
    { id: 'pinned', title: 'Pinned', projects: pinned },
    rest.length && { id: 'rest', title: sort === 'activity' ? 'Recent' : 'Other projects', projects: rest },
  ].filter(Boolean)
}

// The Projects launcher: Pinned and Recent, two columns of rows, with search,
// sort and creation controls. `liveStates` maps a project id to 'needs' or
// 'working', built in the shell from the drawer's own chat rows so the live
// line reads one fresh source rather than the projects list's chats, which is
// not refetched when a chat is created in another tab. For the same reason
// each row counts its chats as the project's sidebar lists them, with the
// drawer's live rows (`liveChatById`) and pins (`pinnedChatIds`) over them.
export default function ProjectsDirectory({
  projects,
  liveStates = null,
  liveChatById = null,
  pinnedChatIds = null,
  templates,
  status,
  onRetry,
  onOpen,
  onCreate,
  onImportGithub,
  onImportSource,
  onImportFiles,
  onNotice,
  onRename,
  onColor,
  onPin,
  onDelete,
  onOpenRemote,
  onOpenAccount,
}) {
  const openCreateRef = useRef(null)
  const [query, setQuery] = useState('')
  const [sort, setSort] = useState(readSort)
  const visible = useMemo(() => sortProjects(projects.filter(project =>
    [project.name, project.template?.name, project.template?.source_app_name].filter(Boolean)
      .join(' ').toLocaleLowerCase().includes(query.trim().toLocaleLowerCase())), sort), [projects, query, sort])

  function chooseSort(next) {
    setSort(next)
    try { localStorage.setItem(SORT_STORAGE_KEY, next) } catch { /* private mode */ }
  }

  function clearSearch() {
    setQuery('')
  }

  return (
    <section className="projects-directory" aria-label="Projects">
      <div className="projects-directory__scroll">
        <div className="projects-directory__page">
          <header className="projects-directory__header">
            <div className="projects-directory__heading">
              <h1 className="settings-subhead__title">Projects</h1>
              <p>Everything you're making or keeping, with its chats, files and people.</p>
            </div>
            <div className="projects-directory__actions">
              {projects.length > 0 && (
                <label className="m-input-box projects-directory__search">
                  <Search width={17} height={17} aria-hidden="true" />
                  <input
                    type="search"
                    aria-label="Find a project"
                    placeholder="Search projects…"
                    value={query}
                    onChange={event => setQuery(event.target.value)}
                    onKeyDown={event => { if (event.key === 'Escape') clearSearch() }}
                  />
                  {query && (
                    <button type="button" className="projects-directory__search-close" aria-label="Clear search" onMouseDown={event => event.preventDefault()} onClick={clearSearch}>
                      <X width={15} height={15} aria-hidden="true" />
                    </button>
                  )}
                </label>
              )}
              {projects.length > 1 && <ProjectSortMenu sort={sort} onChange={chooseSort} />}
              <ProjectCreateMenu openRef={openCreateRef} onOpenAccount={onOpenAccount} templates={templates} onCreate={onCreate} onImportGithub={onImportGithub} onImportSource={onImportSource} onImportFiles={onImportFiles} onNotice={onNotice} className="projects-add-menu" />
            </div>
          </header>
          <ProjectInvitations onOpenRemote={onOpenRemote} />
          {status === 'loading' ? (
            <p className="projects-empty" role="status">Loading projects…</p>
          ) : status === 'error' ? (
            <div className="projects-empty" role="alert">
              <p>Projects are unavailable.</p>
              <Button onClick={onRetry}>Try again</Button>
            </div>
          ) : projects.length === 0 ? (
            <div className="projects-empty">
              <ProjectTypeIcon value="blank" size={42} strokeWidth={1.4} aria-hidden="true" />
              <h2>A place to make something.</h2><p>Start with a template, then use project chats to shape it. Files and artifacts stay together.</p>
              <Button onClick={() => openCreateRef.current?.()}>Create a project</Button>
            </div>
          ) : visible.length === 0 ? (
            <div className="projects-empty"><p>No projects match “{query}”.</p><Button variant="outline" onClick={() => setQuery('')}>Clear search</Button></div>
          ) : (
            directorySections(visible, sort).map(section => (
              <section key={section.id} className="projects-directory__section" aria-label={section.title || 'Projects'}>
                {section.title && <h2 className="drawer__label drawer__label--section projects-directory__label">{section.title}</h2>}
                <div className="projects-collection projects-collection--rows">
                  {section.projects.map(project => (
                    <ProjectDirectoryRow
                      key={project.id}
                      project={project}
                      sort={sort}
                      live={liveStates?.get(String(project.id)) ?? null}
                      chatCount={listedProjectChats(project.chats, liveChatById, pinnedChatIds).length}
                      onOpen={onOpen}
                      onRename={onRename}
                      onColor={onColor}
                      onPin={onPin}
                      onDelete={onDelete}
                    />
                  ))}
                </div>
              </section>
            ))
          )}
        </div>
      </div>
    </section>
  )
}

function ProjectSortMenu({ sort, onChange }) {
  const [open, setOpen] = useState(false)
  const rootRef = useRef(null)
  const close = useCallback(() => setOpen(false), [])
  usePopoverDismiss(open, rootRef, close)
  const { menuRef, onKeyDown } = useMenuKeys(open, close)

  return (
    <div ref={rootRef} className="projects-sort">
      <button type="button" className="projects-directory__tool" aria-label="Sort projects" title="Sort" aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen(value => !value)}>
        <ArrowUpDown width={19} height={19} strokeWidth={1.8} aria-hidden="true" />
      </button>
      {open && (
        <div ref={menuRef} className="projects-sort__menu" role="menu" aria-label="Sort by" onKeyDown={onKeyDown}>
          <div className="projects-sort__heading">Sort by</div>
          {SORTS.map(option => (
            <button key={option.key} type="button" role="menuitemradio" aria-checked={sort === option.key} onClick={() => { onChange(option.key); setOpen(false) }}>
              <span>{option.label}</span>
              {sort === option.key && <Check width={16} height={16} aria-hidden="true" />}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

// "Website · 26 chats · edited 3 Nov 2026" (or "created …" when sorted that
// way). A phone's row keeps only what fits calmly: "26 chats · 3 Nov 2026".
function projectSummary(project, sort, chats) {
  const when = formatProjectDate(sort === 'created' ? project.created_at : project.updated_at)
  const rest = [
    chats ? `${chats} chat${chats === 1 ? '' : 's'}` : '',
    when ? <Fragment key="when"><span className="projects-collection__more">{sort === 'created' ? 'created ' : 'edited '}</span>{when}</Fragment> : '',
  ].filter(Boolean)
  const type = project.template?.name
  return <>
    {type && <span className="projects-collection__more">{type}{rest.length > 0 && ' · '}</span>}
    {rest[0]}{rest.length > 1 && <> · {rest[1]}</>}
  </>
}

function ProjectDirectoryRow({ project, sort, live = null, chatCount = 0, onOpen, onRename, onColor, onPin, onDelete }) {
  const [renaming, setRenaming] = useState(false)
  const [value, setValue] = useState(project.name)
  const [busy, setBusy] = useState(false)
  const [unpinning, setUnpinning] = useState(false)
  const [error, setError] = useState('')
  const [deleting, setDeleting] = useState(false)
  const [deleteError, setDeleteError] = useState('')
  const rowRef = useRef(null)
  const inputRef = useRef(null)

  useEffect(() => {
    if (!renaming) setValue(project.name)
  }, [project.name, renaming])

  useEffect(() => {
    if (!renaming) return undefined
    const frame = requestAnimationFrame(() => inputRef.current?.select())
    return () => cancelAnimationFrame(frame)
  }, [renaming])

  async function save(event) {
    event.preventDefault()
    const next = value.trim()
    if (!next || next === project.name) {
      setValue(project.name)
      setRenaming(false)
      return
    }
    setBusy(true)
    setError('')
    try {
      await onRename?.(project, next)
      setRenaming(false)
    } catch (cause) {
      setError(cause?.message || 'Could not rename this project.')
      requestAnimationFrame(() => inputRef.current?.focus())
    } finally {
      setBusy(false)
    }
  }

  // The row says that a delete is running and why one failed: by then the
  // person may be anywhere on the page, so nothing opens or takes focus.
  async function remove() {
    if (!(await confirmDialog({ title: `Delete “${project.name}”?`, message: 'Files and chats can be recovered for 7 days.', confirmLabel: 'Delete', tone: 'danger' }))) return
    setDeleting(true); setDeleteError('')
    try {
      if (await onDelete?.(project) === false) setDeleteError('This project could not be deleted.')
    } catch (cause) {
      setDeleteError(cause?.message || 'This project could not be deleted.')
    } finally { setDeleting(false) }
  }

  return (
    <div ref={rowRef} className="projects-collection__row">
      {renaming ? (
        <form className="projects-collection__rename" onSubmit={save}>
          <ProjectIdentityIcon project={project} size={36} />
          <label>
            <span className="sr-only">Project name</span>
            <input ref={inputRef} className="m-input" value={value} maxLength={256} disabled={busy} onChange={event => setValue(event.target.value)} onKeyDown={event => {
              if (event.key !== 'Escape' || busy) return
              setValue(project.name)
              setRenaming(false)
            }} />
            {error && <small role="alert">{error}</small>}
          </label>
          <Button type="submit" size="sm" disabled={busy || !value.trim()}>Save</Button>
          <Button size="sm" variant="outline" disabled={busy} onClick={() => { setValue(project.name); setRenaming(false) }}>Cancel</Button>
        </form>
      ) : (
        <button type="button" className="projects-collection__main" onClick={() => onOpen(project)}>
          <ProjectIdentityIcon project={project} size={44} />
          <span className="projects-collection__copy">
            <span className="projects-collection__title"><strong className="settings-item__title">{project.name}</strong>{project.shared && <Users className="projects-collection__shared" size={14} role="img" aria-label="Shared" />}</span>
            {deleting ? (
              <small className="settings-item__sub">Deleting…</small>
            ) : live === 'working' ? (
              <small className="settings-item__sub projects-collection__live projects-collection__live--working"><span className="projects-collection__dot" aria-hidden="true" />Working</small>
            ) : live === 'needs' ? (
              <small className="settings-item__sub projects-collection__live projects-collection__live--needs"><span className="projects-collection__dot" aria-hidden="true" />Needs you</small>
            ) : (
              <small className="settings-item__sub">{projectSummary(project, sort, chatCount)}</small>
            )}
          </span>
        </button>
      )}
      {!renaming && (
        <ProjectActions
          project={project}
          contextTargetRef={rowRef}
          onRename={() => setRenaming(true)}
          onColor={onColor}
          onPin={onPin}
          deleting={deleting}
          onDelete={() => void remove()}
        />
      )}
      {!renaming && project.pinned_at && (
        <button
          type="button"
          className="projects-collection__pin"
          aria-label={`Unpin ${project.name}`}
          title="Unpin"
          disabled={unpinning || !onPin}
          onClick={async () => {
            setUnpinning(true)
            try { await onPin?.(project, false) } catch { /* the card simply stays pinned */ } finally { setUnpinning(false) }
          }}
        >
          <PinFilled className="projects-collection__pin-on" width={17} height={17} aria-hidden="true" />
          <PinOff className="projects-collection__pin-off" size={17} strokeWidth={2} aria-hidden="true" />
        </button>
      )}
      {!renaming && deleteError && <p className="projects-collection__failed" role="alert">{deleteError}</p>}
    </div>
  )
}
