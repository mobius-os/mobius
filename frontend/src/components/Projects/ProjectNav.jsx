/* A project's own navigation, one component for both layouts. On desktop it
   is the project's sidebar; on a phone it is a drawer over the project
   (`overlay`: a scrim, swipe left or Escape to close). Either way it is drawn
   with the Möbius sidebar's own rows and labels (Drawer.css), and steps in one
   level at a time (`sub`: Files, then Changes), with Back to the level above. Its header is one
   row the height of the Möbius bar (back to All projects, the project's icon
   and name, and Settings at its end), so New chat sits where it does in the Möbius sidebar. */
import { useContext, useEffect, useRef } from 'react'
import { ChevronLeft } from '@openai/apps-sdk-ui/components/Icon'
import X from 'lucide-react/dist/esm/icons/x.mjs'
import ProjectIdentityIcon from './ProjectIdentityIcon.jsx'
import SidebarResizeHandle from '../Shell/SidebarResizeHandle.jsx'
import { DesktopSidebarContext } from '../Shell/useDesktopSidebar.js'
import './ProjectNav.css'

// One row: icon, label and a quiet count at its end. A row that opens a
// window (`popup: 'dialog'`) says so to assistive tech. A row with `onClose`
// (an open item on a phone) has a close button at its end.
function NavRow({ item }) {
  const { label, Icon, current, end, onClick, onClose, disabled, popup, className = '' } = item
  const row = (
    <button
      type="button"
      className={`drawer__item project-nav__row${className ? ` ${className}` : ''}${current ? ' drawer__item--active' : ''}`}
      aria-current={current ? 'page' : undefined}
      aria-haspopup={popup}
      disabled={disabled}
      onClick={onClick}
    >
      {Icon && <span className="drawer__item-icon" aria-hidden="true"><Icon width="1em" height="1em" className="navigation-action-icon" /></span>}
      <span className="drawer__item-text">{label}</span>
      {end != null && end !== '' && <span className="drawer__item-count">{end}</span>}
    </button>
  )
  if (!onClose) return row
  return (
    <div className="drawer__row">
      {row}
      <button type="button" className="project-nav__close" aria-label={`Close ${label}`} title="Close" onClick={onClose}>
        <X width={16} height={16} aria-hidden="true" />
      </button>
    </div>
  )
}

export default function ProjectNav({
  project,
  // The name, or the rename field while renaming.
  title,
  onAllProjects = null,
  // What that button says: a link member's tab leaves the project instead.
  allProjectsLabel = 'All projects',
  // An icon button at the header's end, beside the name.
  headerAction = null,
  // The bottom row, where the Möbius sidebar keeps Settings.
  footer = null,
  // Rows at the top: [{ id, label, Icon, current, end, onClick, onClose, disabled, popup }].
  items,
  // The project's results, right under its rows (ProjectArtifactRows).
  artifacts = null,
  // Its pinned chats, under those.
  pinned = null,
  // Labelled groups of rows: [{ id, title, items }]; empty groups hide.
  groups = [],
  // The project's chats, below its groups.
  chats = null,
  // One level in: { title, backLabel, onBack, aside, content }; `inside` shows it.
  sub = null,
  inside = false,
  // A phone's drawer: { open, onClose }.
  overlay = null,
}) {
  const touchRef = useRef(null)
  const navRef = useRef(null)
  // On desktop the project's sidebar resizes with the Möbius sidebar's width.
  const sidebar = useContext(DesktopSidebarContext)
  const onCloseRef = useRef(overlay?.onClose)
  onCloseRef.current = overlay?.onClose
  const overlayOpen = !!overlay?.open
  useEffect(() => {
    if (!overlayOpen) return undefined
    // An Escape something in front already used (the finder's search, a
    // dialog) closes only that.
    const onKey = event => { if (event.key === 'Escape' && !event.defaultPrevented) onCloseRef.current?.() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [overlayOpen])

  const nav = (
    <nav
      ref={navRef}
      className={`project-nav${overlay ? ' project-nav--overlay' : ''}${inside ? ' is-in' : ''}`}
      aria-label={`${project.name} project`}
      {...(overlay ? {
        onTouchStart: event => { touchRef.current = event.touches[0]?.clientX ?? null },
        onTouchEnd: event => {
          const start = touchRef.current
          touchRef.current = null
          if (start != null && start - (event.changedTouches[0]?.clientX ?? start) > 70) overlay.onClose()
        },
      } : {})}
    >
      {!overlay && sidebar && (
        <SidebarResizeHandle width={sidebar.width} onWidthChange={sidebar.onWidthChange} panelRef={navRef} resizingClass="project-nav--resizing" />
      )}
      <div className="project-nav__viewport">
      <div className="project-nav__track">
        <div className="project-nav__level project-nav__level--home" inert={inside || undefined} aria-hidden={inside ? 'true' : undefined}>
          <div className="project-nav__header">
            {onAllProjects && (
              <button type="button" className="project-nav__icon project-nav__home" aria-label={allProjectsLabel} title={allProjectsLabel} onClick={onAllProjects}>
                <ChevronLeft width={18} height={18} aria-hidden="true" />
              </button>
            )}
            <ProjectIdentityIcon project={project} size={30} />
            <div className="project-nav__name">{title}</div>
            {headerAction}
          </div>
          <div className="project-nav__scroll">
            {items.map(item => <NavRow key={item.id} item={item} />)}
            {artifacts}
            {pinned}
            {groups.filter(group => group.items.length).map(group => (
              <section key={group.id} className="project-nav__group" aria-label={group.title}>
                <h3 className="drawer__label">{group.title}</h3>
                {group.items.map(item => <NavRow key={item.id} item={item} />)}
              </section>
            ))}
            {chats}
          </div>
          {footer && <div className="drawer__group drawer__group--bottom">{footer}</div>}
        </div>
        <div className="project-nav__level project-nav__level--in" inert={inside ? undefined : true} aria-hidden={inside ? undefined : 'true'}>
          <div className="project-nav__top">
            <button type="button" className="project-nav__back" onClick={sub?.onBack}>
              <ChevronLeft width={18} height={18} aria-hidden="true" /><span>{sub?.backLabel || project.name}</span>
            </button>
          </div>
          <div className="project-nav__subtitle"><h2>{sub?.title || ''}</h2>{sub?.aside}</div>
          <div className="project-nav__sub">{sub?.content}</div>
        </div>
      </div>
      </div>
    </nav>
  )
  if (!overlay) return nav
  return (
    <div className={`project-nav-overlay${overlayOpen ? ' is-open' : ''}`} aria-hidden={!overlayOpen} inert={!overlayOpen || undefined}>
      <button type="button" className="project-nav-overlay__scrim" tabIndex={-1} aria-label="Close project menu" onClick={overlay.onClose} />
      {nav}
    </div>
  )
}
