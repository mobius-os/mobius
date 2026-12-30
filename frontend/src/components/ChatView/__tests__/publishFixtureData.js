// An invented publication for the publish card and sheet fixtures: its
// changed files as the server lists them (by path),
// and a fake owner changes read (/api/owner-grants/publish-changes) over them.
// File 3 has three pages; every patch has a line far wider than a phone.
import { json } from './ownerFakeServer.js'

export const publication = { app_id: 7, record_id: 'rec-notes', approval_sha256: 'a'.repeat(64) }

export function publishList(count) {
  return Array.from({ length: count }, (_, i) => {
    if (i === 0) return { path: '.github/workflows/release.yml', status: 'modified', added: 3, removed: 1, binary: false, submodule: false }
    if (i === 1) return { path: 'docs/screenshots/winter-release.png', status: 'added', added: null, removed: null, binary: true, submodule: false, size: 48213 }
    if (i === 2) return { path: 'vendor/theme', status: 'modified', added: null, removed: null, binary: false, submodule: true }
    return { path: `notes/${String(i).padStart(4, '0')}-${'area/'.repeat(i % 4)}changelog-entry-with-a-long-name.md`,
      status: i % 7 ? 'modified' : 'added', added: 4 + (i % 30), removed: i % 7 ? i % 5 : 0, binary: false, submodule: false }
  })
}

// One file only an earlier commit held: counted on the card, named on the sheet (publishEarlier).
export function publishChanges(list) {
  return { files: list.length, added: list.reduce((sum, file) => sum + (file.added || 0), 0),
    removed: list.reduce((sum, file) => sum + (file.removed || 0), 0), earlier: 1, list }
}

export const publishEarlier = [{ path: 'notes/.draft-credentials.txt', status: 'removed_again' }]

const patch = (file, page) => [
  ...(page === 1 ? [`diff --git a/${file.path} b/${file.path}`, `--- a/${file.path}`, `+++ b/${file.path}`] : []),
  `@@ -${page * 10},4 +${page * 10},5 @@ part ${page}`,
  ' ## Winter release',
  '-Grouped by date.',
  `+Grouped by area: ${'every entry links its guide, its author and its date; '.repeat(6)}`,
  '+<b>Not markup</b> & stays text',
  ' End of section.',
  '',
].join('\n')

/** The fake read: `state.changed` makes it refuse as the server does once the
 * record changed. */
export async function servePublishChanges(options, list, state) {
  const body = JSON.parse(options.body)
  state.reads.push(body)
  if (state.changed || body.approval_sha256 !== publication.approval_sha256) {
    return json({ detail: { code: 'owner_grant_changed', message: 'This changed after you looked. Review it again.' } }, 409)
  }
  const file = list.find(entry => entry.path === body.path)
  if (!file) return json({ detail: 'That file is not part of the reviewed changes.' }, 404)
  if (file.binary || file.submodule) return json({ path: file.path, page: 1, pages: 1, patch: null })
  return json({ path: file.path, page: body.page, pages: file === list[3] ? 3 : 1, patch: patch(file, body.page) })
}

export const publishContext = '“Group the changelog by area”'

export const publishLinks = [{ label: 'See it in Contribute', url: '/shell/?app=contribute&intent=review%3Anotes-by-area' }]

export const publishFacts = [
  { label: 'Pushes', value: 'version 1a2b3c4 to acme/notes, branch notes-by-area' },
  { label: 'Opens', value: 'a draft pull request on acme/notes' },
  { label: 'Reviewers', value: 'Nobody is asked while it is a draft.' },
  { label: 'Title, exactly as posted', value: 'Group the changelog by area' },
  { label: 'Follow-ups', value: 'Off.' },
  { label: 'Description, exactly as posted', value: 'Moves each entry under its area.\n\nLabels: release\nFollow-ups: on\n    indented code keeps its spaces' },
]
