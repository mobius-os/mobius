/* Apply closes the update review and hands the run to Settings' Updates row,
   whose action stays disabled while it runs. Focus must land on the row (its
   status line), not fall to the page, and a later restore must not take focus
   from wherever the owner has since moved it. The review is stubbed to its
   Apply contract: start the update, then close. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { click, h, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

globalThis.requestAnimationFrame = callback => { callback(); return 0 }
globalThis.cancelAnimationFrame = () => {}

const vite = await createSsrRenderServer({ plugins: [{
  name: 'updates-row-focus-fixture', enforce: 'pre',
  transform(_source, id) {
    if (id.endsWith('/SettingsView/UpdateReviewModal.jsx')) {
      return `import { createElement } from 'react'
export default function UpdateReviewModal({ onApply, onClose }) {
  return createElement('button', { type: 'button', className: 'stub-apply', onClick: () => {
    void onApply({ plan_id: 'p'.repeat(64), current_sha: 'a'.repeat(40), target_sha: 'b'.repeat(40) })
    onClose()
  } }, 'Apply update')
}`
    }
  },
}] })
const { PlatformUpdatesView } = await vite.ssrLoadModule('/src/components/SettingsView/PlatformUpdates.jsx')
after(() => vite.close())
afterEach(unmountAll)

const started = []
const idle = {
  platform: { state: 'available', available: true, contained_upstream_sha: 'c'.repeat(40), activation: { level: 'live' } },
  cachedPlatform: null, rebuild: null, version: null, phase: 'idle', busy: false, reconnecting: false,
  error: '', errorCode: '', checkResult: '', notice: '', progress: null,
  clearError() {},
  execute(_plan, kind) { started.push(kind); return new Promise(() => {}) },
}
const applying = { ...idle, phase: 'applying', busy: true }
const finished = { ...idle, platform: { ...idle.platform, state: 'up_to_date', available: false } }
const row = update => h(PlatformUpdatesView, { update, onOpenChat: () => {} })

// The real hook marks the run busy in the same press that closes the review;
// the stubbed update is made busy just before the press to match.
function applyFromReview(view) {
  click(view.container.querySelectorAll('button').find(button => button.getAttribute('aria-label') === 'Review update'))
  view.rerender(row(applying))
  const apply = view.container.querySelector('.stub-apply')
  apply.focus()
  click(apply)
}

test('Apply leaves focus on the Updates row status, not on the page', () => {
  started.length = 0
  const view = mount(row(idle))
  applyFromReview(view)

  assert.deepEqual(started, ['apply'])
  const status = view.container.querySelector('.platform-updates__status')
  assert.equal(status.getAttribute('tabindex'), '-1')
  assert.equal(document.activeElement, status)
  assert.match(status.textContent, /Preparing the update/)

  // The run ends; focus stays where it is rather than jumping to the action.
  view.rerender(row(finished))
  assert.equal(document.activeElement, status)
})

test('a later restore never takes focus the owner moved elsewhere', () => {
  const view = mount(row(idle))
  applyFromReview(view)
  const restart = view.container.querySelectorAll('button').find(button => button.textContent === 'Restart')
  restart.focus()

  view.rerender(row(finished))

  assert.equal(document.activeElement, restart)
})

test('focus that fell to the page returns to the row action once it is usable', () => {
  const view = mount(row(idle))
  applyFromReview(view)
  document.activeElement = document.body

  view.rerender(row(finished))

  const action = view.container.querySelector('.platform-updates__actions').querySelector('button')
  assert.equal(document.activeElement, action)
  assert.equal(action.hasAttribute('disabled'), false)
})
