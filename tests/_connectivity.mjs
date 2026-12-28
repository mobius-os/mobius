/** Shared connectivity fixtures for browser specs. */
import { expect } from '@playwright/test'

/**
 * Take delivery genuinely offline: readiness and health probes fail, the
 * browser reports offline, and the call returns only once the shell shows
 * Offline. `reconnect()` then produces a real offline -> online delivery edge,
 * which is what re-wakes queued and outbox delivery. `alsoAbort` fails matching
 * requests too; `aborted()` counts them.
 */
export async function disconnectDelivery(page, { alsoAbort = () => false } = {}) {
  let aborted = 0
  const block = route => {
    const request = route.request()
    if (alsoAbort(request)) {
      aborted++
      return route.abort('internetdisconnected')
    }
    if (['/api/ready', '/api/health'].includes(new URL(request.url()).pathname)) {
      return route.abort('internetdisconnected')
    }
    return route.fallback()
  }
  await page.route('**/api/**', block)
  await page.evaluate(() => {
    Object.defineProperty(navigator, 'onLine', { configurable: true, get: () => false })
    window.dispatchEvent(new Event('offline'))
  })
  const status = page.locator('.shell__connection-status')
  await expect(status).toContainText('Offline', { timeout: 15000 })
  return {
    status,
    aborted: () => aborted,
    reconnect: async () => {
      await page.unroute('**/api/**', block)
      await page.evaluate(() => {
        Object.defineProperty(navigator, 'onLine', { configurable: true, get: () => true })
        window.dispatchEvent(new Event('online'))
      })
    },
  }
}

/**
 * Lets a test wait until the page itself may deliver. Until the shell has
 * applied a ready verdict, a send or answer is queued on the device and an
 * attachment is kept locally until Send, each by design. Call before the
 * navigation and await the returned function before the action. The flag is set
 * a task after the page read the verdict, so the shell has already applied it;
 * the network response alone arrives earlier than that.
 */
export async function watchDeliveryReady(page) {
  await page.addInitScript(() => {
    const nativeFetch = window.fetch.bind(window)
    window.fetch = async (...args) => {
      const response = await nativeFetch(...args)
      if (new URL(response.url, location.href).pathname !== '/api/ready') return response
      const read = response.json.bind(response)
      response.json = async () => {
        const verdict = await read()
        if (response.ok && verdict?.ready === true) setTimeout(() => { window.__testDeliveryReady = true })
        return verdict
      }
      return response
    }
  })
  return () => page.waitForFunction(() => window.__testDeliveryReady === true, undefined, { timeout: 10000 })
}
