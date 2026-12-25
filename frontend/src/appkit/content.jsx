/* @mobius/ui content: Card, List, ListRow, AppIcon, Badge, StatusIndicator. */
import { forwardRef, useState } from 'react'
import { ChevronRight } from '@openai/apps-sdk-ui/components/Icon'
import { cx } from './internal.js'

/* A card is a quiet surface. With onClick it is one button (whole card is
   the target); `selected` marks the chosen one with fill plus edge. */
export const Card = forwardRef(function Card({ title, children, onClick, selected, variant, className, as, ...rest }, ref) {
  const Tag = as || (onClick ? 'button' : 'div')
  return (
    <Tag ref={ref} type={Tag === 'button' ? 'button' : undefined} onClick={onClick}
      className={cx('m-card', className)} data-interactive={onClick ? '' : undefined}
      data-selected={selected ? '' : undefined} aria-pressed={onClick && selected !== undefined ? !!selected : undefined}
      data-variant={variant} {...rest}>
      {title ? <h3 className="m-card__title">{title}</h3> : null}
      {typeof children === 'string' ? <p className="m-card__body">{children}</p> : children}
    </Tag>
  )
})

/* inset: rows inside one bordered surface with hairlines between them. */
export function List({ children, inset, label, className, ...rest }) {
  return <ul className={cx('m-list', className)} data-inset={inset ? '' : undefined} aria-label={label} {...rest}>{children}</ul>
}

/* One row of a list: lead (icon/avatar), title, subtitle, trail (meta,
   badge, switch). With onClick or href it is a single target; `chevron`
   says it opens something. Long titles end in … unless `wrap`. `action` is a
   control of its own beside the row (Sign in, Remove), outside its target. */
export const ListRow = forwardRef(function ListRow(
  { title, subtitle, lead, trail, chevron, action, onClick, href, selected, current, disabled, wrap, className, ...rest },
  ref,
) {
  const Tag = href ? 'a' : onClick ? 'button' : 'div'
  // As with a Button link: without an address and a handler it opens nothing.
  const inactiveLink = Tag === 'a' && !!disabled
  const interactive = Tag !== 'div' && !inactiveLink
  return (
    <li data-action={action ? '' : undefined}>
      <Tag ref={ref} href={inactiveLink ? undefined : href} role={inactiveLink ? 'link' : undefined}
        type={Tag === 'button' ? 'button' : undefined} onClick={inactiveLink ? undefined : onClick}
        disabled={Tag === 'button' ? disabled : undefined} aria-disabled={Tag !== 'button' && disabled ? 'true' : undefined}
        aria-current={current ? 'true' : undefined} data-selected={selected ? '' : undefined}
        data-interactive={interactive ? '' : undefined} data-wrap={wrap ? '' : undefined}
        className={cx('m-row', className)} {...rest}>
        {lead ? <span className="m-row__lead">{lead}</span> : null}
        <span className="m-row__text">
          <span className="m-row__title">{title}</span>
          {subtitle ? <span className="m-row__subtitle">{subtitle}</span> : null}
        </span>
        {trail || chevron ? (
          <span className="m-row__trail">{trail}{chevron ? <ChevronRight className="m-row__chevron" aria-hidden="true" /> : null}</span>
        ) : null}
      </Tag>
      {action ? <span className="m-row__action">{action}</span> : null}
    </li>
  )
})

function initials(name) {
  return String(name ?? '').trim().split(/\s+/).slice(0, 2).map((w) => w[0]?.toUpperCase() || '').join('')
}

/* An icon that does not load falls back to the app's initials. */
export function AppIcon({ src, name, size = 40, className }) {
  const [broken, setBroken] = useState(null)
  return (
    <span className={cx('m-app-icon', className)} style={{ '--m-app-icon': `${size}px` }} aria-hidden={!name} role={name ? 'img' : undefined} aria-label={name}>
      {src && broken !== src ? <img src={src} alt="" onError={() => setBroken(src)} /> : initials(name)}
    </span>
  )
}

/* tone: neutral (default) | count (accent, for unread numbers) | success | warning | danger */
export function Badge({ tone, children, className, ...rest }) {
  return <span className={cx('m-badge', className)} data-tone={tone} {...rest}>{children}</span>
}

/* state: idle | running | waiting | success | error. Always a word with the
   dot, so the state never rests on colour alone. Waiting is a plain dot. */
const STATE_LABEL = { idle: 'Idle', running: 'Running', waiting: 'Waiting', success: 'Done', error: 'Failed' }
export function StatusIndicator({ state = 'idle', label, className }) {
  return (
    <span className={cx('m-status', className)} data-state={state}>
      <span className="m-status__dot" aria-hidden="true" />
      <span>{label ?? STATE_LABEL[state] ?? state}</span>
    </span>
  )
}
