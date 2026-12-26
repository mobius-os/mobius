/**
 * Addresses for `public/` files whose name never changes.
 *
 * A refreshed page can run while the previous service worker is still in
 * charge (the update leash in sw.js), and that worker answers a bare fixed name
 * from its older saved copy. The content revision in the address makes the page
 * ask for the bytes it was built with: a worker holding that exact revision
 * serves its copy, any other lets the request reach the server.
 */

// Injected by vite.config.js from scripts/public-file-revisions.mjs. Absent in
// the dev server and unit tests, where no service worker keeps old copies.
/* global __PUBLIC_FILE_REVISIONS__ */
const REVISIONS = typeof __PUBLIC_FILE_REVISIONS__ === 'undefined' ? {} : __PUBLIC_FILE_REVISIONS__

export function publicFileUrl(name, revisions = REVISIONS) {
  const url = `${import.meta.env?.BASE_URL || '/'}${name}`
  return revisions[name] ? `${url}?v=${revisions[name]}` : url
}

export const MOBIUS_LOGO_URL = publicFileUrl('moebius.png')
export const MOBIUS_RUNTIME_URL = publicFileUrl('mobius-runtime.js')
