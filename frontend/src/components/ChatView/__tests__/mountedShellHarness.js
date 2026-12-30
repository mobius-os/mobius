// A shared harness for mounted shell suites: the real App with one of the
// in-page fake backends (*.fixture.jsx in this folder), in Chromium.
import { servedPages } from '../../../lib/__tests__/servedPages.mjs'

/** Serve /shell/ with the fixture `fixtureFor(url)` names, for this file's
 * tests. The returned object's `origin` and `browser` are set once `before`
 * has run; `skip` is a test option. */
export function mountedShell(fixtureFor, purpose) {
  return servedPages(url => `/src/components/ChatView/__tests__/${fixtureFor(url)}`, purpose, { styles: ['/src/index.css'] })
}

/** Resolves once the page is quiet: no fixture request in flight, and the
 * visible chat's scroll position, scroll height and DOM unchanged for
 * `frames` animation frames in a row. Waits for a condition, not a time. */
export function settled(page, frames = 8) {
  return page.evaluate(count => new Promise((done, fail) => {
    let mutated = false
    const observer = new MutationObserver(() => { mutated = true })
    observer.observe(document.body, { subtree: true, childList: true, attributes: true, characterData: true })
    let quiet = 0
    let last = null
    let left = 1200
    const tick = () => {
      if ((left -= 1) < 0) {
        observer.disconnect()
        fail(Error(`the page never settled (fetches in flight: ${window.ownerFetchesInFlight})`))
        return
      }
      const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility({ checkVisibilityCSS: true }))
      const now = scroller ? `${Math.round(scroller.scrollTop)}/${scroller.scrollHeight}` : ''
      const still = !mutated && now === last && !(window.ownerFetchesInFlight > 0)
      quiet = still ? quiet + 1 : 0
      mutated = false
      last = now
      if (quiet >= count) {
        observer.disconnect()
        done()
      } else requestAnimationFrame(tick)
    }
    requestAnimationFrame(tick)
  }), frames)
}
