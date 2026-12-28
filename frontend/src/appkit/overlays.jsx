/* @mobius/ui overlays: Modal, BottomSheet, ConfirmDialog, Popover,
   DropdownMenu, ContextMenu, Tooltip.
   Modal and BottomSheet use the native <dialog> in the top layer: the page
   behind is inert, Tab stays inside, Escape closes, and focus goes back to
   what opened it. Menus keep arrow keys, Home/End, Escape and Tab-to-close. */
import { cloneElement, createContext, forwardRef, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { X } from '@openai/apps-sdk-ui/components/Icon'
import { cx, focusables, rovingKeyDown, useLatest, useStableId } from './internal.js'

const NARROW = 520

/* Where a floating panel goes: into the dialog its anchor stands in (an open
   <dialog> is above everything outside it and makes that inert), else the app. */
function layerFor(anchor) {
  return anchor?.closest?.('dialog[open]') || document.querySelector('.m-app') || document.body
}

function setRef(ref, el) {
  if (typeof ref === 'function') ref(el)
  else if (ref) ref.current = el
}

/* Props added to the caller's own element: handlers run after its own ones,
   both refs are filled, and anything left undefined keeps the element's. */
function withProps(element, extra) {
  const own = element.props
  const props = {}
  for (const [key, value] of Object.entries(extra)) {
    if (value === undefined || key === 'ref') continue
    props[key] = /^on[A-Z]/.test(key) && own[key] ? (e) => { own[key](e); value(e) } : value
  }
  if (extra.ref) props.ref = own.ref ? (el) => { setRef(own.ref, el); setRef(extra.ref, el) } : extra.ref
  return cloneElement(element, props)
}

/* Focus nobody has claimed: on the page itself, or still inside what closes.
   Anywhere else the owner put it there, and it stays. */
function focusIsFree(box) {
  const now = document.activeElement
  return !now || now === document.body || !!box?.contains(now)
}

/* While a dialog is open, the shell's Back asks it to close instead of leaving
   the view behind it. A dialog that stays open takes the next Back too.
   Outside the shell there is no `nav` and nothing happens. */
function useShellBack(open, onBack) {
  const latest = useLatest(onBack)
  const target = useRef(null)
  const [turn, setTurn] = useState(0)
  const seen = useRef(0)
  const register = useCallback(() => {
    target.current = window.mobius?.nav?.open?.('dialog', () => {
      target.current = null
      latest.current()
      setTurn((n) => n + 1)
    })
  }, [latest])
  useEffect(() => {
    if (!open) return undefined
    register()
    return () => { target.current?.close(); target.current = null }
  }, [open, register])
  // Still open after Back: ask for the next one, before the effect of a dialog
  // that Back opened ("Discard changes?"), so that one stays on top.
  useLayoutEffect(() => {
    if (seen.current === turn) return
    seen.current = turn
    if (open) register()
  }, [turn, open, register])
}

/* placement: "auto" (a sheet from the bottom in a frame narrower than 520px,
   a centred window otherwise), "center" or "bottom". `label` names a dialog
   without a title for screen readers. */
export function Modal({ open, onClose, title, label, children, footer, placement = 'auto', width = 440, initialFocus, closeLabel = 'Close', className, dismissible = true, describedBy }) {
  const ref = useRef(null)
  const opener = useRef(null)
  const pressed = useRef(false)
  const titleId = useStableId(undefined, 'dialog')
  const firstFocus = useLatest(initialFocus)
  const [narrow, setNarrow] = useState(() => typeof window !== 'undefined' && window.innerWidth < NARROW)

  useEffect(() => {
    const onResize = () => setNarrow(window.innerWidth < NARROW)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  useShellBack(open, () => { if (dismissible) onClose?.() })

  const show = useCallback((dialog) => {
    dialog.showModal()
    const target = firstFocus.current?.current || dialog.querySelector('[autofocus]') || focusables(dialog.querySelector('.m-dialog__body'))[0] || focusables(dialog)[0]
    target?.focus({ preventScroll: true })
  }, [firstFocus])

  useLayoutEffect(() => {
    const dialog = ref.current
    if (!dialog) return
    if (open && !dialog.open) {
      opener.current = document.activeElement
      show(dialog)
    } else if (!open && dialog.open) {
      dialog.close()
    }
  }, [open, show])

  useEffect(() => () => {
    const back = opener.current
    if (back && back.isConnected && focusIsFree()) back.focus({ preventScroll: true })
  }, [])

  // `cancel` and `close` also arrive here from what is inside: a nested
  // dialog, or a file picker that was closed without a choice.
  const handleClose = (e) => {
    if (e.target !== e.currentTarget) return
    // The browser can close it by itself (a second Escape, a form with
    // method="dialog"). `open` decides, so it comes back until the owner agrees.
    if (open) {
      if (!e.currentTarget.open) show(e.currentTarget)
      if (dismissible) onClose?.()
      return
    }
    const back = opener.current
    opener.current = null
    const dialog = e.currentTarget
    if (back && back.isConnected) requestAnimationFrame(() => { if (focusIsFree(dialog)) back.focus({ preventScroll: true }) })
  }

  return (
    <dialog ref={ref} className="m-dialog-root" aria-labelledby={title ? titleId : undefined} aria-label={title ? undefined : label} aria-describedby={describedBy}
      data-placement={placement} data-narrow={narrow ? '' : undefined}
      onCancel={(e) => { if (e.target !== e.currentTarget) return; e.preventDefault(); if (dismissible) onClose?.() }}
      onClose={handleClose}
      onPointerDown={(e) => { pressed.current = e.target === e.currentTarget }}
      onClick={(e) => { if (dismissible && pressed.current && e.target === e.currentTarget) onClose?.() }}>
      {open ? (
        <div className={cx('m-dialog', className)} style={{ '--m-dialog-w': `${width}px` }}>
          <div className="m-dialog__head">
            {title ? <h2 className="m-dialog__title" id={titleId}>{title}</h2> : <span style={{ flex: 1 }} />}
            {dismissible ? (
              <button type="button" className="m-btn" data-variant="ghost" data-icon-only="" aria-label={closeLabel} disabled={!onClose} onClick={() => onClose?.()}>
                <X aria-hidden="true" />
              </button>
            ) : null}
          </div>
          <div className="m-dialog__body">{children}</div>
          {footer ? <div className="m-dialog__foot">{footer}</div> : null}
        </div>
      ) : null}
    </dialog>
  )
}

export function BottomSheet(props) {
  return <Modal placement="bottom" {...props} />
}

/* A question with two answers. The safe answer has focus first; a
   destructive confirm is drawn in the danger tone, never filled red. */
export function ConfirmDialog({ open, title, label, message, confirmLabel = 'Confirm', cancelLabel = 'Cancel', tone, onConfirm, onCancel, busy, className }) {
  const cancelRef = useRef(null)
  const messageId = useStableId(undefined, 'message')
  return (
    <Modal open={open} onClose={onCancel} title={title} label={label} className={className} width={400} initialFocus={cancelRef} describedBy={message ? messageId : undefined}
      footer={<>
        <button ref={cancelRef} type="button" className="m-btn" data-variant="outline" disabled={!onCancel} onClick={onCancel}>{cancelLabel}</button>
        <button type="button" className="m-btn" data-color={tone === 'danger' ? 'danger' : undefined} disabled={busy} aria-busy={busy || undefined} onClick={onConfirm}>{confirmLabel}</button>
      </>}>
      {message ? <p id={messageId}>{message}</p> : null}
    </Modal>
  )
}

function place(anchorRect, panel, align) {
  const gap = 6
  const vw = window.innerWidth
  const vh = window.innerHeight
  const w = panel.offsetWidth
  const h = panel.offsetHeight
  let top = anchorRect.bottom + gap
  if (top + h > vh - 8 && anchorRect.top - gap - h >= 8) top = anchorRect.top - gap - h
  top = Math.max(8, Math.min(top, vh - h - 8))
  let left = align === 'end' ? anchorRect.right - w : anchorRect.left
  if (align === 'center') left = (anchorRect.left + anchorRect.right - w) / 2
  left = Math.max(8, Math.min(left, vw - w - 8))
  return { top, left }
}

/* A menu inside a popover stands beside it in the page, not in it. Each panel
   tells the ones it was opened from, so a press on it is not outside them. */
const PanelsContext = createContext(null)

/* A floating panel tied to an anchor element (or a point, for ContextMenu).
   Takes focus when it opens, closes on Escape, outside press and Tab out, and
   gives focus back. */
export function Popover({ open, onClose, anchorRef, point, align = 'start', children, label, role = 'dialog', className, plain, onKeyDown, restoreFocus = true }) {
  const panel = useRef(null)
  const [pos, setPos] = useState(null)
  const latest = useLatest({ onClose, restoreFocus, atPoint: !!point })
  const outer = useContext(PanelsContext)
  const [inner] = useState(() => {
    const panels = new Set()
    const add = (box) => {
      panels.add(box)
      const leave = outer?.add(box)
      return () => { panels.delete(box); leave?.() }
    }
    return { add, has: (el) => [...panels].some((box) => box.contains(el)) }
  })
  const x = point?.x
  const y = point?.y

  // Follows its anchor when the page scrolls, turns, or a keyboard opens, and
  // finds its place again when its own content grows.
  useLayoutEffect(() => {
    if (!open) return undefined
    const move = (e) => {
      if (!panel.current || (e?.type === 'scroll' && panel.current.contains(e.target))) return
      const rect = x !== undefined
        ? { top: y, bottom: y, left: x, right: x }
        : anchorRef?.current?.getBoundingClientRect()
      if (!rect) return
      const next = place(rect, panel.current, align)
      setPos((now) => (now && now.top === next.top && now.left === next.left ? now : next))
    }
    move()
    const size = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(() => move())
    size?.observe(panel.current)
    window.addEventListener('resize', move)
    document.addEventListener('scroll', move, true)
    return () => {
      size?.disconnect()
      window.removeEventListener('resize', move)
      document.removeEventListener('scroll', move, true)
    }
  }, [open, x, y, align, anchorRef])

  useEffect(() => {
    if (!open) return undefined
    const box = panel.current
    const anchor = anchorRef?.current
    const back = anchor || document.activeElement
    const onDown = (e) => {
      // A press on the anchor is the anchor's own (it toggles); a menu opened at
      // a point has the whole target as its anchor, and closes there too.
      if (box?.contains(e.target) || inner.has(e.target) || (!latest.current.atPoint && anchor?.contains(e.target))) return
      latest.current.onClose?.('outside')
    }
    if (role === 'dialog' && !box?.contains(document.activeElement)) (focusables(box)[0] || box)?.focus({ preventScroll: true })
    document.addEventListener('pointerdown', onDown, true)
    const leave = outer?.add(box)
    return () => {
      leave?.()
      document.removeEventListener('pointerdown', onDown, true)
      // Focus the owner already moved elsewhere stays where they put it.
      if (latest.current.restoreFocus && focusIsFree(box) && back?.isConnected) back.focus({ preventScroll: true })
    }
  }, [open, anchorRef, latest, role, inner, outer])

  if (!open || typeof document === 'undefined') return null
  return createPortal(
    <div ref={panel} role={role} aria-label={label} tabIndex={-1}
      className={cx('m-popover', className)} data-plain={plain ? '' : undefined}
      style={pos ? { top: pos.top, left: pos.left } : { top: -9999, left: -9999 }}
      onKeyDown={(e) => {
        if (e.key === 'Escape') {
          // A field that used this Escape to clear itself keeps the panel open;
          // handled here, it does not also close the dialog around it.
          if (e.defaultPrevented) return
          e.preventDefault(); e.stopPropagation(); onClose?.('escape'); return
        }
        if (e.key === 'Tab') {
          const inside = role === 'menu' ? [] : focusables(panel.current)
          const edge = inside.at(e.shiftKey ? 0 : -1)
          if (!edge || document.activeElement === edge) { onClose?.('tab'); return }
        }
        onKeyDown?.(e)
      }}>
      <PanelsContext.Provider value={inner}>{children}</PanelsContext.Provider>
    </div>,
    layerFor(anchorRef?.current),
  )
}

/* items: [{ id, label, icon, onSelect, danger, disabled } | { separator: true }] */
function MenuItems({ items, close, anchorRef }) {
  const refs = useRef([])
  const box = useRef(null)
  // With nothing to choose, the menu itself takes focus: Escape still works.
  useEffect(() => {
    const first = refs.current.find((el) => el && !el.disabled) || box.current?.closest('[role="menu"]')
    first?.focus({ preventScroll: true })
  }, [])
  let n = -1
  return (
    <div ref={box} onKeyDown={(e) => rovingKeyDown(e, refs.current, { orientation: 'vertical' })}>
      {items.map((item, i) => {
        if (item.separator) return <div key={`sep-${i}`} className="m-menu__sep" role="separator" />
        n += 1
        const index = n
        return (
          <button key={item.id ?? item.label} ref={(el) => { refs.current[index] = el }} type="button" role="menuitem"
            tabIndex={-1} className="m-menu__row" data-danger={item.danger ? '' : undefined}
            disabled={item.disabled}
            onClick={() => {
              // Back to the trigger first, so a dialog the item opens returns there.
              close('select'); anchorRef.current?.focus({ preventScroll: true }); item.onSelect?.()
            }}>
            {item.icon}{item.label}
          </button>
        )
      })}
    </div>
  )
}

/* <DropdownMenu label="More" items={[…]} trigger={<IconButton …/>} /> */
export function DropdownMenu({ trigger, items, label, align = 'end' }) {
  const [open, setOpen] = useState(false)
  const anchor = useRef(null)
  const menuId = useStableId(undefined, 'menu')
  const close = useCallback(() => setOpen(false), [])
  const triggerEl = withProps(trigger, {
    ref: anchor,
    'aria-haspopup': 'menu',
    'aria-expanded': open,
    'aria-controls': open ? menuId : undefined,
    onClick: () => setOpen((v) => !v),
    onKeyDown: (e) => { if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); setOpen(true) } },
  })
  return (
    <>
      {triggerEl}
      <Popover open={open} onClose={close} anchorRef={anchor} align={align} role="menu" label={label}>
        <div id={menuId}><MenuItems items={items} close={close} anchorRef={anchor} /></div>
      </Popover>
    </>
  )
}

/* Right click, long press or Shift+F10 / the context-menu key on the target. */
export function ContextMenu({ children, items, label = 'Actions' }) {
  const [point, setPoint] = useState(null)
  const target = useRef(null)
  const press = useRef(null)
  const held = useRef(false)
  const openAt = (x, y) => setPoint({ x, y })
  const close = useCallback(() => { held.current = false; setPoint(null) }, [])
  useEffect(() => () => clearTimeout(press.current), [])
  const child = withProps(children, {
    ref: target,
    onContextMenu: (e) => { e.preventDefault(); openAt(e.clientX, e.clientY) },
    onKeyDown: (e) => {
      if (e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10')) {
        e.preventDefault(); const r = e.currentTarget.getBoundingClientRect(); openAt(r.left + 12, r.bottom)
      }
    },
    onPointerDown: (e) => {
      if (e.pointerType !== 'touch') return
      const { clientX, clientY } = e
      press.current = setTimeout(() => { held.current = true; openAt(clientX, clientY) }, 500)
    },
    // Lifting the finger that opened the menu is not a tap on what is under it.
    onClickCapture: (e) => { if (held.current) { held.current = false; e.preventDefault(); e.stopPropagation() } },
    onPointerUp: () => clearTimeout(press.current),
    onPointerCancel: () => clearTimeout(press.current),
  })
  return (
    <>
      {child}
      <Popover open={!!point} onClose={close} point={point} anchorRef={target} role="menu" label={label}>
        <MenuItems items={items} close={close} anchorRef={target} />
      </Popover>
    </>
  )
}

/* A short name for an icon button, on hover and on keyboard focus. Never
   the only place important information lives. */
export const Tooltip = forwardRef(function Tooltip({ content, children, delay = 400, ...rest }, ref) {
  const [at, setAt] = useState(null)
  const [pos, setPos] = useState(null)
  const box = useRef(null)
  const timer = useRef(null)
  const id = useStableId(undefined, 'tip')
  const show = (el) => {
    clearTimeout(timer.current)
    timer.current = setTimeout(() => setAt({ el, layer: layerFor(el) }), delay)
  }
  const hide = () => { clearTimeout(timer.current); setAt(null) }
  // Drawn first, then measured: centred under its button, above it at the
  // bottom of the frame, and always inside the edges.
  useLayoutEffect(() => {
    setPos(at && box.current ? place(at.el.getBoundingClientRect(), box.current, 'center') : null)
  }, [at, content])
  useEffect(() => () => clearTimeout(timer.current), [])
  // What wraps the tooltip (a DropdownMenu, a ContextMenu) means its button.
  const target = withProps(children, { ...rest, ref })
  const child = withProps(target, {
    'aria-describedby': at ? id : undefined,
    // An IconButton's own title would be a second, browser-drawn tooltip.
    title: children.props.label || children.props['aria-label'] ? '' : undefined,
    onPointerEnter: (e) => { if (e.pointerType === 'mouse') show(e.currentTarget) },
    onPointerLeave: hide,
    onFocus: (e) => { if (e.currentTarget.matches(':focus-visible')) show(e.currentTarget) },
    onBlur: hide,
    onKeyDown: (e) => { if (e.key === 'Escape') hide() },
  })
  return (
    <>
      {child}
      {at
        ? createPortal(<div ref={box} id={id} role="tooltip" className="m-tooltip" style={pos || { top: -9999, left: 0 }}>{content}</div>, at.layer)
        : null}
    </>
  )
})
