/* What apps add to one settled reply: a "…" menu in its footer, and the
   component one of its buttons opened. */
import { useCallback, useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import Ellipsis from 'lucide-react/dist/esm/icons/ellipsis.mjs'
import useContextMenuOutsideDismiss from '../../hooks/useContextMenuOutsideDismiss.js'
import { closeExtra, openExtra, useOpenedExtra } from '../../lib/openedExtras.js'
import AppIcon from '../AppIcon.jsx'
import { ChatSurfaceHiddenContext } from '../ChatView/chatSurfaceHiddenContext.js'
import { useAppExtras } from './appExtrasContext.js'
import FrameExtra, { ExtraFailed } from './FrameExtra.jsx'

/** Rows for a menu that already exists: an app's own icon says whose it is. */
export function ExtraRows({ extras, onChoose, className }) {
  return extras.map(extra => <button key={extra.key} type="button" role="menuitem" className={className}
    onClick={event => onChoose(extra, event)}>
    <AppIcon item={extra.app} label={extra.app.name} className="app-extra__icon" />
    <span>{extra.title}</span>
  </button>)
}

/** `read()` returns the reply as an item: {kind, chatId, messageId, text,
 *  markdown}. */
export function ReplyMenu({ slot, read }) {
  const actions = useAppExtras().actions('message')
  const [open, setOpen] = useState(false)
  const [above, setAbove] = useState(false)
  const wrap = useRef(null)
  const button = useRef(null)
  const list = useRef(null)
  const menuId = useId()
  const close = useCallback(() => setOpen(false), [])
  useContextMenuOutsideDismiss({ open, menuRef: wrap, onDismiss: close })
  // As wide as its titles need, inside the chat's sides.
  useLayoutEffect(() => {
    if (!open) return
    const room = wrap.current.closest('.chat')?.getBoundingClientRect()
    if (!room) return
    list.current.style.maxWidth = `${room.width - 24}px`
    const over = list.current.getBoundingClientRect().right - (room.right - 12)
    if (over > 0) list.current.style.marginLeft = `${-over}px`
  }, [open])
  useEffect(() => { if (open) wrap.current?.querySelector('[role="menuitem"]')?.focus({ preventScroll: true }) }, [open])
  if (!actions.length) return null

  function onKeyDown(event) {
    if (!open) return
    if (event.key === 'Escape') { event.stopPropagation(); close(); button.current?.focus() }
    const step = { ArrowDown: 1, ArrowUp: -1 }[event.key]
    if (!step) return
    event.preventDefault()
    const rows = [...wrap.current.querySelectorAll('[role="menuitem"]')]
    rows[(rows.indexOf(document.activeElement) + step + rows.length) % rows.length]?.focus()
  }

  // Safari does not focus a pressed button but what is around it, which would
  // close the menu before the press counts; so a press leaves focus where it is.
  return <span ref={wrap} className="app-extras-menu" onKeyDown={onKeyDown}
    onMouseDown={event => event.preventDefault()}
    onBlur={event => { if (event.relatedTarget && !wrap.current.contains(event.relatedTarget)) close() }}>
    <button ref={button} type="button" className="chat__msg-branch" aria-label="More for this reply" title="More"
      aria-haspopup="menu" aria-expanded={open} aria-controls={open ? menuId : undefined}
      onClick={event => {
        // The message row owns reveal timing (see MessageCopyButton).
        event.stopPropagation()
        const room = event.currentTarget.closest('.chat__scroll')?.getBoundingClientRect()
        setAbove(Boolean(room) && event.currentTarget.getBoundingClientRect().bottom > (room.top + room.bottom) / 2)
        setOpen(!open)
      }}>
      <Ellipsis size={14} aria-hidden="true" />
    </button>
    {open ? <span ref={list} id={menuId} role="menu" aria-label="From your apps" className={`m-menu app-extras-menu__list${above ? ' is-above' : ''}`}>
      <ExtraRows extras={actions} className="m-menu__row app-extras-menu__row" onChoose={(extra, event) => {
        event.stopPropagation()
        close()
        button.current?.focus({ preventScroll: true })
        openExtra(slot, extra, read())
      }} />
    </span> : null}
  </span>
}

export default function ReplyExtras({ slot, onInternalNav }) {
  const opened = useOpenedExtra(slot, useContext(ChatSurfaceHiddenContext))
  const data = useMemo(() => opened && { action: opened.extra.action.id, item: opened.item }, [opened])
  const close = useCallback(() => closeExtra(slot), [slot])
  if (!opened) return null
  const { extra } = opened
  return <div className="app-extras-reply" onClick={event => event.stopPropagation()}>
    <FrameExtra key={opened.id} opened app={extra.app} component={extra.component} title={extra.title} place="message"
      data={data} onDone={close} onInternalNav={onInternalNav} fallback={<ExtraFailed extra={extra} />} />
  </div>
}
