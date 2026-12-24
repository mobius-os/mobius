import { apiFetch, chatPath, getToken } from '../../api/client.js'
import { outboxPrincipalKey, outboxRequestPath, resolveOutboxFiles, REPLAY_TIMEOUT_MS } from './chatOutbox.js'
import { attachmentMetadata } from './chatAttachmentPayload.js'
import { requireDeliveryReady } from '../../lib/connectivityStore.js'
import { inMemoryCopy } from '../../lib/uploadFile.js'

export async function uploadStagedFiles(chatId, files, { signal } = {}) {
  // Checked before reading: a file picked offline has met no limit yet, and
  // reading a huge one can get the page killed on a phone.
  const limits = await apiFetch(`${chatPath(chatId)}/upload-limits`, { signal, timeoutMs: 15_000 })
  if (!limits.ok) return { response: limits }
  const { max_bytes: maxBytes, max_request_bytes: maxRequestBytes } = await limits.json()
  const totalBytes = files.reduce((sum, file) => sum + file.blob.size, 0)
  if (totalBytes > maxRequestBytes || files.some(file => file.blob.size > maxBytes)) {
    return { response: new Response(null, { status: 413 }) }
  }
  const form = new FormData()
  try {
    for (const file of files) form.append('files', await inMemoryCopy(file.blob), file.name)
  } catch {
    // A file this device can no longer read is a refusal, not lost transport:
    // retrying it would hold back every later queued message.
    return { response: new Response(null, { status: 422 }) }
  }
  const response = await apiFetch(`${chatPath(chatId)}/uploads`, {
    method: 'POST', body: form, signal, timeoutMs: 120_000,
  })
  if (!response.ok) return { response }
  const items = await response.json()
  if (!Array.isArray(items) || items.length !== files.length || items.some(item => !item?.name)) {
    throw new Error('Upload did not confirm every attachment.')
  }
  return { attachments: items.map(attachmentMetadata) }
}

// Network ownership for chatOutbox stays in this tiny adapter so the durable
// state machine remains directly testable without Vite's build-time client
// environment. apiFetch supplies the current owner/embed credential and owns
// expired-session cleanup; the outbox supplies the bounded AbortSignal.
export async function requestOutboxDelivery(record, { signal } = {}) {
  let body = record.body
  if (record.files?.length) {
    const uploaded = await uploadStagedFiles(record.chatId, record.files, { signal })
    // 410 means "already gone" for the message protocol, not the upload.
    // A missing upload must never be treated as an accepted message.
    if (uploaded.response) return uploaded.response.status === 410
      ? new Response(null, { status: 422 }) : uploaded.response
    body = await resolveOutboxFiles(record, uploaded.attachments)
    if (outboxPrincipalKey(getToken()) !== record.principalKey || !requireDeliveryReady()) {
      throw new Error('Delivery is no longer ready.')
    }
  }
  return apiFetch(
    outboxRequestPath(record.chatId),
    {
      method: 'POST',
      body: JSON.stringify(body),
      timeoutMs: REPLAY_TIMEOUT_MS,
      signal,
    },
  )
}
