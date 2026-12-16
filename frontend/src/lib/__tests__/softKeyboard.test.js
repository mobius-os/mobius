/* Whether the phone keyboard is up, read from the view's height. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { SOFT_KEYBOARD_MIN_HEIGHT, keepTypingFocus, softKeyboardShowing, watchSoftKeyboard } from '../softKeyboard.js'

test('the keyboard is up when the window is much shorter than its keyboard-free height (Android)', () => {
  const win = { innerWidth: 360, innerHeight: 760 }
  assert.equal(softKeyboardShowing(win), false)
  win.innerHeight = 420
  assert.equal(softKeyboardShowing(win), true)
  win.innerHeight = 760
  assert.equal(softKeyboardShowing(win), false)
})

test('the visual viewport says so where the window keeps its height (iOS)', () => {
  const win = { innerWidth: 375, innerHeight: 812, visualViewport: { height: 812 } }
  assert.equal(softKeyboardShowing(win), false)
  win.visualViewport.height = 480
  assert.equal(softKeyboardShowing(win), true)
})

test('a browser bar showing or hiding is not a keyboard', () => {
  const win = { innerWidth: 412, innerHeight: 860 }
  assert.equal(softKeyboardShowing(win), false)
  win.innerHeight = 860 - SOFT_KEYBOARD_MIN_HEIGHT + 64
  assert.equal(softKeyboardShowing(win), false)
})

test('each orientation keeps its own keyboard-free height', () => {
  const win = { innerWidth: 393, innerHeight: 852 }
  softKeyboardShowing(win)
  win.innerWidth = 852; win.innerHeight = 393
  assert.equal(softKeyboardShowing(win), false, 'landscape is shorter, not covered')
  win.innerHeight = 200
  assert.equal(softKeyboardShowing(win), true)
})

test('heights seen through resizes count before anyone asks', () => {
  const listeners = {}
  const win = { innerWidth: 430, innerHeight: 932, addEventListener: (type, fn) => { listeners[type] = fn }, removeEventListener: type => { delete listeners[type] } }
  const stop = watchSoftKeyboard(win)
  win.innerHeight = 600
  listeners.resize()
  assert.equal(softKeyboardShowing(win), true, 'opened after the keyboard-free height was noted')
  stop()
  assert.equal(listeners.resize, undefined)
})

test('no window, no keyboard', () => {
  assert.equal(softKeyboardShowing(null), false)
})

test('a touch press keeps focus only while the keyboard is up', () => {
  const win = { innerWidth: 384, innerHeight: 824 }
  let prevented = 0
  const touch = { pointerType: 'touch', preventDefault: () => { prevented += 1 } }
  softKeyboardShowing(win)
  win.innerHeight = 490
  keepTypingFocus(touch, win)
  assert.equal(prevented, 1)
  keepTypingFocus({ ...touch, pointerType: 'mouse' }, win)
  assert.equal(prevented, 1, 'mouse keeps native focus and selection')
  win.innerHeight = 824
  keepTypingFocus(touch, win)
  assert.equal(prevented, 1, 'Android Back leaves focus but hides the IME')
})
