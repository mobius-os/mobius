/* Möbius's search window: a full screen on a phone, a wide dialog on a
   computer (GlobalSearch.css). Search & commands and the project's searches
   are drawn by it, so they look and behave the same. What is searched, and
   the rows in the middle, are the caller's. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { MagnifyingGlassSearch, X } from '@openai/apps-sdk-ui/components/Icon'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import './GlobalSearch.css'

export default function SearchWindow({
  id,
  title,
  subtitle = null,
  // The keys that open it, shown at the field's end on a computer.
  shortcut = null,
  query,
  onQuery,
  // `input`: the field's own attributes (placeholder, aria-label, onKeyDown…).
  input,
  // Whether a screen reader hears the middle as it changes. 'off' where that is
  // long lists: the field then names the selected row, and messages have roles.
  live = 'polite',
  dialogRef: givenDialogRef,
  contentRef: givenContentRef,
  restoreFocusRef,
  onClose,
  children,
}) {
  // Window-scoped by design (PaneHost.jsx): the search is a full-viewport modal.
  const windowHost = useOverlayHost('window').host
  const ownDialogRef = useRef(null)
  const ownContentRef = useRef(null)
  const inputRef = useRef(null)
  const dialogRef = givenDialogRef || ownDialogRef
  const contentRef = givenContentRef || ownContentRef
  useDialogFocus({ open: true, containerRef: dialogRef, initialFocusRef: inputRef, restoreFocusRef, onClose })
  return createPortal(
    <div
      className="global-search__overlay"
      role="presentation"
      onPointerDown={event => { if (event.target === event.currentTarget) onClose() }}
    >
      <div id={id} ref={dialogRef} className="global-search" role="dialog" aria-modal="true" aria-labelledby={`${id}-title`}>
        <header className="global-search__header">
          <div>
            <h2 id={`${id}-title`} className="global-search__title">{title}</h2>
            {subtitle && <p className="global-search__subtitle">{subtitle}</p>}
          </div>
          <button type="button" className="global-search__close" aria-label="Close search" onClick={onClose}>
            <X width={20} height={20} aria-hidden="true" />
          </button>
        </header>
        <label className="global-search__input-wrap">
          <MagnifyingGlassSearch width={21} height={21} aria-hidden="true" />
          <input
            ref={inputRef}
            type="search"
            value={query}
            onChange={event => {
              onQuery(event.target.value)
              if (contentRef.current) contentRef.current.scrollTop = 0
            }}
            autoComplete="off"
            spellCheck="false"
            {...input}
          />
          {shortcut && <kbd>{shortcut}</kbd>}
        </label>
        <div ref={contentRef} className="global-search__content" aria-live={live}>{children}</div>
      </div>
    </div>,
    windowHost,
  )
}

// The keyboard's place in a list of `count` rows: arrows move it, Enter picks.
// It starts again at the first row when `resetKey` (what is typed) changes.
export function useSearchCursor({ count, resetKey, onPick }) {
  const [cursor, setCursor] = useState(0)
  const rowRef = useRef(null)
  useEffect(() => { setCursor(0) }, [resetKey])
  useEffect(() => { rowRef.current?.scrollIntoView?.({ block: 'nearest' }) }, [cursor])
  const active = count ? Math.min(cursor, count - 1) : -1
  const onKeyDown = useCallback(event => {
    // Enter and arrows inside an input method belong to it; React's own event
    // does not carry that flag. Safari sends the Enter that confirms a word
    // after composing ended, marked only by keyCode 229.
    if (event.nativeEvent?.isComposing || event.nativeEvent?.keyCode === 229 || event.metaKey || event.ctrlKey || event.altKey) return
    if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && count) {
      event.preventDefault()
      setCursor(Math.max(0, Math.min(count - 1, active + (event.key === 'ArrowDown' ? 1 : -1))))
    } else if (event.key === 'Enter' && active !== -1) {
      event.preventDefault()
      onPick(active)
    }
  }, [active, count, onPick])
  return { active, setCursor, onKeyDown, rowRef }
}

// One result: its icon, its name, a quiet line under it and a word at its end.
// `tooltip` says in full what the row may have to cut.
export function SearchRow({ icon, title, detail = null, meta = null, tooltip, selected, ...rest }) {
  return (
    <button type="button" role="option" aria-selected={selected} title={tooltip} className={`global-search__result${selected ? ' global-search__result--selected' : ''}`} {...rest}>
      <span className="global-search__result-icon" aria-hidden="true">{icon}</span>
      <span className="global-search__result-main">
        <span className="global-search__result-title">{title}</span>
        {detail && <span className="global-search__result-detail">{detail}</span>}
      </span>
      {meta && <span className="global-search__result-meta">{meta}</span>}
    </button>
  )
}
