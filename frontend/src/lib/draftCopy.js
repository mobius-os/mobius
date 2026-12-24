// Characters a new project name may not hold: line breaks, tabs and
// invisible ones, except the joiners some scripts and emoji are written with
// (the server's rule, project_names.py). A file made before the rule can
// still carry them.
const HIDDEN_IN_NAMES = /(?![\u200c\u200d])[\p{Cc}\p{Cf}]/gu

/** A name for the copy a kept draft of `path` is saved under, one the
 * server accepts whatever the file itself is called. */
function draftCopyName(path, stamp) {
  const name = path.slice(path.lastIndexOf('/') + 1).replace(HIDDEN_IN_NAMES, '')
  const dot = name.lastIndexOf('.')
  const stem = dot > 0 ? name.slice(0, dot) : name
  const suffix = dot > 0 ? name.slice(dot) : ''
  return `${stem}-draft-${stamp}${suffix}`
}

/** Save the draft of `path` as a new file beside it and return where it
 * went. When the file's folder is gone too and could not be made again
 * under its old name, the copy goes to the top of the project instead.
 * `write(target)` rejects with the server's refusal. */
export async function saveDraftCopy(path, write, now = new Date()) {
  const name = draftCopyName(path, now.toISOString().slice(11, 19).replaceAll(':', ''))
  const beside = path.slice(0, path.lastIndexOf('/') + 1) + name
  try {
    await write(beside)
    return beside
  } catch (cause) {
    if (beside === name || !['name_hides_characters', 'name_reads_the_same'].includes(cause?.code)) throw cause
    await write(name)
    return name
  }
}
