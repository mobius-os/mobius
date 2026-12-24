/* Find in the open file. Matches are painted with the CSS Highlight API, which
   leaves the file's own elements alone. */
import { useEffect, useRef, useState } from 'react'
import { ChevronDown, ChevronUp, Search, X } from '@openai/apps-sdk-ui/components/Icon'
import { findTextRanges, MAX_FIND_MATCHES } from '../../lib/textFind.js'
import { IconButton } from './FileControls.jsx'
import { revealInScroller } from './fileScroll.js'

// Two panes can search at once, so each adds and removes only its own ranges.
function paint(name, ranges, priority = 0) {
  const { CSS, Highlight } = globalThis
  const registry = CSS?.highlights
  if (!registry || !Highlight) return () => {}
  if (!registry.has(name)) {
    const created = new Highlight()
    created.priority = priority
    registry.set(name, created)
  }
  const highlight = registry.get(name)
  ranges.forEach(range => highlight.add(range))
  return () => ranges.forEach(range => highlight.delete(range))
}

/** `contentKey` changes whenever different text is on screen. */
export default function FileFind({ scrollerRef, contentKey, onClose }) {
  const inputRef = useRef(null)
  const [query, setQuery] = useState('')
  const [ranges, setRanges] = useState([])
  const [current, setCurrent] = useState(0)

  useEffect(() => { inputRef.current?.focus({ preventScroll: true }) }, [])
  useEffect(() => {
    setRanges(findTextRanges(scrollerRef.current, query))
    setCurrent(0)
  }, [contentKey, query, scrollerRef])
  useEffect(() => paint('file-find', ranges), [ranges])
  useEffect(() => {
    const range = ranges[current]
    if (!range) return undefined
    revealInScroller(scrollerRef.current, range)
    return paint('file-find-current', [range], 1)
  }, [current, ranges, scrollerRef])

  const step = by => {
    if (ranges.length) setCurrent(index => (index + by + ranges.length) % ranges.length)
  }
  const total = ranges.length >= MAX_FIND_MATCHES ? `${MAX_FIND_MATCHES}+` : ranges.length
  return (
    <div className="file-find" role="search">
      <Search width={15} height={15} aria-hidden="true" />
      <input
        ref={inputRef}
        value={query}
        placeholder="Find in file"
        aria-label="Find in file"
        autoComplete="off"
        spellCheck={false}
        onChange={event => setQuery(event.target.value)}
        onKeyDown={event => {
          if (event.key !== 'Enter' || event.nativeEvent.isComposing) return
          event.preventDefault()
          step(event.shiftKey ? -1 : 1)
        }}
      />
      <output aria-live="polite">{query && (ranges.length ? `${current + 1} of ${total}` : 'No matches')}</output>
      <IconButton icon={ChevronUp} label="Previous match" disabled={!ranges.length} onClick={() => step(-1)} />
      <IconButton icon={ChevronDown} label="Next match" disabled={!ranges.length} onClick={() => step(1)} />
      <IconButton icon={X} label="Close search" onClick={onClose} />
    </div>
  )
}
