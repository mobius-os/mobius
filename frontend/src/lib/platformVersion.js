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
 *  The short commit and its date are the Code row's. */
export function versionSummary(view) {
  if (!view) return ''
  const name = channelName(view.channel)
  if (!name) return 'Not set'
  const running = view.running
  const release = view.stable_release?.version
  const detail = running?.version
    || (view.waiting === 'installed_not_in_release' && release ? `newer than ${release}` : '')
    || (running?.behind > 0 ? `${count(running.behind, 'change')} behind` : '')
  return detail ? `${name} · ${detail}` : name
}

/** Why the channel offers no update now, in one sentence; '' when it can. */
export function channelWaitNote(view) {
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

/** The Local changes row: how the running code differs from what it follows. */
export function localChangesSummary(view) {
  const local = view?.local
  if (!local) return 'Unknown until Möbius checks for updates'
  if (!local.files) return 'None'
  const files = count(local.files, 'file')
  return local.commits ? `${count(local.commits, 'change')} in ${files}` : `Edits in ${files}`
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

/** Reads the diff of one summary as `{ key, shown }` or `{ key, error }`, so
 *  a view can tell which summary an answer is for. When the server says the
 *  code changed since that summary, `onVersionChanged` asks for a new one. */
export async function readLocalChanges(local, { fetchDiff, onVersionChanged }) {
  const key = localChangesKey(local)
  try {
    const response = await fetchDiff({ head: local.head_sha, comparison: local.comparison_sha, tree: local.tree_sha })
    if (response.ok) return { key, shown: await response.json() }
    const body = await response.json().catch(() => null)
    if (response.status === 409 && body?.detail?.code === 'version_changed') onVersionChanged?.()
    return { key, error: detailMessage(body, 'Could not show the local changes. Try again.') }
  } catch (cause) {
    return { key, error: cause instanceof TypeError ? 'Couldn’t reach Möbius. Try again.' : 'Could not show the local changes. Try again.' }
  }
}
