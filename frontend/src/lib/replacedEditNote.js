/* The words of the small note shown to someone whose edit the newer of two
   clashing edits replaced (backend edit_clashes.note_title / note_line). */

function gapBetween(earlier, later) {
  const seconds = (Date.parse(later) - Date.parse(earlier)) / 1000
  if (!Number.isFinite(seconds) || seconds <= 0) return ''
  if (seconds < 45) return 'seconds '
  if (seconds < 90) return 'a minute '
  if (seconds < 45 * 60) return `${Math.round(seconds / 60)} minutes `
  if (seconds < 90 * 60) return 'an hour '
  if (seconds < 36 * 3600) return `${Math.round(seconds / 3600)} hours `
  return `${Math.round(seconds / 86400)} days `
}

// A project's instructions, memory and skills are named as Settings names
// them; any other file by its path, which tells same-named files apart.
function fileName(path, knowledge) {
  if (path === (knowledge?.paths.instructions ?? 'AGENTS.md')) return 'Instructions'
  if (path === (knowledge?.paths.memory ?? '.mobius/memory.md')) return 'Memory'
  const skill = knowledge?.skills?.find(entry => entry.path === path)
  return skill ? `the ${skill.name} skill` : path
}

export function noteTitle(note, knowledge) {
  return `Your edit in ${fileName(note.path, knowledge)} was replaced`
}

export function noteLine(note) {
  return `${note.kept_by || 'Someone'} changed it ${gapBetween(note.replaced_at, note.kept_at)}after your edit.`
}

/** The places a note quotes, each as [label, text] pairs: what Bring mine back
 * would put there, and what it replaces. Empty when the server has nothing to
 * quote (a picture, or a server that does not say). */
export function notePlaces({ text }) {
  return (text?.places ?? []).map(({ mine, theirs }) => [['Yours', mine || 'Removed'], ['Theirs', theirs || 'Removed']])
}
