/* Why something failed, in words for the person reading. The server's own
   reason is kept; the browser's "Failed to fetch" and a bare status code say
   nothing to them, so those give way. `otherwise` says what did not work. */
export function errorText(cause, otherwise) {
  const { detail, status } = cause || {}
  if (typeof detail === 'string' || typeof detail?.message === 'string') return cause.message
  if (cause instanceof TypeError || [502, 503, 504].includes(status)) return 'Couldn’t reach Möbius. Check your connection and try again.'
  return (!status && cause?.message) || otherwise
}
