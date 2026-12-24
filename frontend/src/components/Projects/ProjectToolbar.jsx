/* The one bar over an open file or artifact (see ProjectToolbar.css): the
   file's views on the left, what you can do with it on the right. */
import { useCallback, useId, useRef, useState } from 'react'
import Check from 'lucide-react/dist/esm/icons/check.mjs'
import Ellipsis from 'lucide-react/dist/esm/icons/ellipsis.mjs'
import useMenuKeys from './useMenuKeys.js'
import usePopoverDismiss from './usePopoverDismiss.js'
import './ProjectToolbar.css'

export default function ProjectToolbar({ children }) {
  return <header className="project-toolbar"><div className="project-toolbar__row">{children}</div></header>
}

// One button of the bar. With an `Icon` alone its `label` is its tooltip and
// accessible name; with children they are its text. `action` marks something
// it does, rather than a view it shows. An `href` makes it a link.
export function ToolbarButton({ label, Icon, action = false, className, children, ...rest }) {
  const Tag = rest.href ? 'a' : 'button'
  const names = ['project-toolbar__button']
  if (!children) names.push('project-toolbar__button--icon')
  if (action) names.push('project-toolbar__button--action')
  if (className) names.push(className)
  return (
    <Tag {...(rest.href ? {} : { type: 'button' })} className={names.join(' ')} aria-label={label} title={label} {...rest}>
      {Icon && <Icon size={15} aria-hidden="true" />}
      {children}
    </Tag>
  )
}

// A bar's actions: icons where there is room, one ••• menu where there is not.
// { id, label, Icon, onClick, disabled } or { id, label, Icon, href, … }. `inMenu`
// marks one whose own button elsewhere in the bar gives way on a narrow bar, so
// only the menu draws it here; `checked` a choice, on or off; `stay` one that is
// pressed more than once, which leaves the menu open.
export function ToolbarActions({ actions }) {
  const [open, setOpen] = useState(false)
  const rootRef = useRef(null)
  const menuId = useId()
  const close = useCallback(() => setOpen(false), [])
  usePopoverDismiss(open, rootRef, close)
  const { menuRef, onKeyDown } = useMenuKeys(open, close)
  if (!actions.length) return null
  return (
    <>
      {actions.filter(action => !action.inMenu).map(({ id, ...action }) => <ToolbarButton key={id} className="project-toolbar__wide" {...action} />)}
      <div className="project-toolbar__menu" ref={rootRef}>
        <ToolbarButton label="More actions" Icon={Ellipsis} aria-haspopup="menu" aria-expanded={open} aria-controls={open ? menuId : undefined} onClick={() => setOpen(value => !value)} />
        {open && (
          <div className="m-menu" id={menuId} ref={menuRef} role="menu" aria-label="More actions" onKeyDown={onKeyDown}>
            {actions.map(({ id, label, Icon, onClick, inMenu, checked, stay, ...rest }) => {
              const Tag = rest.href ? 'a' : 'button'
              const choice = checked === undefined ? { role: 'menuitem' } : { role: 'menuitemradio', 'aria-checked': checked }
              return (
                <Tag key={id} {...(rest.href ? {} : { type: 'button' })} className="m-menu__row" {...choice} tabIndex={-1} onClick={() => { if (!stay) close(); onClick?.() }} {...rest}>
                  <Icon size={16} aria-hidden="true" /> {label}
                  {checked && <Check className="project-toolbar__check" size={16} aria-hidden="true" />}
                </Tag>
              )
            })}
          </div>
        )}
      </div>
    </>
  )
}
