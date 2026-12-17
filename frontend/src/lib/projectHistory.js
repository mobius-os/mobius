// What a project's History says and does (ProjectHistory.jsx): its changes in
// words ("Ana’s agent changed 4 files"), grouped by day, and undoing one
// change, which asks first and names any file changed since rather than
// writing over it (routes/project_history).
import { apiDate, formatTime } from './dateTimeFormat.js'

const DAY_MS = 86_400_000
const DAY_FORMAT = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'long' })
const DATE_FORMAT = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'long', year: 'numeric' })

const baseName = path => String(path || '').split('/').pop()

/** "Today", "Yesterday" or the date (with its year once it is not this year). */
export function historyDay(value, now = Date.now()) {
  const date = apiDate(value)
  if (!date) return ''
  const today = new Date(now)
  const startOfDay = moment => new Date(moment.getFullYear(), moment.getMonth(), moment.getDate()).getTime()
  const days = Math.round((startOfDay(today) - startOfDay(date)) / DAY_MS)
  if (days === 0) return 'Today'
  if (days === 1) return 'Yesterday'
  return (date.getFullYear() === today.getFullYear() ? DAY_FORMAT : DATE_FORMAT).format(date)
}

/** Changes under the day they ended, keeping their order: `[{ day, entries }]`. */
export function groupByDay(entries, now = Date.now()) {
  const groups = []
  for (const entry of entries) {
    const day = historyDay(entry.last_at, now)
    if (groups.at(-1)?.day !== day) groups.push({ day, entries: [] })
    groups.at(-1).entries.push(entry)
  }
  return groups
}

/** Who is looking, to say "You" and "Your agent": `selfKey` is the viewer's
 *  actor key ("owner" or "member:<id>"), `names` each person's name by key,
 *  from the project's members (the collaboration route, `you` marking the
 *  viewer). */
export function historyViewer(members, { member = false } = {}) {
  const keyOf = person => (person.id === 'owner' ? 'owner' : `member:${person.id}`)
  const list = Array.isArray(members) ? members : []
  const you = list.find(person => person.you)
  return {
    selfKey: you ? keyOf(you) : member ? null : 'owner',
    names: new Map(list.map(person => [keyOf(person), person.display_name])),
  }
}

/** Who made a change (`{ actor_key, display_name, agent_of }`): "You", a
 *  person's name, "Your agent" or "Ana’s agent". */
export function whoName(who, viewer) {
  if (!who) return 'Someone'
  if (who.agent_of) {
    if (who.agent_of === viewer.selfKey) return 'Your agent'
    const person = viewer.names.get(who.agent_of) || (who.agent_of === 'owner' ? 'The owner' : 'A member')
    return `${person}’s agent`
  }
  if (who.actor_key === viewer.selfKey) return 'You'
  return viewer.names.get(who.actor_key) || who.display_name || 'Someone'
}

// "your", "your agent’s", "Ana’s", in the middle of a sentence.
function possessive(name) {
  if (name === 'You') return 'your'
  const inner = /^(Your|The|A) /.test(name) ? name.charAt(0).toLowerCase() + name.slice(1) : name
  return `${inner}’s`
}

/** What a change did, after its author: "edited pricing.md", "changed 4
 *  files", "deleted old-ideas.md", "undid Ana’s change". */
export function changeWhat(entry, viewer) {
  const name = baseName(entry.path)
  if (entry.undo_of != null) {
    if (entry.file_count === 1 && !entry.folder && entry.status !== 'deleted') return `restored ${name}`
    return entry.undid ? `undid ${possessive(whoName(entry.undid, viewer))} change` : 'undid a change'
  }
  if (entry.folder) {
    return entry.status === 'deleted' ? `deleted the folder ${name}` : `renamed the folder ${baseName(entry.prior_path)} to ${name}`
  }
  if (entry.file_count > 1) return `changed ${entry.file_count} files`
  if (entry.status === 'added') return `added ${name}`
  if (entry.status === 'deleted') return `deleted ${name}`
  if (entry.status === 'renamed') {
    const before = baseName(entry.prior_path)
    return before === name ? `moved ${name}` : `renamed ${before} to ${name}`
  }
  return `edited ${name}`
}

export function changeSentence(entry, viewer) {
  return `${whoName(entry, viewer)} ${changeWhat(entry, viewer)}`
}

/** The change's time, or the span typing took ("08:41–08:52"). */
export function changeSpan(entry) {
  const end = formatTime(entry.last_at)
  const start = formatTime(entry.first_at)
  return start && start !== end ? `${start}–${end}` : end
}

/** "Today 08:41–08:52", under the opened change's headline. */
export function changeWhen(entry, now = Date.now()) {
  return [historyDay(entry.last_at, now), changeSpan(entry)].filter(Boolean).join(' ')
}

// "a, b and c"
function listed(items) {
  return items.length <= 1 ? items.join('') : `${items.slice(0, -1).join(', ')} and ${items.at(-1)}`
}

/** What Undo would do with an opened change (`files` from the change route):
 *  the files it can take back (`free`) and those it leaves as they are
 *  (`held`: changed since, or their earlier version no longer kept). A folder
 *  row is never undone itself; the files it lists are. */
export function undoPlan(change) {
  const files = (change.files || []).filter(file => !file.folder)
  return { files, free: files.filter(file => file.undoable), held: files.filter(file => !file.undoable) }
}

/** The confirmation for undoing `change`: `{ title, message, confirmLabel }`,
 *  `confirmLabel` null when nothing can be undone (the dialog only says why). */
export function undoQuestion(change, viewer) {
  const { files, free, held } = undoPlan(change)
  const n = files.length
  const before = formatTime(change.first_at)
  const all = n === 2 ? 'Both' : `All ${n}`
  if (n === 0) {
    // Only a folder: renamed, or deleted with no file History knew in it.
    const deleted = (change.files || []).some(file => file.folder && file.status === 'deleted')
    return {
      title: 'This change can’t be undone',
      message: deleted ? 'Nothing in this folder was kept, so it can’t come back.' : 'A folder’s new name stays: rename it back in Files.',
      confirmLabel: null,
    }
  }
  const reason = file => (file.changed_since
    ? `${baseName(file.path)} (${whoName(file.changed_since, viewer)}, ${formatTime(file.changed_since.at)})`
    : `${baseName(file.path)} (its earlier version is no longer kept)`)
  const heldList = listed(held.map(reason))
  const since = held.every(file => file.changed_since) ? 'changed since' : 'can’t go back'
  if (!free.length) {
    return {
      title: 'This change can’t be undone',
      message: held.length === 1 ? `${heldList} ${since}.` : `${all} files ${since}: ${heldList}.`,
      confirmLabel: null,
    }
  }
  const title = `Undo ${possessive(whoName(change, viewer))} change to ${n === 1 ? baseName(files[0].path) : `${n} files`}?`
  if (held.length) {
    const one = free.length === 1
    return {
      title,
      message: `${heldList} ${since} and ${held.length === 1 ? 'stays as it is' : 'stay as they are'}. The other ${one ? 'file goes' : `${free.length} files go`} back to how ${one ? 'it was' : 'they were'} before ${before}.`,
      confirmLabel: `Undo ${free.length} ${one ? 'file' : 'files'}`,
    }
  }
  if (n === 1) {
    const [file] = files
    const name = baseName(file.path)
    const message = file.status === 'added' ? `${name} is removed again.`
      : file.status === 'deleted' ? `${name} comes back as it was.`
        : file.status === 'renamed' ? `${name} goes back to ${file.prior_path}, as it was before ${before}.`
          : `${name} goes back to how it was before ${before}.`
    return { title, message, confirmLabel: 'Undo' }
  }
  return { title, message: `${all} files go back to how they were before ${before}.`, confirmLabel: 'Undo' }
}

/** Calls `onChange` once a burst of `mobius:project-change` events for
 *  `projectId` on `target` settles into one read: an agent's step announces
 *  each file it writes, and a member's stream each change of a batch at once,
 *  while History reads every page it shows and the opened change's diffs.
 *  Returns the unsubscribe. */
export function followProjectChanges(target, projectId, onChange, { wait = 400 } = {}) {
  let timer = null
  const listener = event => {
    if (String(event?.detail?.projectId) !== String(projectId) || timer != null) return
    timer = setTimeout(() => { timer = null; onChange() }, wait)
  }
  target.addEventListener('mobius:project-change', listener)
  return () => {
    clearTimeout(timer)
    timer = null
    target.removeEventListener('mobius:project-change', listener)
  }
}

/** Ask, then undo the files that can go back, each only while it still holds
 *  what the change left. Resolves `{ status: 'cancelled' }`, `{ status:
 *  'undone', entryId, paths }`, or `{ status: 'changed', path }` when a file
 *  changed before the undo landed (nothing was undone); anything else throws. */
export async function undoChange({ change, viewer, confirm, send }) {
  const question = undoQuestion(change, viewer)
  if (!question.confirmLabel) {
    await confirm({ title: question.title, message: question.message, confirmLabel: null, cancelLabel: 'OK' })
    return { status: 'cancelled' }
  }
  if (!(await confirm(question))) return { status: 'cancelled' }
  const { free } = undoPlan(change)
  try {
    const done = await send({
      paths: free.map(file => file.path),
      expected: Object.fromEntries(free.map(file => [file.path, file.after_revision ?? null])),
    })
    return { status: 'undone', entryId: done?.entry_id ?? null, paths: Array.isArray(done?.paths) ? done.paths : [] }
  } catch (error) {
    if (error?.code === 'file_revision_conflict') return { status: 'changed', path: error.detail?.path || '' }
    if (error?.code === 'changed_since') return { status: 'changed', path: error.detail?.paths?.[0] || '' }
    throw error
  }
}
