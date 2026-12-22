// Files whose last typing is still being settled after their editor let go of
// it: a co-editing session keeps sending what the server has not confirmed,
// and what it cannot deliver goes to an ordinary save (ProjectFinder
// `liveEnded`). Until both are done the file waits to open, in this editor or
// one opened since: typing made in it before would be newer work without that
// typing, which landing late would then land twice, or replace the newer.
//
// Only this page's: what a closed page leaves is kept in the browser
// (projectFileDrafts.js).

const settling = new Map()
const keyOf = (sourceId, path) => `${sourceId}\n${path}`

/** The file's typing is being settled from now on. Returns `done()`. */
export function startSettling(sourceId, path) {
  const key = keyOf(sourceId, path)
  let done
  const settled = new Promise(resolve => { done = resolve })
  settling.set(key, settled)
  return () => {
    if (settling.get(key) === settled) settling.delete(key)
    done()
  }
}

/** While the file's typing is being settled, a promise that resolves once it is; otherwise null. */
export const settlingTyping = (sourceId, path) => settling.get(keyOf(sourceId, path)) ?? null
