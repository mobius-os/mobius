/* The copy of a local file that is safe to send in a request. */

/**
 * Reads `file` in the page and returns the same bytes held in memory.
 *
 * Safari from 26.5 sends an empty request, with no error, when FormData holds
 * a File that lives on disk: one picked, dropped, or read back from IndexedDB.
 * The page itself can still read it. Pass the file's name to FormData.append,
 * because a Blob has none. Remove this once every supported Safari has the fix:
 * https://bugs.webkit.org/show_bug.cgi?id=319985
 */
export async function inMemoryCopy(file) {
  return new Blob([await file.arrayBuffer()], { type: file.type })
}
