/* The Möbius sidebar's row: one button holding an optional leading icon, the
   title, optional trailing content (a badge or a quiet status word) and, when
   `status` is passed, the fixed-width status column that keeps every marker
   in one line. The sidebar, a project's chats and a member's chats all draw
   their rows through it, so a row looks and reads the same everywhere; each
   list keeps its own gestures by passing ordinary button props.

   The styles are the sidebar's own (`.drawer__item*` in Drawer/Drawer.css,
   which the shell loads before any list renders). */
import { forwardRef } from 'react'

const ListRow = forwardRef(function ListRow({
  label,
  active = false,
  leading = null,
  trailing = null,
  // Undefined draws no status column; anything else (null included) keeps it,
  // so a list whose rows can show a marker stays aligned while none does.
  status,
  className = '',
  labelClassName = '',
  ...buttonProps
}, ref) {
  return (
    <button
      ref={ref}
      type="button"
      className={`drawer__item${className ? ` ${className}` : ''}${active ? ' drawer__item--active' : ''}`}
      aria-current={active ? 'page' : undefined}
      {...buttonProps}
    >
      {leading}
      <span className={`drawer__item-text${labelClassName ? ` ${labelClassName}` : ''}`}>{label}</span>
      {trailing}
      {status !== undefined && <span className="drawer__status-slot">{status}</span>}
    </button>
  )
})

export default ListRow
