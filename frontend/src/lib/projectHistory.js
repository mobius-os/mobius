/* The versions Möbius saves of a project by itself (backend
   project_history): how the project's Changes reads and words them. */
import { api, jsonOrThrow } from '../api/client.js'

export const projectHistoryKey = projectId => ['projects', 'history', String(projectId)]

/** The project's versions, newest first, a page at a time; the first page says
 *  whether Möbius keeps them for this project (`recorded`). */
export function projectHistoryQuery(projectId) {
  return {
    queryKey: [...projectHistoryKey(projectId), 'list'],
    queryFn: async ({ pageParam, signal }) => jsonOrThrow(
      await api.projects.history(projectId, pageParam, { signal }), 'Changes failed:',
    ),
    initialPageParam: null,
    getNextPageParam: page => (page.more ? page.versions.at(-1).id : undefined),
    staleTime: 5_000,
  }
}

/** The versions the list shows. Undoing one, and putting it back, are saved as
 *  versions too, but read as what became of the one they are about. */
export function listedVersions(pages) {
  return (pages || []).flatMap(page => page.versions || []).filter(version => !version.undoes)
}

export function versionTotals(version) {
  const counted = version.files.filter(file => file.additions != null)
  return {
    additions: counted.reduce((sum, file) => sum + file.additions, 0),
    deletions: counted.reduce((sum, file) => sum + file.deletions, 0),
    truncated: version.files.length < version.file_count,
  }
}

/** Who changed the version's files: one person or agent, or everyone who
 *  worked on the same files. */
export function versionAuthor(version) {
  const names = [...version.authors].sort((a, b) => Number(b.you) - Number(a.you)).map(author => {
    if (author.you) return author.agent ? 'Your agent' : 'You'
    return author.agent ? `${author.name}’s agent` : author.name
  })
  if (names.length > 2) return `${names[0]} and ${names.length - 1} others`
  return names.join(' and ')
}

export function fileCountLabel(count) {
  return `${count} ${count === 1 ? 'file' : 'files'}`
}

/** The line under a version's title: who it is by and where. A title that
 *  already names its one file is not told it again. */
export function versionDetail(version) {
  if (version.undone_by) return 'Undone'
  if (version.first) return fileCountLabel(version.file_count)
  const by = versionAuthor(version)
  const files = [...version.files].sort((a, b) => Number(b.status === 'added') - Number(a.status === 'added'))
  const first = files[0]?.path
  if (!first || (version.file_count === 1 && version.title.includes(first))) return by
  const name = first.split('/').pop()
  return `${by} · ${version.file_count > 1 ? `${name} and ${version.file_count - 1} more` : name}`
}

/** The files that only began or stopped being kept with this version, which
 *  its Undo leaves alone. */
export function asideText({ aside = [], aside_count: count = 0 }) {
  if (!count) return ''
  const names = count > aside.length ? [...aside, `${count - aside.length} more`] : aside
  return `Möbius started or stopped keeping changes to ${listed(names)} here. Undo leaves ${count === 1 ? 'that file' : 'those files'} as ${count === 1 ? 'it is' : 'they are'}.`
}

const listed = names => (names.length > 1 ? `${names.slice(0, -1).join(', ')} and ${names.at(-1)}` : names[0])

/** What to say of an undo (or of putting one back) that did not simply
 *  happen; '' when it did. */
export function undoNote(version, { changed, missed = [] }) {
  const back = !!version.undone_by
  if (missed.length) {
    const names = listed(missed.length > 3 ? [...missed.slice(0, 2), `${missed.length - 2} more files`] : missed)
    const what = back ? 'put back' : 'undone'
    return `${names} couldn’t be changed, so ${changed ? `this is only partly ${what}` : `nothing was ${what}`}. Try again in a moment.`
  }
  if (changed) return ''
  return back ? 'Already put back: the project’s files have this change.' : 'Already undone: the project’s files no longer have this change.'
}

/** Why an undo did not happen: something now has the name of one of its files,
 *  or later work is on the same lines. */
export function clashText({ paths = [], titles = [], taken = {} }) {
  const [[path, blocker] = []] = Object.entries(taken)
  if (path) {
    return `${blocker === path ? `Something else is now at ${path}` : `“${blocker}” is now in the way of ${path}`}, so nothing was undone. Move or rename it first.`
  }
  const quoted = titles.slice(0, 2).map(title => `“${title}”`).join(' and ')
  const where = paths.length === 1 ? paths[0] : fileCountLabel(paths.length)
  // Of a change that is not one of the list's.
  if (!quoted) return `The same lines in ${where} have changed since, so nothing was undone. Ask your agent to undo only this one.`
  const later = titles.length > 2 ? `${quoted} and ${titles.length - 2} more` : quoted
  return `${later} later changed the same lines in ${where}, so nothing was undone. Undo the later change first, or ask your agent to undo only this one.`
}
