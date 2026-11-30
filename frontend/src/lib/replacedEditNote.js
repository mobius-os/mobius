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

export function noteTitle(note) {
  const file = String(note.path || '').split('/').pop() || note.path
  return `Your ${note.thing || 'edit'} in ${file} was replaced`
}

export function noteLine(note) {
  const change = note.kept_choice ? ` to ${note.kept_choice}` : ''
  const yours = note.replaced_choice ? `your ${note.replaced_choice}` : 'your edit'
  return `${note.kept_by || 'Someone'} changed it${change} ${gapBetween(note.replaced_at, note.kept_at)}after ${yours}.`
}
