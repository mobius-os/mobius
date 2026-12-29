/* Find-in-page for rendered text: matches run across the separate text nodes a
   highlighted line or a formatted sentence is made of, but never across lines. */

export const MAX_FIND_MATCHES = 5000

/**
 * Case-insensitive matches of `query` in `segments` ([{ text, block }]), which
 * are joined wherever neighbours share a block. Returns
 * [{ start: [segment, offset], end: [segment, offset] }].
 */
export function findInSegments(segments, query, limit = MAX_FIND_MATCHES) {
  if (!query) return []
  const pattern = new RegExp(query.replace(/[.*+?^${}()|[\]\\/-]/g, '\\$&'), 'gi')
  const matches = []
  for (let first = 0; first < segments.length;) {
    let last = first
    while (last + 1 < segments.length && segments[last + 1].block === segments[first].block) last += 1
    const starts = []
    let joined = ''
    for (let i = first; i <= last; i += 1) {
      starts.push(joined.length)
      joined += segments[i].text
    }
    let at = 0
    const locate = (offset, isEnd) => {
      while (at + 1 < starts.length && (isEnd ? starts[at + 1] < offset : starts[at + 1] <= offset)) at += 1
      return [first + at, offset - starts[at]]
    }
    for (const match of joined.matchAll(pattern)) {
      matches.push({
        start: locate(match.index, false),
        end: locate(match.index + match[0].length, true),
      })
      if (matches.length >= limit) return matches
      // The next match can start inside the segment this one ended in.
      at = Math.max(0, at - 1)
    }
    first = last + 1
  }
  return matches
}

const BLOCKS = '.code-row, p, li, td, th, h1, h2, h3, h4, h5, h6, pre, blockquote, summary, dt, dd'

/** The DOM ranges matching `query` under `root`, in reading order. */
export function findTextRanges(root, query) {
  if (!root || !query) return []
  const nodes = []
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
  while (walker.nextNode()) nodes.push(walker.currentNode)
  const segments = nodes.map(node => ({ text: node.data, block: node.parentElement?.closest(BLOCKS) || root }))
  return findInSegments(segments, query).map(({ start, end }) => {
    const range = document.createRange()
    range.setStart(nodes[start[0]], start[1])
    range.setEnd(nodes[end[0]], end[1])
    return range
  })
}
