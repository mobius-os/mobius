/** The order in which the page itself starts its requests.
 *
 * A mocked route sees requests in the order they reach it, which can differ
 * from the order the app made them in. Tests about what follows what need the
 * app's own order. */

/** Start recording on every load of `page`. Install it after any script that
 * replaces `fetch`, so it sees the requests those answer too. */
export async function recordRequestOrder(page) {
  await page.addInitScript(() => {
    if (window !== window.top) return
    const realFetch = window.fetch.bind(window)
    window.__requestOrder = []
    window.fetch = (input, init) => {
      const method = (init?.method || input?.method || 'GET').toUpperCase()
      const { pathname } = new URL(String(input?.url || input), location.href)
      window.__requestOrder.push(`${method} ${pathname}`)
      return realFetch(input, init)
    }
  })
}

/** How often the page has read this chat's detail since it sent its message. */
export async function detailReadsSinceSend(page, chatId) {
  const order = await page.evaluate(() => window.__requestOrder)
  const sent = order.indexOf(`POST /api/chats/${chatId}/messages`)
  if (sent < 0) throw new Error(`the page sent no message: ${JSON.stringify(order)}`)
  return order.slice(sent + 1).filter(entry => entry === `GET /api/chats/${chatId}`).length
}
