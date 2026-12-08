/* SlashMenu — the command picker that floats above the composer while typing "/". */

import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { measurePopoverMaxHeight } from './composerPopoverHeight.js'
import './SlashMenu.css'

/**
 * Command list for the composer's "/" menu.
 *
 * Presentational: the caller owns which commands match, which one is
 * highlighted, and what accepting does. Selection is driven from the composer's
 * keydown handler rather than from focus, because the textarea must KEEP focus
 * the whole time — moving focus into the list would collapse the soft keyboard
 * on touch and break the typing flow the menu exists to support. That is also
 * why every row prevents default on pointerdown.
 *
 * Accessibility follows the combobox pattern for exactly this arrangement: the
 * textarea stays the focused control and points at the active row through
 * aria-activedescendant, so a screen reader announces the highlighted command
 * without the focus ever leaving the input.
 */
/** "also /clear" on a command's own row; "same as /new" when typed by alias. */
export function aliasNote(command) {
  if (command.invokedAs) return `same as /${command.name}`
  return command.aliases?.length
    ? `also ${command.aliases.map((alias) => `/${alias}`).join(', ')}`
    : ''
}

export default function SlashMenu({
  commands,
  activeIndex,
  onSelect,
  isAvailable,
  unavailableReason,
  listId,
  optionId,
}) {
  const activeRef = useRef(null)
  const anchorRef = useRef(null)
  const open = commands.length > 0

  // Keep the highlighted row in view when arrowing past the visible window.
  useEffect(() => {
    activeRef.current?.scrollIntoView({ block: 'nearest' })
  }, [activeIndex])

  // The menu rises from the top of the composer. With the keyboard up and a
  // tall composer (a long draft, attachments) `vh` still counts the hidden
  // part of the screen, so the first commands slid under the header where
  // they could be neither seen nor tapped. Measure the room actually left
  // above the composer, the way the Brain menu does.
  const [maxHeight, setMaxHeight] = useState(null)
  useLayoutEffect(() => {
    if (!open) return
    const measure = () => {
      if (anchorRef.current) setMaxHeight(measurePopoverMaxHeight(anchorRef.current))
    }
    measure()
    window.addEventListener('resize', measure)
    window.visualViewport?.addEventListener('resize', measure)
    const resizeObserver = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(measure) : null
    const form = anchorRef.current?.closest('.chat__form')
    if (form) resizeObserver?.observe(form)
    const chat = anchorRef.current?.closest('.chat')
    if (chat) resizeObserver?.observe(chat)
    return () => {
      window.removeEventListener('resize', measure)
      window.visualViewport?.removeEventListener('resize', measure)
      resizeObserver?.disconnect()
    }
  }, [open])

  if (!open) return null

  return (
    <div className="slash-menu-anchor" ref={anchorRef}>
      <ul
        className="slash-menu"
        id={listId}
        role="listbox"
        aria-label="Commands"
        style={maxHeight !== null ? { maxHeight: `min(46vh, 410px, ${maxHeight}px)` } : undefined}
      >
        {commands.map((command, index) => {
          const active = index === activeIndex
          const available = isAvailable(command)
          const alias = aliasNote(command)
          return (
            <li
              key={command.name}
              ref={active ? activeRef : null}
              id={active ? optionId : undefined}
              className={`slash-menu__item${active ? ' slash-menu__item--active' : ''}${available ? '' : ' slash-menu__item--unavailable'}`}
              role="option"
              aria-selected={active}
              aria-disabled={!available}
              // Pointerdown would move focus off the textarea before the click
              // lands, closing the keyboard on touch and dropping the caret.
              onPointerDown={(event) => event.preventDefault()}
              onClick={() => { if (available) onSelect(command) }}
            >
              <div className="slash-menu__line">
                <span className="slash-menu__name">/{command.invokedAs || command.name}</span>
                {alias && <span className="slash-menu__alias">{alias}</span>}
                <span className="slash-menu__args">{command.args}</span>
              </div>
              <div className="slash-menu__summary">{command.summary}</div>
              {(available ? command.detail : unavailableReason(command)) && (
                <div className="slash-menu__detail">
                  {available ? command.detail : unavailableReason(command)}
                </div>
              )}
            </li>
          )
        })}
      </ul>
    </div>
  )
}
