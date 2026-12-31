// Line-based text merging for Projects' shared files.
//
// Everyone edits the same files and every edit applies at once, so an editor
// that has typed since its last save combines its text with whatever reached
// the file meanwhile (`mergeText`), and an open editor takes in a file's new
// text as small edits that leave the caret alone (`lineEdits`).
//
// Lines are compared with their line ending, so joining the pieces always
// reproduces the exact text. Where both sides changed the same lines, the
// newest typing (`mine`) wins, and the editor's save names the revision its
// typing started from so the server records the clash and tells only the
// person whose lines were replaced (projectTextSave.js). A source whose server
// cannot record clashes asks for a choice instead.

/** Lines of `text`, each keeping its trailing "\n" (the last may lack one). */
export function splitLines(text) {
  return String(text ?? '').match(/[^\n]*\n|[^\n]+$/g) || []
}

// Above this many differing lines, a precise diff costs more than it is worth
// for an editor; the whole changed region is then treated as one change.
const MAX_EDIT_DISTANCE = 4000

/**
 * Changes that turn lines `a` into lines `b`: [{ start, end, lines }], where
 * a[start..end) is replaced by `lines`. Sorted, non-overlapping. Myers diff
 * on the region between the common prefix and suffix.
 */
export function diffLines(a, b) {
  let prefix = 0
  while (prefix < a.length && prefix < b.length && a[prefix] === b[prefix]) prefix += 1
  let suffix = 0
  while (
    suffix < a.length - prefix && suffix < b.length - prefix
    && a[a.length - 1 - suffix] === b[b.length - 1 - suffix]
  ) suffix += 1
  const A = a.slice(prefix, a.length - suffix)
  const B = b.slice(prefix, b.length - suffix)
  if (A.length === 0 && B.length === 0) return []
  if (A.length === 0 || B.length === 0 || A.length + B.length > MAX_EDIT_DISTANCE * 2) {
    return [{ start: prefix, end: prefix + A.length, lines: B }]
  }
  const pairs = myersMatches(A, B)
  if (pairs === null) return [{ start: prefix, end: prefix + A.length, lines: B }]
  const changes = []
  let ai = 0
  let bi = 0
  for (const [ma, mb] of [...pairs, [A.length, B.length]]) {
    if (ma > ai || mb > bi) changes.push({ start: prefix + ai, end: prefix + ma, lines: B.slice(bi, mb) })
    ai = ma + 1
    bi = mb + 1
  }
  return changes
}

// Matched index pairs [ai, bi] of a shortest edit script, or null when the
// edit distance exceeds MAX_EDIT_DISTANCE.
function myersMatches(A, B) {
  const n = A.length
  const m = B.length
  const max = Math.min(n + m, MAX_EDIT_DISTANCE)
  const offset = max + 1
  let v = new Int32Array(2 * max + 3)
  const trace = []
  for (let d = 0; d <= max; d += 1) {
    trace.push(v.slice())
    const next = v
    for (let k = -d; k <= d; k += 2) {
      let x = (k === -d || (k !== d && v[offset + k - 1] < v[offset + k + 1]))
        ? v[offset + k + 1]
        : v[offset + k - 1] + 1
      let y = x - k
      while (x < n && y < m && A[x] === B[y]) { x += 1; y += 1 }
      next[offset + k] = x
      if (x >= n && y >= m) return backtrack(trace, d, n, m, offset)
    }
    v = next
  }
  return null
}

function backtrack(trace, depth, n, m, offset) {
  const pairs = []
  let x = n
  let y = m
  for (let d = depth; d > 0; d -= 1) {
    const v = trace[d]
    const k = x - y
    const prevK = (k === -d || (k !== d && v[offset + k - 1] < v[offset + k + 1])) ? k + 1 : k - 1
    const prevX = v[offset + prevK]
    const prevY = prevX - prevK
    while (x > prevX && y > prevY) { x -= 1; y -= 1; pairs.push([x, y]) }
    x = prevX
    y = prevY
  }
  while (x > 0 && y > 0) { x -= 1; y -= 1; pairs.push([x, y]) }
  return pairs.reverse()
}

// Two changes to the same base lines touch each other when their ranges
// overlap, or when both insert at the same place. Changes on neighbouring
// lines are independent, so both are kept.
function touches(first, second) {
  if (first.start === first.end && second.start === second.end) return first.start === second.start
  if (first.start === first.end) return second.start < first.start && first.start < second.end
  if (second.start === second.end) return first.start < second.start && second.start < first.end
  return first.start < second.end && second.start < first.end
}

// One at a time: a call takes only so many arguments, fewer than a long file
// has lines, so `out.push(...lines)` would throw.
function append(out, lines) {
  for (const line of lines) out.push(line)
}

function applyWithin(base, start, end, changes) {
  const out = []
  let at = start
  for (const change of changes) {
    append(out, base.slice(at, change.start))
    append(out, change.lines)
    at = change.end
  }
  append(out, base.slice(at, end))
  return out
}

const endsLine = text => text === '' || text.endsWith('\n')

// Their added lines, then mine. Where one side already has all of the
// other's (a save sent again after its answer was lost), once is enough.
function bothAdditions(mine, theirs) {
  const has = (all, some) => `\n${all.join('')}`.includes(`\n${some.join('')}`)
  if (has(theirs, mine)) return theirs
  return has(mine, theirs) ? mine : [...theirs, ...mine]
}

/**
 * Combine `mine` and `theirs`, both edited from `base`.
 * Returns { text, clashes: [{ line, mine, theirs }] }: `line` is the 0-based
 * line in `text` where the kept (mine) lines start, and `mine`/`theirs` are
 * the competing texts of that region.
 *
 * `keepBothAdditions`, for notes and other prose: lines both sides added at
 * the same place (each to the end of a list, say) are both kept, theirs
 * first, instead of clashing. In code, two additions at one place are more
 * often two versions of the same thing.
 */
export function mergeText(base, mine, theirs, { keepBothAdditions = false } = {}) {
  if (mine === theirs || theirs === base) return { text: mine, clashes: [] }
  if (mine === base) return { text: theirs, clashes: [] }
  if (keepBothAdditions && ![base, mine, theirs].every(endsLine)) {
    // A last line without its break would otherwise count as changed by
    // whoever adds a line after it.
    const lineBreak = [base, mine, theirs].some(text => text.includes('\r\n')) ? '\r\n' : '\n'
    const [b, m, t] = [base, mine, theirs].map(text => (endsLine(text) ? text : text + lineBreak))
    const merged = mergeText(b, m, t, { keepBothAdditions })
    // The last line ends the way it did in the version it comes from.
    const last = splitLines(merged.text).at(-1)
    const added = [mine, theirs].some(text => !endsLine(text) && splitLines(text).at(-1) + lineBreak === last)
    return added ? { ...merged, text: merged.text.slice(0, -lineBreak.length) } : merged
  }
  const baseLines = splitLines(base)
  const tagged = [
    ...diffLines(baseLines, splitLines(mine)).map(change => ({ ...change, side: 'mine' })),
    ...diffLines(baseLines, splitLines(theirs)).map(change => ({ ...change, side: 'theirs' })),
  ].sort((a, b) => a.start - b.start || a.end - b.end || (a.side === 'mine' ? -1 : 1))

  const groups = []
  for (const change of tagged) {
    const group = groups[groups.length - 1]
    if (group && group.changes.some(other => other.side !== change.side && touches(other, change))) {
      group.changes.push(change)
      group.start = Math.min(group.start, change.start)
      group.end = Math.max(group.end, change.end)
    } else {
      groups.push({ start: change.start, end: change.end, changes: [change] })
    }
  }

  const out = []
  const clashes = []
  let at = 0
  for (const group of groups) {
    append(out, baseLines.slice(at, group.start))
    const own = group.changes.filter(change => change.side === 'mine')
    const other = group.changes.filter(change => change.side === 'theirs')
    const mineText = applyWithin(baseLines, group.start, group.end, own)
    if (own.length && other.length) {
      const theirText = applyWithin(baseLines, group.start, group.end, other)
      if (keepBothAdditions && group.start === group.end) {
        append(out, bothAdditions(mineText, theirText))
      } else {
        if (mineText.join('') !== theirText.join('')) {
          clashes.push({ line: out.length, mine: mineText.join(''), theirs: theirText.join('') })
        }
        append(out, mineText)
      }
    } else {
      append(out, applyWithin(baseLines, group.start, group.end, own.length ? own : other))
    }
    at = group.end
  }
  append(out, baseLines.slice(at))
  return { text: out.join(''), clashes }
}

/** Character edits [{ from, to, insert }] that turn `current` into `next`. */
export function lineEdits(current, next) {
  if (current === next) return []
  const lines = splitLines(current)
  const offsets = [0]
  for (const line of lines) offsets.push(offsets[offsets.length - 1] + line.length)
  return diffLines(lines, splitLines(next)).map(change => ({
    from: offsets[change.start],
    to: offsets[change.end],
    insert: change.lines.join(''),
  }))
}

/**
 * Where a caret at `position` in `current` belongs once the text is `next`:
 * beside the same words, also when lines before it came or went. Lines added
 * right above its line push it down with that line, and lines added after it
 * leave it where it is.
 */
export function caretIn(current, next, position) {
  // Both texts end their last line here, so it is the same line with and
  // without a break after it.
  const text = current + '\n'
  let moved = position
  for (const edit of lineEdits(text, next + '\n')) {
    const removed = text.slice(edit.from, edit.to)
    let same = 0
    while (same < removed.length && removed[same] === edit.insert[same]) same += 1
    let tail = 0
    while (tail < Math.min(removed.length, edit.insert.length) - same && removed.at(-1 - tail) === edit.insert.at(-1 - tail)) tail += 1
    const from = edit.from + same
    const to = edit.to - tail
    if (position < from || (position === from && same > 0)) continue
    const inserted = edit.insert.length - same - tail
    moved += position >= to ? inserted - (to - from) : Math.min(0, inserted - (position - from))
  }
  return Math.min(moved, next.length)
}
