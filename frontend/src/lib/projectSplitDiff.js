/* Side-by-side diff layout: pair a parsed unified-diff hunk into left/right rows. */

// Context lines sit on both sides. Each run of deletions is paired with the
// run of additions that follows it, padding the shorter side, so a changed
// line reads across one row. Meta lines ("\ No newline…") span both sides.
export function splitDiffRows(lines) {
  const rows = []
  const list = Array.isArray(lines) ? lines : []
  for (let index = 0; index < list.length;) {
    const line = list[index]
    if (line.type === 'context') {
      rows.push({ kind: 'context', left: line, right: line })
      index += 1
      continue
    }
    if (line.type !== 'del' && line.type !== 'add') {
      rows.push({ kind: 'meta', text: line.text })
      index += 1
      continue
    }
    const deletions = []
    const additions = []
    while (index < list.length && list[index].type === 'del') deletions.push(list[index++])
    while (index < list.length && list[index].type === 'add') additions.push(list[index++])
    const count = Math.max(deletions.length, additions.length)
    for (let offset = 0; offset < count; offset += 1) {
      rows.push({ kind: 'change', left: deletions[offset] || null, right: additions[offset] || null })
    }
  }
  return rows
}

// The changed middle of a paired line, so the view can highlight only the
// words that differ. Returns character counts of the shared prefix/suffix.
export function sharedEdges(before, after) {
  const a = String(before ?? '')
  const b = String(after ?? '')
  let prefix = 0
  while (prefix < a.length && prefix < b.length && a[prefix] === b[prefix]) prefix += 1
  let suffix = 0
  while (
    suffix < a.length - prefix
    && suffix < b.length - prefix
    && a[a.length - 1 - suffix] === b[b.length - 1 - suffix]
  ) suffix += 1
  return { prefix, suffix }
}
