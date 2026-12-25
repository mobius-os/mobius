// IDE letters with plain-word meanings. Möbius has no staging step, so a file
// Git has never seen reads as Added, like one already added.
const STATUS_PRESENTATION = {
  added: { code: 'A', label: 'Added' },
  conflict: { code: '!', label: 'Conflict' },
  deleted: { code: 'D', label: 'Deleted' },
  modified: { code: 'M', label: 'Modified' },
  untracked: { code: 'A', label: 'Added' },
}

export function gitStatusPresentation(status) {
  return STATUS_PRESENTATION[status] || { code: 'M', label: 'Changed' }
}

export function gitChangeCount(status) {
  if (!status?.available) return 0
  return Object.values(status.counts || {}).reduce(
    (sum, value) => sum + (Number.isFinite(value) ? value : 0),
    0,
  )
}

export function onlyUntrackedSharedFiles(status) {
  if (!status?.available || status.repository_scope !== 'shared' || status.truncated) return false
  const counts = Object.entries(status.counts || {})
  return Number.isInteger(status.counts?.untracked) && status.counts.untracked > 0
    && counts.every(([kind, count]) => Number.isInteger(count) && count >= 0 && (kind === 'untracked' || count === 0))
}

export function gitIdentityLabel(status) {
  if (!status?.available) return ''
  return status.branch || status.head || 'Git'
}

export function remoteSyncPresentation(status) {
  if (!status?.connected) return { tone: 'quiet', title: 'No GitHub repository connected', copy: 'Connect an existing or new repository in owner/name form.' }
  if (status.diverged) return { tone: 'warn', title: 'Local and GitHub history diverged', copy: 'Review the branches outside this fast-forward flow before publishing.' }
  if (status.dirty) return { tone: 'warn', title: 'Commit local changes first', copy: 'Only reviewed commits are pushed; working files stay private.' }
  if (status.ahead && status.behind) return { tone: 'warn', title: 'Review both directions', copy: `${status.ahead} outgoing · ${status.behind} incoming` }
  if (status.ahead && !status.push_branch) return { tone: 'warn', title: 'No GitHub branch to push to', copy: 'Switch to a branch that tracks a branch on the connected repository before publishing.' }
  if (status.ahead) {
    const title = `${status.ahead} ${status.ahead === 1 ? 'commit' : 'commits'} ready to push`
    // The commit preview can be shorter than the outgoing count, or empty: it
    // keeps at most 20 rows and drops a record that a long subject cut off at
    // the history read's byte cap. Push still publishes every outgoing commit,
    // so never present an incomplete list as the whole review step.
    const listed = status.commits?.length || 0
    if (!listed) return { tone: 'warn', title, copy: 'No preview is available for these commits. Review them locally before publishing.' }
    if (listed < status.ahead) {
      const unlisted = status.ahead - listed
      return { tone: 'warn', title, copy: `The list below shows ${listed} of ${status.ahead}. Review the ${unlisted} unlisted ${unlisted === 1 ? 'commit' : 'commits'} locally before publishing.` }
    }
    return { tone: 'ready', title, copy: 'Review the list below, then publish explicitly.' }
  }
  if (status.behind) return { tone: 'info', title: `${status.behind} ${status.behind === 1 ? 'commit' : 'commits'} ready to pull`, copy: 'Your clean project can fast-forward safely.' }
  return { tone: 'ready', title: 'Up to date', copy: 'Local history and the tracked GitHub branch match.' }
}

export function remoteSyncActions(status) {
  const connected = !!status?.github_connected && !!status?.connected
  return {
    fetch: connected,
    pull: connected && !!status.behind && !status.dirty && !status.diverged,
    push: connected && !!status.push_branch && !!status.ahead && !status.behind && !status.dirty && !status.diverged,
  }
}

// Changed files as the folders they are in, ordered like the file tree
// (folders first, each by name). A folder holding nothing but one folder shares
// its row: "rounds/1".
export function changeTree(changes) {
  const root = { folders: new Map(), files: [] }
  for (const change of changes) {
    const names = change.path.split('/')
    names.pop()
    let node = root
    for (const name of names) {
      if (!node.folders.has(name)) node.folders.set(name, { folders: new Map(), files: [] })
      node = node.folders.get(name)
    }
    node.files.push(change)
  }
  const byName = (a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' })
  const list = (node, parent) => ({
    folders: [...node.folders].sort(([a], [b]) => byName(a, b)).map(([first, found]) => {
      let name = first
      let inside = found
      while (inside.files.length === 0 && inside.folders.size === 1) {
        const [[next, only]] = inside.folders
        name = `${name}/${next}`
        inside = only
      }
      const path = parent + name
      return { name, path, ...list(inside, `${path}/`) }
    }),
    files: node.files.sort((a, b) => byName(a.path, b.path)),
  })
  return list(root, '')
}

export function gitAnnotationForEntry(changes, entry) {
  if (!entry?.path || !Array.isArray(changes)) return null
  if (entry.type !== 'directory') {
    const exact = changes.find(change => change.path === entry.path)
    if (!exact) return null
    return {
      kind: 'file',
      count: 1,
      status: exact.status,
      staged: !!exact.staged,
      ...gitStatusPresentation(exact.status),
    }
  }

  const prefix = `${entry.path.replace(/\/+$/, '')}/`
  const count = changes.reduce(
    (sum, change) => sum + (change.path?.startsWith(prefix) ? 1 : 0),
    0,
  )
  return count > 0
    ? { kind: 'directory', count, code: String(count), label: `${count} changed` }
    : null
}
