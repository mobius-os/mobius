/* A picture file under /data, as an address an <img> can show. */
import { isEphemeralAuth } from '../api/client.js'
import { openWorkspaceFile, pictureUrl } from './workspaceFileReader.js'
import { isOwnerWorkspace } from './workspaceStorage.js'

function dataUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(reader.result)
    reader.onerror = () => reject(reader.error)
    reader.readAsDataURL(blob)
  })
}

/** The picture's contents as a data: address: several viewers can hold one
 * without any of them having to know when to release it. */
export async function workspacePictureSrc(path, signal) {
  // Only the owner's own session reads /data. In a shared or remote project's
  // chat the path is not this reader's, or names a file on another Möbius.
  if (!isOwnerWorkspace() || isEphemeralAuth()) throw new Error('Only the owner can see this picture.')
  const file = await openWorkspaceFile(path, signal)
  if (file.kind !== 'image') throw new Error(file.message || 'This file is not a picture.')
  return file.blob ? dataUrl(file.blob) : pictureUrl(file)
}
