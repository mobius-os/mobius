/* A project's own navigation, one component for both layouts. On desktop it
   is the project's sidebar; on a phone it is a screen of its own over the
   project's page (`overlay`), under the bar whose Back leads to it. Either way
   it is drawn with the Möbius sidebar's own rows and labels (Drawer.css), and
   steps in one level at a time (`sub`: Files, then Changes). Its header is one row the
   height of the Möbius bar (Back, the project's name and its search), so
   New chat sits where it does in the Möbius sidebar. Header and bottom row stay
   on every level; one level in, the header names it and its Back steps out (on
   a phone the bar's does, and the level carries its own title). */
import { useContext, useRef } from 'react'
import SidebarResizeHandle from '../Shell/SidebarResizeHandle.jsx'
import { DesktopSidebarContext } from '../Shell/useDesktopSidebar.js'
import './ProjectNav.css'

// One row: icon, label and a quiet count at its end. A row that opens a
// window (`popup: 'dialog'`) says so to assistive tech.
function NavRow({ item }) {
  const { label, Icon, current, end, onClick, disabled, popup, className = '' } = item
  return (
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
}

export default function ProjectNav({
  project,
  // The top: Back, the project's name and its search. A phone's stands in the
  // bar above the drawer instead.
  header = null,
  // The bottom row, where the Möbius sidebar keeps Settings.
  footer = null,
  // Rows at the top: [{ id, label, Icon, current, end, onClick, disabled, popup }].
  items,
  // The project's results, right under its rows (ProjectArtifactRows).
  artifacts = null,
  // Its pinned chats, under those.
  pinned = null,
  // Labelled groups of rows: [{ id, title, items }]; empty groups hide.
  groups = [],
  // The project's chats, below its groups.
  chats = null,
  // One level in: { title, aside, items, content }; `inside` shows it. `items`
  // are rows above the content, and `aside` ends the title's row on a phone.
  sub = null,
  inside = false,
  // A phone's drawer: { open }.
  overlay = null,
}) {
  const navRef = useRef(null)
  // On desktop the project's sidebar resizes with the Möbius sidebar's width.
  const sidebar = useContext(DesktopSidebarContext)
  const overlayOpen = !!overlay?.open

  const nav = (
    <nav
      ref={navRef}
      className={`project-nav${overlay ? ' project-nav--overlay' : ''}${inside ? ' is-in' : ''}`}
      aria-label={`${project.name} project`}
    >
      {!overlay && sidebar && (
        <SidebarResizeHandle width={sidebar.width} onWidthChange={sidebar.onWidthChange} panelRef={navRef} resizingClass="project-nav--resizing" />
      )}
      <div className="project-nav__viewport">
      {header && <div className="project-nav__header">{header}</div>}
      <div className="project-nav__track">
        <div className="project-nav__level project-nav__level--home" inert={inside || undefined} aria-hidden={inside ? 'true' : undefined}>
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
        </div>
        <div className="project-nav__level project-nav__level--in" inert={inside ? undefined : true} aria-hidden={inside ? undefined : 'true'}>
          {/* On desktop the header above names this level and steps back. */}
          {overlay && <div className="project-nav__subtitle"><h2>{sub?.title}</h2>{sub?.aside}</div>}
          {sub?.items?.map(item => <NavRow key={item.id} item={item} />)}
          {sub?.note && <p className="project-finder__hint" role="status">{sub.note}</p>}
          <div className="project-nav__sub">{sub?.content}</div>
        </div>
      </div>
      {footer && <div className="drawer__group drawer__group--bottom">{footer}</div>}
      </div>
    </nav>
  )
  if (!overlay) return nav
  return (
    <div className={`project-nav-overlay${overlayOpen ? ' is-open' : ''}`} aria-hidden={!overlayOpen} inert={!overlayOpen || undefined}>
      {nav}
    </div>
  )
}
