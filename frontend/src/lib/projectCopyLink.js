/* A project copy's link in the address, which the app reads as it starts. What
   only the copy pages use is in projectCopies.js, outside the shell's first
   download (scripts/check-bundle-budget.mjs). */
export function readProjectCopyRequest(href) {
  try { return new URLSearchParams(new URL(href).hash.slice(1)).get('project-copy') || '' } catch { return '' }
}

export function clearProjectCopyRequest(href) {
  const url = new URL(href)
  const fragment = new URLSearchParams(url.hash.slice(1))
  fragment.delete('project-copy')
  url.hash = fragment.toString()
  return url.href
}

const PENDING_COPY_KEY = 'mobius:pending-project-copy'

/** Keep one incoming copy in tab-local memory across the external identity redirect, never a query. */
export function rememberProjectCopyRequest(href, session) {
  const request = readProjectCopyRequest(href)
  if (request) {
    try { session.setItem(PENDING_COPY_KEY, request) } catch { /* the original fragment still owns local login */ }
  }
  return request
}

/** Consume once on entering the owner's shell; cancel and success must not reopen a stale import. */
export function consumeProjectCopyRequest(href, session) {
  const incoming = readProjectCopyRequest(href)
  let remembered = ''
  try { remembered = session.getItem(PENDING_COPY_KEY) || ''; session.removeItem(PENDING_COPY_KEY) } catch { /* unavailable tab storage leaves the incoming fragment usable */ }
  return incoming || remembered
}
