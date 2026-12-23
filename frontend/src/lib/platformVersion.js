/** Owner wording for Settings' Version row (GET /api/platform/version), its
 *  changes sheet, and Return and the saved changes it keeps. */

export const RELEASE_CHANNELS = [
  { id: 'stable', name: 'Stable', detail: 'Tested releases. Updates arrive when a release is finished.' },
  { id: 'main', name: 'Main', detail: 'Every change as soon as it lands. Newest, less tested.' },
]

export const CHANNEL_SWITCH_HINT = 'Switching installs nothing and never moves Möbius back to an older version. '
  + 'The next update follows the channel you choose. If this Möbius is newer than the latest Stable release, '
  + 'it stays as it is until a Stable release includes it.'

export const STABLE_NOT_HOSTED = 'Stable releases are not available on hosted Möbius yet.'

/** "1 file", "2 files". */
export function count(value, word) {
  return `${value} ${word}${value === 1 ? '' : 's'}`
}

export function channelName(channel) {
  return RELEASE_CHANNELS.find(option => option.id === channel)?.name || null
}

/** The Version row: the channel, then where the running code stands on it.
 *  The short commit and its date are the Code row's. A release name never
 *  hides how far behind the channel the code is. After a saved switch whose
 *  details were not read again, only the channel is known. */
export function versionSummary(view) {
  if (!view) return ''
  const name = channelName(view.channel)
  if (!name) return 'Not set'
  if (view.details_stale) return name
  const running = view.running
  const release = view.stable_release?.version
  const detail = [
    running?.version || (view.waiting === 'installed_not_in_release' && release ? `newer than ${release}` : ''),
    running?.behind > 0 ? `${count(running.behind, 'change')} behind` : '',
  ].filter(Boolean).join(', ')
  return detail ? `${name} · ${detail}` : name
}

/** Said under the rows while the details of a saved switch could not be read
 *  again; '' otherwise. */
export function staleDetailsNote(view, readFailed) {
  return view?.details_stale && readFailed
    ? `Saved: ${channelName(view.channel)}. The details for it could not be read yet, so the rest of this section may be out of date.`
    : ''
}

/** Why the channel offers no update now, in one sentence; '' when it can. */
export function channelWaitNote(view) {
  if (view?.details_stale) return ''
  const release = view?.stable_release?.version
  switch (view?.waiting) {
    case 'installed_not_in_release':
      return `This Möbius is newer than Stable ${release || 'release'}. It stays as it is and updates when a Stable release includes it.`
    case 'no_finished_release':
      return 'No Stable release is known yet. Check for updates to look for one; until then Möbius stays as it is.'
    case 'release_not_on_stable':
    case 'release_image_unknown':
      return 'The latest Stable release could not be verified, so Möbius stays as it is.'
    case 'channel_record_unreadable':
      return 'The saved channel could not be read, so no update is offered. Choose Main or Stable again.'
    default:
      return ''
  }
}

/** How many changes Return would save: each local commit, and the
 *  uncommitted files as one more. */
export function localChangeCount(local) {
  if (!local?.files) return 0
  const uncommitted = local.uncommitted ?? !local.commits
  return (local.commits || 0) + (uncommitted ? 1 : 0)
}

/** The Version row's second line: the local changes, then the saved sets.
 *  Nested checkouts with no commit yet cannot be read and are counted apart. */
export function localChangesSummary(view) {
  const local = view?.local
  const saved = view?.saved > 0 ? ` · ${view.saved} saved` : ''
  if (!local) {
    return (view?.local_unavailable === 'unreadable'
      ? 'Local changes could not be read. Check for updates to try again.'
      : 'Local changes unknown until Möbius checks for updates') + saved
  }
  const leftOut = local.left_out?.length ? `${count(local.left_out.length, 'folder')} left out` : ''
  const changes = local.files
    ? `${count(localChangeCount(local), 'local change')} in ${count(local.files, 'file')}`
    : leftOut ? '' : 'No local changes'
  return [changes, leftOut].filter(Boolean).join(', ') + saved
}

/** Whether there is a diff for the changes view to show. */
export function hasLocalChanges(view) {
  return view?.local?.files > 0 || view?.local?.left_out?.length > 0
}

/** Names the folders the changes view could not read, in one sentence. */
export function leftOutNote(paths) {
  if (!paths?.length) return ''
  const one = paths.length === 1
  return `Left out: ${paths.join(', ')}. ${one ? 'It is a separate Git checkout' : 'Each is a separate Git checkout'}`
    + ` with no commit yet, so ${one ? 'its' : 'their'} files cannot be compared.`
}

/** The official version Return runs: the channel and its release or commit. */
export function returnTarget(view) {
  const name = channelName(view?.channel) || 'Main'
  return `${name} ${view?.running?.version || view?.local?.comparison_sha?.slice(0, 7) || ''}`.trim()
}

/** Why Return cannot run now, in one sentence; '' when it can. */
export function returnBlockedReason(view) {
  if (view?.waiting === 'installed_not_in_release') {
    return 'Stable takes over when a release includes this version. Going back to an older Stable would need a database downgrade, which Möbius never does.'
  }
  // Git cannot save one, so Return refuses it (local_changes_nested_checkout).
  const nested = view?.local?.left_out
  if (nested?.length) {
    return `A Git folder inside Möbius has no commits yet: ${nested.join(', ')}. Commit or remove it, then try again.`
  }
  return ''
}

const SAVED_NAME = /^saved-(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})\d*Z-(main|stable)-[0-9a-f]{8}$/

/** When a saved set was made, from its name; null for any other name. */
export function savedAt(name) {
  const match = SAVED_NAME.exec(name || '')
  if (!match) return null
  const [, year, month, day, hour, minute, second] = match
  return new Date(Date.UTC(+year, +month - 1, +day, +hour, +minute, +second))
}

/** A saved set's name for the owner: "Saved 18 Dec, 10:31" in their time. */
export function savedLabel(when, { timeZone } = {}) {
  const date = when instanceof Date ? when : savedAt(when) || new Date(when)
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-GB', {
    day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone,
  }).formatToParts(date).map(part => [part.type, part.value]))
  return `Saved ${parts.day} ${parts.month}, ${parts.hour}:${parts.minute}`
}

/** Whether restoring a saved set would bring anything back, as a pill. */
export function savedStatus(set) {
  if (set?.status === 'included') return { text: 'Already included', tone: 'ok' }
  if (set?.status === 'partly') return { text: `Partly included (${set.included} of ${set.units?.length || 0})`, tone: 'warn' }
  return { text: 'Ready to restore', tone: '' }
}

/** One line under a saved set: where it was made and how big it is. */
export function savedDetail(set) {
  const where = `${channelName(set?.channel) || 'Main'} ${set?.base_sha?.slice(0, 7) || ''}`.trim()
  return `from ${where} · ${count(set?.files || 0, 'file')} +${set?.insertions || 0} −${set?.deletions || 0}`
}

/** What restoring does with one change of a saved set. */
export function savedUnitState(state) {
  if (state === 'included') return { text: 'Already in this version', tone: 'ok' }
  if (state === 'conflict') return { text: 'Conflicts', tone: 'bad' }
  return { text: 'Will be restored', tone: '' }
}

/** Whether a finished Return or Restore still needs a restart to run. */
export function needsRestart(activation) {
  return !activation || activation.level !== 'live'
}

/** The sentence after a Return. */
export function returnDone(result) {
  const restart = needsRestart(result?.activation) ? ' Restart Möbius to finish.' : ''
  return `Done. Your changes are saved as “${savedLabel(result?.saved)}”.${restart}`
}

/** The sentence after a Restore that brought changes back or found them in. */
export function restoreDone(result) {
  if (result?.state === 'included') return 'These changes are already in this version, so nothing was changed.'
  const skipped = result?.included
    ? `; ${result.included} ${result.included === 1 ? 'was' : 'were'} already in this version and skipped`
    : ''
  const restart = needsRestart(result?.activation) ? ' Restart Möbius to finish.' : ''
  return `Restored ${count(result?.restored || 0, 'change')}${skipped}.${restart}`
}

/** Said when a restore stopped at a conflict: it waits for an agent. */
export function restoreConflict(paths) {
  const where = paths?.length ? ` in ${paths.join(', ')}` : ''
  return `Restoring stopped at a conflict${where}. Your saved set is unchanged and nothing else moved.`
}

/** Sends one change request. Resolves to `{ ok: true, body }`, or to
 *  `{ ok: false, code, message }` with the server's sentence. */
export async function sendChange(request, fallback) {
  let response
  try {
    response = await request()
  } catch (cause) {
    return { ok: false, code: '', message: cause instanceof TypeError ? UNREACHABLE : fallback }
  }
  const body = response.status === 204 ? null : await response.json().catch(() => null)
  if (response.ok) return { ok: true, body }
  return { ok: false, code: body?.detail?.code || '', message: detailMessage(body, fallback) }
}

/** What the changes view compares with, for its opening sentence. */
export function comparedWith(view) {
  const release = view?.running?.version
  const target = release
    ? `Stable ${release}, the release it is based on`
    : `${view?.local?.comparison_sha?.slice(0, 7)}, the official version it is based on`
  return `How the code this Möbius runs differs from ${target}. Viewing it changes nothing.`
}

function detailMessage(body, fallback) {
  const detail = body?.detail
  return detail?.message || (typeof detail === 'string' && detail) || fallback
}

/** The server's sentence for a failed read or a refused switch. */
export async function responseError(response, fallback) {
  return detailMessage(await response.json().catch(() => null), fallback)
}

/** Names the summary a changes view belongs to: the commit, the official
 *  version it is compared with, and the working tree the counts describe. */
export function localChangesKey(local) {
  return [local?.head_sha, local?.comparison_sha, local?.tree_sha].join(':')
}

const UNREACHABLE = 'Couldn’t reach Möbius. Try again.'

/** Reads the diff of one summary, so a view can tell which summary an answer
 *  is for. Resolves to `{ key, shown }`, to `{ key, error, retry: true }`, or
 *  to `{ key, moved: true }` when `readSummary` returned a different summary,
 *  which the view then shows and asks about instead.
 *
 *  `refreshFirst` reads the summary before the diff, as a retry does. When
 *  the server says the code changed since the summary, `refreshOnChange`
 *  reads it again once by itself; a second change, or a summary that could
 *  not be read, is an error with a retry rather than a loop. */
export async function readLocalChanges(local, { fetchDiff, readSummary, refreshFirst = false, refreshOnChange = true }) {
  const key = localChangesKey(local)
  if (refreshFirst) {
    let fresh
    try {
      fresh = await readSummary()
    } catch (cause) {
      return { key, error: cause instanceof TypeError ? UNREACHABLE : 'Could not read the local changes again. Try again.', retry: true }
    }
    if (localChangesKey(fresh?.local) !== key) return { key, moved: true }
  }
  let response, body
  try {
    response = await fetchDiff({ head: local.head_sha, comparison: local.comparison_sha, tree: local.tree_sha })
    if (response.ok) return { key, shown: await response.json() }
    body = await response.json().catch(() => null)
  } catch (cause) {
    return { key, error: cause instanceof TypeError ? UNREACHABLE : 'Could not show the local changes. Try again.', retry: true }
  }
  if (response.status === 409 && body?.detail?.code === 'version_changed') {
    if (refreshOnChange && !refreshFirst) {
      return readLocalChanges(local, { fetchDiff, readSummary, refreshFirst: true, refreshOnChange: false })
    }
    return { key, error: 'Möbius changed again while its changes were read. Try again.', retry: true }
  }
  return { key, error: detailMessage(body, 'Could not show the local changes. Try again.'), retry: true }
}
