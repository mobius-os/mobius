/** Owner wording for Settings' Version row (GET /api/platform/version). */

export const RELEASE_CHANNELS = [
  { id: 'main', name: 'Latest', detail: 'Every change as soon as it lands. Newest, less tested.' },
  { id: 'stable', name: 'Stable', detail: 'Tested releases. Updates arrive when a release is finished.' },
]

export const STABLE_NOT_HOSTED = 'Stable releases are not available on hosted Möbius yet.'

export function channelName(channel) {
  return RELEASE_CHANNELS.find(option => option.id === channel)?.name || null
}

/** The release the running code is, when it is one; '' otherwise. The short
 *  commit and its date are the update row's. */
export function runningRelease(view) {
  return (!view?.details_stale && view?.running?.version) || ''
}

/** Said after a saved switch, which by itself installs nothing. */
export function channelSavedNote(channel) {
  return `Saved. The next update follows ${channelName(channel)}.`
}

/** Said under the row while the details of a saved switch could not be read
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
      return 'The saved channel could not be read, so no update is offered. Choose Latest or Stable again.'
    default:
      return ''
  }
}

/** The server's sentence for a failed read or a refused switch. */
export async function responseError(response, fallback) {
  const detail = (await response.json().catch(() => null))?.detail
  return detail?.message || (typeof detail === 'string' && detail) || fallback
}
