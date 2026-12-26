/* @mobius/ui layout: the frame of an app (AppShell, AppHeader, BottomNavigation)
   and the blocks inside it (PageHeader, ContentContainer, Section, Stack, Grid,
   SplitPane, Toolbar). */
import { forwardRef, useRef } from 'react'
import { ChevronLeft } from '@openai/apps-sdk-ui/components/Icon'
import { cx, rovingKeyDown } from './internal.js'
import { ToastProvider } from './feedback.jsx'

/* The app's root (it also holds the toast region, so useToast works inside): full height, the theme's page colour and font, a body that
   scrolls under a sticky header, and room for a bottom navigation. `width` is
   the column its header and content share: "read" (760px, default), "wide"
   (1100px) or "full". `bodyRef` is the scrolling body. */
export const AppShell = forwardRef(function AppShell({ header, bottomNav, width = 'read', children, className, bodyClassName, bodyRef, ...rest }, ref) {
  return (
    <ToastProvider>
      <div ref={ref} className={cx('m-app', className)} data-width={width === 'read' ? undefined : width} data-bottom-nav={bottomNav ? '' : undefined} {...rest}>
        {header}
        <main ref={bodyRef} className={cx('m-app__body', bodyClassName)}>{children}</main>
        {bottomNav}
      </div>
    </ToastProvider>
  )
})

/* The one header every app uses: 16px edge, a 34px icon slot, 12px to the
   title, title 18/24. Actions move to their own row when the frame is narrow,
   so the title is never squeezed to "Int…". Children (tabs, a search field)
   sit in a row below and stay in place while the content scrolls.
   A screen inside the app gives `back` instead of a title: a link named after
   the screen it returns to, as in Settings. Its own title is a
   <PageHeader large> at the top of the content. */
export function AppHeader({ title, subtitle, icon, actions, back, children, className, as: Title = 'h1', ...rest }) {
  return (
    <header className={cx('m-app-header', className)} data-back={back ? '' : undefined} {...rest}>
      {back ? (
        <div className="m-app-header__lead">
          <button ref={back.ref} type="button" className="m-back" aria-label={`Back to ${back.label}`} onClick={back.onClick}>
            <ChevronLeft aria-hidden="true" /><span>{back.label}</span>
          </button>
        </div>
      ) : <div className="m-app-header__lead">
        {icon ? <span className="m-app-header__icon" aria-hidden="true">{icon}</span> : null}
        <div className="m-app-header__titles">
          <Title className="m-app-header__title" title={typeof title === 'string' ? title : undefined}>{title}</Title>
          {subtitle ? <p className="m-app-header__subtitle">{subtitle}</p> : null}
        </div>
      </div>}
      {actions ? <div className="m-app-header__actions">{actions}</div> : null}
      {children ? <div className="m-app-header__below">{children}</div> : null}
    </header>
  )
}

/* A title inside the content. `large` is the title of a screen opened from
   another one, under AppHeader's `back`; `icon` stands beside it, no tile. */
export function PageHeader({ title, description, actions, icon, large, className, as: Title = large ? 'h1' : 'h2', ...rest }) {
  return (
    <div className={cx('m-page-header', className)} data-large={large ? '' : undefined} {...rest}>
      <div className="m-page-header__titles">
        <Title className="m-page-header__title">{icon ? <span className="m-page-header__icon" aria-hidden="true">{icon}</span> : null}{title}</Title>
        {description ? <p className="m-page-header__description">{description}</p> : null}
      </div>
      {actions ? <div className="m-page-header__actions">{actions}</div> : null}
    </div>
  )
}

/* The column of AppShell's `width`, or its own when `width` is given. Edge
   padding follows the frame: 16px to 520px, 24px above. */
export function ContentContainer({ width, className, children, ...rest }) {
  return <div className={cx('m-container', className)} data-width={width} {...rest}>{children}</div>
}

export function Section({ title, description, actions, children, className, ...rest }) {
  return (
    <section className={cx('m-section', className)} {...rest}>
      {title || description || actions ? (
        <div className="m-section__head">
          <div className="m-section__titles">
            {title ? <h3 className="m-section__title">{title}</h3> : null}
            {description ? <p className="m-section__description">{description}</p> : null}
          </div>
          {actions ? <div className="m-section__actions">{actions}</div> : null}
        </div>
      ) : null}
      {children}
    </section>
  )
}

const GAP = { 0: '0px', 1: 'var(--m-space-1, 4px)', 2: 'var(--m-space-2, 8px)', 3: 'var(--m-space-3, 12px)', 4: 'var(--m-space-4, 16px)', 5: 'var(--m-space-5, 20px)', 6: 'var(--m-space-6, 24px)', 8: 'var(--m-space-8, 32px)' }

/* gap is a step of the space scale (1 = 4px … 8 = 32px), never a raw number. */
export function Stack({ direction = 'column', gap = 3, align, justify, className, style, children, as: Tag = 'div', ...rest }) {
  return (
    <Tag
      className={cx('m-stack', className)}
      data-direction={direction === 'row' ? 'row' : undefined}
      style={{ '--m-stack-gap': GAP[gap] ?? GAP[3], alignItems: align, justifyContent: justify, ...style }}
      {...rest}
    >{children}</Tag>
  )
}

export function Grid({ min = 160, gap = 3, className, style, children, ...rest }) {
  return <div className={cx('m-grid', className)} style={{ '--m-grid-min': `${min}px`, '--m-grid-gap': GAP[gap] ?? GAP[3], ...style }} {...rest}>{children}</div>
}

/* Side list + main view. In a narrow frame only one shows: `show` says which. */
export function SplitPane({ side, children, show = 'main', sideWidth = 320, className, style, ...rest }) {
  return (
    <div className={cx('m-split', className)} data-show={show} style={{ '--m-split-side': `${sideWidth}px`, ...style }} {...rest}>
      <div className="m-split__side">{side}</div>
      <div className="m-split__main">{children}</div>
    </div>
  )
}

export function Toolbar({ children, className, label, ...rest }) {
  return <div role={label ? 'group' : undefined} aria-label={label} className={cx('m-toolbar', className)} {...rest}>{children}</div>
}
Toolbar.Spacer = function ToolbarSpacer() { return <span className="m-toolbar__spacer" /> }

/* items: [{ id, label, icon }]. Arrow keys move between items. */
export function BottomNavigation({ items, value, onChange, label = 'Sections', className, ...rest }) {
  const refs = useRef([])
  return (
    <nav className={cx('m-bottom-nav', className)} aria-label={label}
      onKeyDown={(e) => rovingKeyDown(e, refs.current)} {...rest}>
      {items.map((item, i) => (
        <button key={item.id} type="button" ref={(el) => { refs.current[i] = el }}
          className="m-bottom-nav__item" aria-current={item.id === value ? 'page' : undefined}
          onClick={() => onChange?.(item.id)}>
          {item.icon}
          <span>{item.label}</span>
        </button>
      ))}
    </nav>
  )
}
