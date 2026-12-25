export class ChatTransportError extends Error {
  constructor(cause) {
    super('The chat request did not reach Möbius', { cause })
    this.name = 'ChatTransportError'
  }
}

export class ChatHttpError extends Error {
  constructor(status, { code = null, detail = null, parentChatId = null } = {}) {
    super(`HTTP ${status}`)
    this.name = 'ChatHttpError'
    this.status = Number(status)
    this.code = typeof code === 'string' ? code : null
    this.detail = typeof detail === 'string' ? detail : null
    // A helper's chat that refuses a send names the parent chat that can
    // message it (`delegation_managed`), and says why in `detail`.
    this.parentChatId = typeof parentChatId === 'string' && parentChatId ? parentChatId : null
  }
}

export async function chatHttpError(response) {
  let code = null
  let detail = null
  let parentChatId = null
  try {
    const payload = await response.json()
    const responseDetail = payload?.detail
    code = typeof responseDetail?.code === 'string'
      ? responseDetail.code
      : null
    detail = typeof responseDetail === 'string'
      ? responseDetail
      : typeof responseDetail?.message === 'string'
        ? responseDetail.message
        : null
    parentChatId = responseDetail?.parent_chat_id ?? null
  } catch {}
  return new ChatHttpError(response.status, { code, detail, parentChatId })
}

export function isQuestionStateChangedError(error) {
  if (Number(error?.status) === 410) return true
  return error?.code === 'question_state_changed'
}
