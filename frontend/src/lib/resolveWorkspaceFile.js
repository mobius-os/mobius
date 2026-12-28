/* The file a link inside another file points at. Only the open file needs this,
   so it stays out of the shell's first download with workspaceFile.js. */
import { workspaceFilePath } from './workspaceFile.js'

/** Relative to `fromPath`'s folder, or an absolute /data path. Null for web
 *  addresses and anything that leaves /data. */
export function resolveWorkspaceFile(fromPath, href) {
  if (!href || /^(?:[a-z][a-z\d+.-]*:|\/\/|#|\?)/iu.test(href)) return null
  let target
  try { target = decodeURIComponent(href.replace(/[?#].*$/su, '')) } catch { return null }
  const parts = target.startsWith('/') ? [] : fromPath.split('/').slice(1, -1)
  for (const part of target.split('/')) {
    if (part === '..') { if (!parts.pop()) return null }
    else if (part && part !== '.') parts.push(part)
  }
  return workspaceFilePath(`/${parts.join('/')}`)
}
