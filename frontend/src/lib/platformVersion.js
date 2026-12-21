/** Owner wording for Settings' Version rows (GET /api/platform/version). */

export const RELEASE_CHANNELS = [
  { id: 'stable', name: 'Stable', detail: 'Tested releases. Updates arrive when a release is finished.' },
  { id: 'main', name: 'Main', detail: 'Every change as soon as it lands. Newest, less tested.' },
]

export const CHANNEL_SWITCH_HINT = 'Switching installs nothing and never moves Möbius back to an older version. '
  + 'The next update follows the channel you choose. If this Möbius is newer than the latest Stable release, '
  + 'it stays as it is until a Stable release includes it.'

export const STABLE_NOT_HOSTED = 'Stable releases are not available on hosted Möbius yet.'

function count(value, word) {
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

/** The Local changes row: how the running code differs from what it follows.
 *  Nested checkouts with no commit yet cannot be read and are counted apart. */
export function localChangesSummary(view) {
  const local = view?.local
  if (!local) {
    return view?.local_unavailable === 'unreadable'
      ? 'Could not be read. Check for updates to try again.'
      : 'Unknown until Möbius checks for updates'
  }
  const leftOut = local.left_out?.length ? `${count(local.left_out.length, 'folder')} left out` : ''
  if (!local.files) return leftOut || 'None'
  const files = count(local.files, 'file')
  const changes = local.commits ? `${count(local.commits, 'change')} in ${files}` : `Edits in ${files}`
  return leftOut ? `${changes}, ${leftOut}` : changes
}

/** Whether there is anything for the changes view to show. */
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
