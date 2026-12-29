// Fixed-name `public/` files the shell asks for with their content revision
// (src/lib/publicFile.js explains why). The revision is the one Workbox records
// in the precache manifest, an md5 of the bytes, so the service worker can tell
// whether its saved copy is the one a page wants. `check-offline-build.mjs`
// holds the two together.
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import path from 'node:path'

export const REVISIONED_PUBLIC_FILES = Object.freeze([
  'moebius.png',
  'mobius-runtime.js',
  'walkthrough/halloween-mobius.svg',
])

export function publicFileRevisions(publicDir) {
  return Object.fromEntries(REVISIONED_PUBLIC_FILES.map(name => [
    name,
    createHash('md5').update(readFileSync(path.join(publicDir, name))).digest('hex'),
  ]))
}
