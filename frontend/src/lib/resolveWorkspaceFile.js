/* The file a link inside another file points at. Only the open file needs this,
   so it stays out of the shell's first download with workspaceFile.js. */
import { workspaceFilePath } from './workspaceFile.js'

/** Where `href` leads from `folder`, as path parts. Null for web addresses and
 *  anything that climbs past the top. */
function linkedParts(folder, href) {
  if (!href || /^(?:[a-z][a-z\d+.-]*:|\/\/|#|\?)/iu.test(href)) return null
  let target
  try { target = decodeURIComponent(href.replace(/[?#].*$/su, '')) } catch { return null }
  const parts = target.startsWith('/') ? [] : [...folder]
  for (const part of target.split('/')) {
    if (part === '..') { if (!parts.pop()) return null }
    else if (part && part !== '.') parts.push(part)
  }
  return parts
}

/** Relative to `fromPath`'s folder, or an absolute /data path. Null for web
 *  addresses and anything that leaves /data. */
export function resolveWorkspaceFile(fromPath, href) {
  const parts = linkedParts(fromPath.split('/').slice(1, -1), href)
  return parts && workspaceFilePath(`/${parts.join('/')}`)
}

/** The same inside a project, whose files are named from its own top folder.
 *  An absolute path is no project file: `/data/…` is Möbius's own. */
export function resolveProjectFile(fromPath, href) {
  if (href?.startsWith('/')) return null
  return linkedParts(fromPath.split('/').slice(0, -1), href)?.join('/') || null
}
