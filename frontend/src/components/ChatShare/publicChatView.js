/* The public page's reading of `GET /api/public-chats/{token}` and of its
   event stream. The server's projection is the allow-list (chat_public_view);
   this keeps the page to the same fields even if a later answer carried more. */

export function publicChatView(answer) {
  const messages = (Array.isArray(answer?.messages) ? answer.messages : [])
    .filter(message => message?.role === 'user' || message?.role === 'assistant')
    .map((message, index) => ({
      cid: typeof message.cid === 'string' && message.cid ? message.cid : `row-${index}`,
      role: message.role,
      // A person's @handle, or what the server calls a sender with none (an app).
      author: typeof message.author?.handle === 'string' && message.author.handle
        ? message.author.handle
        : typeof message.author?.label === 'string' ? message.author.label.slice(0, 60) : '',
      // A guest's own agent writes Markdown, as the chat's agent does.
      markdown: message.role === 'assistant' || message.author?.role === 'guest_agent',
      text: typeof message.text === 'string' ? message.text : '',
    }))
    .filter(message => message.text)
  return {
    title: typeof answer?.title === 'string' ? answer.title : '',
    messages,
  }
}

const RETRY_FIRST_MS = 5000
const RETRY_LONGEST_MS = 60000

/**
 * Follow a public chat's event stream until the returned function is called.
 * `onChange` runs on every `changed` or `gone`, and whenever the stream opens
 * or drops, because the chat may have moved while nothing was listening.
 *
 * The browser reconnects a dropped stream itself, but gives up for good once
 * the server answers with anything but a stream (a restart, too many open
 * pages). That one is opened again here, less often each time.
 */
export function followPublicChat(url, onChange, { Source = globalThis.EventSource, later = setTimeout, cancel = clearTimeout } = {}) {
  if (typeof Source !== 'function') return () => {}
  let stream = null
  let timer = null
  let wait = RETRY_FIRST_MS
  function connect() {
    timer = null
    stream = new Source(url)
    stream.onopen = () => { wait = RETRY_FIRST_MS; onChange() }
    stream.onmessage = event => {
      let type
      try { type = JSON.parse(event.data)?.type } catch { return }
      if (type === 'changed' || type === 'gone') onChange()
    }
    stream.onerror = () => {
      onChange()
      if (stream?.readyState !== Source.CLOSED || timer !== null) return
      timer = later(connect, wait)
      wait = Math.min(wait * 2, RETRY_LONGEST_MS)
    }
  }
  connect()
  return () => {
    cancel(timer)
    stream?.close()
    stream = null
  }
}
