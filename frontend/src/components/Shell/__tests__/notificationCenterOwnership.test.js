/* Notification-center interaction stays below Shell's workspace render boundary. */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const shell = readFileSync(new URL('../Shell.jsx', import.meta.url), 'utf8')
const center = readFileSync(
  new URL('../../NotificationBell/NotificationCenter.jsx', import.meta.url),
  'utf8',
)
const bellCss = readFileSync(
  new URL('../../NotificationBell/NotificationBell.css', import.meta.url),
  'utf8',
)

test('notification toggles are owned below the workspace shell', () => {
  assert.doesNotMatch(shell, /useNotificationCenter/)
  assert.match(
    shell,
    /<NotificationCenter\s+ref=\{notificationCenterActionsRef\}/,
  )
  assert.match(center, /useNotificationCenter\(queryClient\)/)
  assert.match(center, /useImperativeHandle\(eventActionsRef/)
  assert.match(center, /openSearch/)
  assert.doesNotMatch(center, /document\.addEventListener\('keydown'/)
  assert.match(shell, /useShellShortcuts\(shortcutActions\)/)
})

test('bell and tray controls retain a visible phone keyboard without intercepting scroll or keyboard activation', () => {
  assert.match(center, /onPointerDownCapture=\{\(event\) => \{[\s\S]*?control === bellRef\.current \|\| control\.closest\('#notification-preview'\)[\s\S]*?activeElement\?\.closest\('\.chat__input'\)[\s\S]*?keepTypingFocus\(event\)/)
  assert.doesNotMatch(center, /onTouchStartCapture|onClickCapture|onKeyDownCapture/)
})

test('closed bell hover styling only applies to precise pointing devices', () => {
  const baseActiveRule = bellCss.match(/\.notification-bell--active\s*\{[^}]*\}/s)?.[0] || ''
  const preciseHoverRule = bellCss.match(
    /@media \(hover: hover\) and \(pointer: fine\)\s*\{[\s\S]*?\.notification-bell:hover\s*\{[^}]*\}[\s\S]*?\}/,
  )?.[0] || ''

  assert.match(baseActiveRule, /background:\s*var\(--surface\)/)
  assert.match(preciseHoverRule, /background:\s*var\(--surface\)/)
  assert.doesNotMatch(
    bellCss.slice(0, bellCss.indexOf('@media (hover: hover)')),
    /\.notification-bell:hover/,
  )
})

// The open bell's filled square sits 4px inside its 44px hit area, so it never
// touches the header line or the Notifications panel (Armin, 17 Dec 2026).
test('the open bell draws its square inside the hit area', () => {
  const css = readFileSync(new URL('../../NotificationBell/NotificationBell.css', import.meta.url), 'utf8')
  const body = css.slice(css.indexOf('.notification-bell--active {'), css.indexOf('}', css.indexOf('.notification-bell--active {')))
  assert.match(body, /background-clip:\s*content-box/)
  assert.match(body, /padding:\s*4px/)
  assert.match(css, /\.notification-bell\s*\{[^}]*width:\s*44px;[^}]*height:\s*44px;/)
})
