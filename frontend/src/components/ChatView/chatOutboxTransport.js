import { apiFetch, chatPath, getToken } from '../../api/client.js'
import { outboxPrincipalKey, outboxRequestPath, resolveOutboxFiles, REPLAY_TIMEOUT_MS } from './chatOutbox.js'
import { attachmentMetadata } from './chatAttachmentPayload.js'
import { requireDeliveryReady } from '../../lib/connectivityStore.js'
import { inMemoryCopy } from '../../lib/uploadFile.js'

export async function uploadStagedFiles(chatId, files, { signal } = {}) {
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
