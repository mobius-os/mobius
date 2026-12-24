/* A diff's unchanged lines, folded: only those next to a change are drawn, and
   what is between them is a gap that says how many lines it holds. A diff that
   holds the whole file can open its gaps; one that holds only the lines near
   each change still says how much it leaves out. */

// Unchanged lines kept on each side of a change, as Git keeps them.
const CONTEXT = 3
// Lines one step into a long gap opens.
export const GAP_STEP = 20

const unchanged = line => line.type === 'context'

/** The hunks to draw. Each has `gap`, what is folded before it: null, or
 *  `{ count, from, to, first, last }`, where `from`/`to` are places in the
 *  whole file's lines (absent when the diff does not hold them). A gap at the
 *  end stands before a last hunk without lines. `opened` are `[from, to]`
 *  pairs opened so far. */
export function foldedHunks(file, { whole = false, opened = [], showAll = false } = {}) {
  const hunks = file?.hunks || []
  if (!whole || hunks.length !== 1) return hunks.map((hunk, index) => ({ ...hunk, gap: leftOut(hunks[index - 1], hunk) }))
  const lines = hunks[0].lines
  const shown = lines.map(line => showAll || !unchanged(line))
  if (!showAll) {
    lines.forEach((line, index) => {
      if (unchanged(line)) return
      for (let near = Math.max(0, index - CONTEXT); near <= Math.min(lines.length - 1, index + CONTEXT); near += 1) shown[near] = true
    })
    for (const [from, to] of opened) shown.fill(true, from, to + 1)
  }
  const drawn = []
  for (let index = 0; index < lines.length;) {
    const from = index
    while (index < lines.length && !shown[index]) index += 1
    const gap = index > from ? { count: index - from, from, to: index - 1, first: from === 0, last: index === lines.length } : null
    const start = index
    while (index < lines.length && shown[index]) index += 1
    drawn.push({ header: `${start}`, gap, lines: lines.slice(start, index) })
  }
  return drawn
}

// The lines a diff leaves out before a hunk, from the line numbers around it.
function leftOut(before, hunk) {
  const start = hunk.lines.find(line => line.oldNo != null)?.oldNo ?? 1
  const end = before ? before.lines.findLast(line => line.oldNo != null)?.oldNo ?? 0 : 0
  const count = start - end - 1
  return count > 0 ? { count, first: !before, last: false } : null
}

export function gapLabel(count) {
  return `${count} unchanged ${count === 1 ? 'line' : 'lines'}`
}
