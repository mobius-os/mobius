/* Separate uploaded references from local bytes before a chat write. */
export function attachmentMetadata({ name, size, mime_type }) {
  return { name, size, mime_type }
}

export function chatAttachmentPayload(chips = []) {
  return {
    attachments: chips.filter(chip => chip.status === 'done').map(attachmentMetadata),
    files: chips.filter(chip => chip.status === 'deferred').map(chip => ({ name: chip.name, blob: chip.sourceFile })),
  }
}

export function deferredFileMetadata(files = []) {
  return files.map(file => ({ name: file.name, size: file.blob.size, mime_type: file.blob.type, pending_upload: true }))
}

/** One key per file of a message, in order. Local files can share a name (two
 * pasted `image.png`), so the key also counts earlier files with that name. */
export function attachmentKeys(files = []) {
  const seen = new Map()
  return files.map(({ name }) => {
    const nth = seen.get(name) || 0
    seen.set(name, nth + 1)
    return `${nth}:${name}`
  })
}

export function attachmentKeyName(key) {
  return key.slice(key.indexOf(':') + 1)
}

export function blocksAttachmentSubmission(chips = []) {
  return chips.some(chip => chip.status === 'uploading' || chip.status === 'error')
}
