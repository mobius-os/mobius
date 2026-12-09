import assert from 'node:assert/strict'
import test from 'node:test'
import { isFinalQuestionSubmitVisible } from '../useVisibleQuestionSubmit.js'

function node({ classes = [], rect = {}, connected = true } = {}) {
  const el = {
    isConnected: connected,
    parentElement: null,
    nextElementSibling: null,
    children: [],
    getBoundingClientRect: () => ({ top: 0, bottom: 500, width: 100, height: 40, ...rect }),
    matches: selector => selector.split(',').some(part => classes.includes(part.trim().slice(1))),
    querySelector(selector) {
      for (const child of this.children) {
        if (selector.includes('.qcard__submit') && child.matches('.qcard__submit')) return child
        const found = child.querySelector(selector)
        if (found) return found
      }
      return null
    },
    closest(selector) {
      for (let cur = this; cur; cur = cur.parentElement) if (cur.matches(selector)) return cur
      return null
    },
    contains(other) {
      for (let cur = other; cur; cur = cur.parentElement) if (cur === this) return true
      return false
    },
  }
  return el
}
function append(parent, child) {
  const last = parent.children.at(-1)
  if (last) last.nextElementSibling = child
  child.parentElement = parent
  parent.children.push(child)
  return child
}
function panelFixture({ submitBottom = 470, footTop = 500, connected = true, newer = false, sameRowNewer = false } = {}) {
  const scroll = node({ rect: { top: 0, bottom: 500 } })
  const list = append(scroll, node())
  const row = append(list, node({ classes: ['chat__msg'] }))
  const panel = append(row, node({ classes: ['owner-requests'] }))
  const foot = append(panel, node({ classes: ['owner-requests__foot'] }))
  append(foot, node({ classes: ['qcard__submit'], rect: { top: 430, bottom: submitBottom }, connected }))
  if (sameRowNewer) append(row, node())
  if (newer) append(list, node({ classes: ['chat__msg'] }))
  return [scroll, node({ rect: { top: footTop } }), sameRowNewer ? panel : row]
}

test('standing owner-input panel hides phone arrow only with its final Submit fully above composer', () => {
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture()), true)
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture({ footTop: 450 })), false)
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture({ submitBottom: 510 })), false)
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture({ connected: false })), false)
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture({ newer: true })), false)
  assert.equal(isFinalQuestionSubmitVisible(...panelFixture({ sameRowNewer: true })), false)
})
