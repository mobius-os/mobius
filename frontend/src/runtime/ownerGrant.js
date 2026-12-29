// Owner confirmation of one sensitive action. The shell shows the owner a
// sheet outside this frame; only the owner's tap records a short-lived, single-use
// grant on the server. The frame never receives the grant: it repeats its normal request.
import { makeShellSheet } from './shellSheet.js'

export function makeOwnerGrant() {
  const sheet = makeShellSheet({
    name: 'owner-grant', unansweredCode: 'owner_grant_unanswered', failure: 'Confirmation failed.',
  })
  return {
    request(action, scope = {}, body = {}) {
      if (typeof action !== 'string' || !action) return Promise.reject(new Error('Action is required.'))
      return sheet.ask({ action, scope, body })
    },
    _destroy: sheet._destroy,
  }
}
