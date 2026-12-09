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

export function blocksAttachmentSubmission(chips = []) {
  return chips.some(chip => chip.status === 'uploading' || chip.status === 'error')
}
