/* @mobius/ui content: Card, List, ListRow, Avatar, AppIcon, Badge,
   StatusIndicator, Divider, Table, CodeBlock, FilePreview. */
import { Children, forwardRef, useState } from 'react'
import { Check, ChevronRight, Copy, FileDocument } from '@openai/apps-sdk-ui/components/Icon'
import { cx } from './internal.js'

/* A card is a quiet surface. With onClick it is one button (whole card is
   the target); `selected` marks the chosen one with fill plus edge. Content
   with words of its own is one text block, so a value or a bold word in it
   stays in the sentence. */
export const Card = forwardRef(function Card({ title, children, onClick, selected, disabled, variant, className, as, ...rest }, ref) {
  const Tag = as || (onClick ? 'button' : 'div')
  // As with a Button link: a disabled one has no address to open.
  const inactiveLink = Tag === 'a' && !!disabled
  const parts = Children.toArray(children).filter((part) => part !== '')
  const words = parts.filter((part) => typeof part !== 'object')
  const Body = words.length === parts.length ? 'p' : 'div'
  return (
    <Tag ref={ref} type={Tag === 'button' ? 'button' : undefined} onClick={disabled ? undefined : onClick}
      disabled={Tag === 'button' ? disabled : undefined} aria-disabled={Tag !== 'button' && disabled ? 'true' : undefined}
      className={cx('m-card', className)} data-interactive={onClick ? '' : undefined}
      data-selected={selected ? '' : undefined} aria-pressed={onClick && selected !== undefined ? !!selected : undefined}
      data-variant={variant} {...rest} {...(inactiveLink ? { href: undefined, role: 'link' } : null)}>
      {title ? <h3 className="m-card__title">{title}</h3> : null}
      {words.length ? <Body className="m-card__body">{children}</Body> : children}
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
        aria-current={current ? 'true' : undefined} aria-pressed={Tag === 'button' && !rest.role && selected !== undefined ? !!selected : undefined} data-selected={selected ? '' : undefined}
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

/* By whole characters as people see them, so an emoji is not cut in half. */
const letters = typeof Intl !== 'undefined' && Intl.Segmenter ? new Intl.Segmenter() : null
function firstLetter(word) {
  return (letters ? letters.segment(word)[Symbol.iterator]().next().value?.segment : [...word][0]) || ''
}
function initials(name) {
  return String(name ?? '').trim().split(/\s+/).slice(0, 2).map((w) => firstLetter(w).toUpperCase()).join('')
}

/* A picture that does not load gives way to what stands in for it. */
function usePicture(src) {
  const [broken, setBroken] = useState(null)
  return src && broken !== src ? <img src={src} alt="" onError={() => setBroken(src)} /> : null
}

export function Avatar({ name, src, size = 32, className, style, ...rest }) {
  const picture = usePicture(src)
  return (
    <span className={cx('m-avatar', className)} style={{ '--m-avatar': `${size}px`, ...style }} role="img" aria-label={name} {...rest}>
      {picture || initials(name)}
    </span>
  )
}

export function AppIcon({ src, name, size = 40, className, style, ...rest }) {
  const picture = usePicture(src)
  return (
    <span className={cx('m-app-icon', className)} style={{ '--m-app-icon': `${size}px`, ...style }} aria-hidden={!name} role={name ? 'img' : undefined} aria-label={name} {...rest}>
      {picture || initials(name)}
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
export function StatusIndicator({ state = 'idle', label, className, ...rest }) {
  return (
    <span className={cx('m-status', className)} data-state={state} {...rest}>
      <span className="m-status__dot" aria-hidden="true" />
      <span>{label ?? STATE_LABEL[state] ?? state}</span>
    </span>
  )
}

export function Divider({ orientation = 'horizontal', className, ...rest }) {
  return orientation === 'vertical'
    ? <span role="separator" aria-orientation="vertical" className={cx('m-divider', className)} data-orientation="vertical" {...rest} />
    : <hr className={cx('m-divider', className)} {...rest} />
}

/* columns: [{ key, label, numeric, render(row) }], rows: [{ id, …}] */
export function Table({ columns, rows, caption, empty = 'Nothing here yet.', className, ...rest }) {
  return (
    <div className={cx('m-table-wrap', className)} tabIndex={0} role="region" aria-label={caption || 'Table'} {...rest}>
      <table className="m-table">
        {caption ? <caption className="m-visually-hidden">{caption}</caption> : null}
        <thead><tr>{columns.map((c) => <th key={c.key} scope="col" data-numeric={c.numeric ? '' : undefined}>{c.label}</th>)}</tr></thead>
        <tbody>
          {rows.length ? rows.map((row, i) => (
            <tr key={row.id ?? i}>
              {columns.map((c) => <td key={c.key} data-numeric={c.numeric ? '' : undefined}>{c.render ? c.render(row) : row[c.key]}</td>)}
            </tr>
          )) : <tr><td colSpan={columns.length} style={{ color: 'var(--muted)' }}>{empty}</td></tr>}
        </tbody>
      </table>
    </div>
  )
}

export function CodeBlock({ code, language, title, copy = true, className, ...rest }) {
  const [copied, setCopied] = useState(false)
  const doCopy = async () => {
    // The app's frame may not write to the clipboard itself: the shell does it.
    const shell = window.mobius?.clipboard
    let done = false
    try { done = shell ? await shell.writeText(code) : (await navigator.clipboard.writeText(code), true) } catch { done = false }
    if (!done) return
    setCopied(true)
    setTimeout(() => setCopied(false), 1600)
  }
  return (
    <figure className={cx('m-code', className)} {...rest}>
      {title || language || copy ? (
        <figcaption className="m-code__head">
          <span>{title || language}</span>
          {copy ? (
            <button type="button" className="m-btn" data-variant="ghost" data-size="sm" onClick={doCopy} aria-live="polite">
              {copied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}{copied ? 'Copied' : 'Copy'}
            </button>
          ) : null}
        </figcaption>
      ) : null}
      <pre tabIndex={0}><code data-language={language}>{code}</code></pre>
    </figure>
  )
}

function formatSize(bytes) {
  if (bytes == null) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

/* A file as one row: thumbnail (image), its extension or a plain file mark,
   name, size and an action slot (Open, Download, Remove) that takes a line of
   its own when the row is narrow. */
export function FilePreview({ name, size, src, meta, actions, className, ...rest }) {
  const ext = /[^.]\.([^.\s]+)$/.exec(name || '')?.[1].slice(0, 4)
  const isImage = /\.(png|jpe?g|gif|webp|avif|svg)$/i.test(name || '')
  const picture = usePicture(isImage ? src : null)
  return (
    <div className={cx('m-file', className)} {...rest}>
      <span className="m-file__thumb" aria-hidden="true">{picture || ext || <FileDocument />}</span>
      <span className="m-file__text">
        <span className="m-file__name" title={name}>{name}</span>
        <span className="m-file__meta">{[formatSize(size), meta].filter(Boolean).join(' · ')}</span>
      </span>
      {actions ? <span className="m-file__actions">{actions}</span> : null}
    </div>
  )
}
