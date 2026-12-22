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

/** Why an undo did not happen: later work is on the same lines. */
export function clashText({ paths = [], titles = [] }) {
  const quoted = titles.slice(0, 2).map(title => `“${title}”`).join(' and ')
  const later = titles.length > 2 ? `${quoted} and ${titles.length - 2} more` : quoted || 'A later change'
  const where = paths.length === 1 ? paths[0] : fileCountLabel(paths.length)
  return `${later} later changed the same lines in ${where}, so nothing was undone. Undo the later change first, or ask your agent to undo only this one.`
}
