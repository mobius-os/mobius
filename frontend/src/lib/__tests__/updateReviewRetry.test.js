/** A refused update the owner can clear by trying again is retried from its own review. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { click, findNode, renderHook } from './confirmationHarness.mjs'

const { default: UpdateReviewModal } = await import('../../components/SettingsView/UpdateReviewModal.jsx')

const tick = () => new Promise(resolve => setImmediate(resolve))
const preview = {
  plan_id: 'plan', current_sha: 'a'.repeat(40), target_sha: 'b'.repeat(40), image_digest: null,
  operation: 'update', actionable: true, available: true, commits: [], files: [],
  activation: { level: 'server_restart', required_actions: ['server_restart'], deployment: 'self_hosted' },
}
const labels = view => {
  const found = []
  findNode(view.result.current, node => {
    if (node.type === 'button' && typeof node.props.children === 'string') found.push(node.props.children)
    return false
  })
  return found
}

test('Apply refused for a Git lock offers a fresh review, and a clean one can be applied', async t => {
  const reads = []
  const previousFetch = globalThis.fetch
  globalThis.fetch = async url => { reads.push(String(url)); return Response.json(preview) }
  const props = {
    platform: { state: 'available' }, rebuild: null, onClose() {}, onApply() {}, onRebuild() {}, onResolve() {},
    onChooseAgent() {}, applyError: '', applyErrorCode: '',
    onRefreshReview() { props.applyError = ''; props.applyErrorCode = '' },
  }
  const view = renderHook(() => UpdateReviewModal({ ...props }))
  t.after(() => { view.unmount(); globalThis.fetch = previousFetch })
  await tick(); await tick(); view.rerender()
  assert.ok(labels(view).includes('Apply update'))

  props.applyError = 'Git has Möbius\'s own source locked. Nothing was changed. Try again in a minute.'
  props.applyErrorCode = 'platform_source_locked'
  view.rerender()
  assert.deepEqual(labels(view), ['Not now', 'Refresh review'])
  assert.ok(findNode(view.result.current, node => node.props?.description === props.applyError), 'the reason is shown')

  const before = reads.length
  await click(view, 'Refresh review')
  await tick(); view.rerender()
  assert.equal(reads.length, before + 1)
  assert.ok(labels(view).includes('Apply update'))
})
