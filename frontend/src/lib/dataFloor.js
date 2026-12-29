// The server refuses data older than its upgrade floor
// (backend/app/data_floor.py) and then answers no ordinary request. The copy names no version: the floor is kept in one
// place, on the server. Signed out, the shell learns of the refusal from the
// 503 of its setup check; signed in, from /api/version. A database the server
// could not check has another reason, so this screen never calls it old.

export const DATA_FLOOR_REASON = 'data_floor_not_met'

export const DATA_FLOOR_COPY = {
  title: 'This Möbius can’t open your data',
  message:
    'Your data comes from an older Möbius version that this version can’t ' +
    'read. Nothing was changed. To keep using Möbius, go back to the version ' +
    'you used before this update.',
}

/** The degraded reason a refused API response names, or null. Never throws. */
export async function readDegradedReason(response) {
  if (response?.status !== 503) return null
  try {
    const body = await response.json()
    return typeof body?.reason === 'string' ? body.reason : null
  } catch {
    return null
  }
}

/** True when the server refused to start on data older than its floor. */
export function refusesOldData({ setupError = null, version = null } = {}) {
  return setupError?.reason === DATA_FLOOR_REASON
    || version?.degraded_reason === DATA_FLOOR_REASON
}
