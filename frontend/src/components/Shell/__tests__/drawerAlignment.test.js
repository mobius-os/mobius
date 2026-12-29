import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { DRAWER_ROW_HEIGHT, DRAWER_ROW_HEIGHT_COMPACT, DRAWER_ROW_HEIGHT_TOUCH } from '../../Drawer/drawerRowWindow.js'

const drawerCss = readFileSync(new URL('../../Drawer/Drawer.css', import.meta.url), 'utf8')
const shellCss = readFileSync(new URL('../Shell.css', import.meta.url), 'utf8')

const ruleBody = (css, selector, occurrence = 0) => {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const matches = [...css.matchAll(new RegExp(`${escaped}\\s*\\{([^}]*)\\}`, 'g'))]
  assert.ok(matches[occurrence], `Missing CSS rule: ${selector}`)
  return matches[occurrence][1]
}

const px = (body, property) => {
  const match = body.match(new RegExp(`${property}:\\s*(\\d+)px`))
  assert.ok(match, `Missing pixel declaration: ${property}`)
  return Number(match[1])
}

test('collapsed and expanded drawer actions share one vertical rhythm', () => {
  const newChat = ruleBody(drawerCss, '.drawer__item--new')
  const drawerItem = ruleBody(drawerCss, '.drawer__item')
  const drawerRow = ruleBody(drawerCss, '.drawer__row')
  const desktopDrawerBody = ruleBody(drawerCss, '.drawer__body', 1)
  const desktopDrawerItem = ruleBody(drawerCss, '.drawer__item,\n  .drawer__item--new')
  const desktopRail = ruleBody(shellCss, '.shell__rail-actions', 1)
  const desktopRailAction = ruleBody(shellCss, '.shell__rail-action')

  assert.equal(px(drawerItem, 'min-height'), DRAWER_ROW_HEIGHT)
  assert.equal(px(drawerRow, 'height'), DRAWER_ROW_HEIGHT)
  assert.doesNotMatch(newChat, /(?:min-height|padding|border|box-shadow)\s*:/)
  assert.equal(px(desktopDrawerBody, 'padding'), 8)
  assert.match(desktopRail, /margin-top:\s*calc\(58px \+ 8px - 12px\);/)
  assert.match(desktopRail, /margin-bottom:\s*calc\(max\(12px, env\(safe-area-inset-bottom\)\) - 12px\);/)
  assert.match(desktopDrawerBody, /padding: 8px 8px max\(12px, env\(safe-area-inset-bottom\)\);/)
  assert.equal(px(desktopDrawerItem, 'min-height'), px(desktopRailAction, 'height'))
  assert.match(
    desktopRail,
    /gap:\s*0;/,
  )
})

test('the expanded desktop drawer edge continues through its header', () => {
  const desktopDrawerHeader = ruleBody(shellCss, '.shell--drawer-docked .shell__bar')

  assert.match(
    desktopDrawerHeader,
    /border-right:\s*1px solid var\(--sidebar-edge\);/,
  )
})

test('drawer rows sit a step above the section-title scale at every width', () => {
  const desktop = drawerCss.slice(drawerCss.indexOf("/* Desktop's collapsed rail"))
  assert.equal(px(ruleBody(drawerCss, '.drawer__item'), 'font-size'), 15)
  assert.equal(px(ruleBody(drawerCss, '.drawer__label'), 'font-size'), 13)
  assert.equal(px(ruleBody(desktop, '.drawer__label'), 'font-size'), 13)
  assert.match(ruleBody(drawerCss, '.drawer__label'), /color: var\(--drawer-heading\);/)
  assert.match(ruleBody(drawerCss, '.drawer__section-count'), /color: var\(--drawer-heading\);/,
    'the Pinned count follows its heading ink')
})

test('now-playing actions keep full touch targets', () => {
  const control = ruleBody(drawerCss, '.drawer__now-playing-control', 1)
  const speed = ruleBody(drawerCss, '.drawer__now-playing-speed')

  assert.equal(px(control, 'width'), 44)
  assert.equal(px(control, 'height'), 44)
  assert.equal(px(speed, 'min-width'), 44)
})

test('the docked notifications panel covers the drawer content column', () => {
  const panel = ruleBody(shellCss, '.shell--drawer-docked .notifications')
  const desktopDrawerBody = ruleBody(drawerCss, '.drawer__body', 1)
  // Second shorthand value: the horizontal gutter drawer rows already sit in.
  const gutterMatch = desktopDrawerBody.match(/padding:\s*\d+px\s+(\d+)px/)
  assert.ok(gutterMatch, 'Missing desktop drawer body padding')
  const gutter = Number(gutterMatch[1])

  // Uncapped width tracks the resizable drawer, so widening it can never leave
  // drawer rows visible beside the panel.
  assert.equal(px(panel, 'left'), gutter)
  assert.match(
    panel,
    new RegExp(`width:\\s*calc\\(var\\(--desktop-sidebar-width\\) - ${gutter * 2}px\\)`),
  )
  assert.doesNotMatch(panel, /max-width/)

  // The docked panel starts lower than the top bar would put it, so it states
  // the room that leaves; a screen that fills the panel (Approvals) grows to
  // exactly that room and its foot stays on screen.
  assert.match(panel, new RegExp(`--notifications-room:\\s*calc\\(100dvh - ${px(panel, 'top') + 12}px\\);`))
  assert.match(panel, /max-height:\s*var\(--notifications-room\);/)
  const approvalsCss = readFileSync(new URL('../../NotificationsView/ApprovalsScreen.css', import.meta.url), 'utf8')
  assert.match(ruleBody(approvalsCss, '.notifications.notifications--approvals'), /max-height:\s*var\(--notifications-room\);/)
})

test('every Recents row is 44px on touch and DRAWER_ROW_HEIGHT on a mouse', () => {
  assert.equal(px(ruleBody(drawerCss, '.drawer__label.drawer__date-label'), 'height'), DRAWER_ROW_HEIGHT)
  assert.equal(px(ruleBody(drawerCss, '.drawer__row'), 'height'), DRAWER_ROW_HEIGHT)
  const touch = drawerCss.slice(drawerCss.lastIndexOf('@media (pointer: coarse) {'))
  assert.equal(px(ruleBody(touch, '.drawer__item,\n  .drawer__item--new'), 'min-height'), DRAWER_ROW_HEIGHT_TOUCH)
  assert.equal(px(ruleBody(touch, '.drawer__row'), 'height'), DRAWER_ROW_HEIGHT_TOUCH)
  assert.equal(px(ruleBody(touch, '.drawer__label.drawer__date-label'), 'height'), DRAWER_ROW_HEIGHT_TOUCH)
  assert.equal(DRAWER_ROW_HEIGHT_TOUCH, 44)
  assert.doesNotMatch(drawerCss, /date-toggle::after/)
})

test('a date heading chevron turns with the group it opens and collapses', () => {
  const jsx = readFileSync(new URL('../../Drawer/RecentsDateHeading.jsx', import.meta.url), 'utf8')
  assert.match(jsx, /className="drawer__date-toggle"\s+aria-expanded=\{!collapsed\}/)
  assert.match(jsx, /className="drawer__date-chevron"/)
  assert.match(ruleBody(drawerCss, '.drawer__date-toggle[aria-expanded="true"] .drawer__date-chevron'), /transform: rotate\(180deg\);/)
})

test('Updates small actions have a 44px touch target and note buttons never touch', () => {
  // In a row the 32px button keeps its height and an unseen 44px target
  // surrounds it: 30px inside its border plus 7px on each side.
  const button = readFileSync(new URL('../../ui/Button.css', import.meta.url), 'utf8')
  assert.equal(px(ruleBody(button, '.m-btn:where([data-size="sm"]),\n.settings__btn--sm'), 'min-height'), 32)
  assert.match(button.slice(button.indexOf('@media (pointer: coarse)')), /\.settings__btn--sm::after\s*\{[^}]*content: "";/)
  const version = readFileSync(new URL('../../SettingsView/VersionRows.css', import.meta.url), 'utf8')
  assert.equal(px(ruleBody(version, '.release-channel__option'), 'min-height'), 28)
  assert.match(version.slice(version.indexOf('@media (pointer: coarse)')), /\.release-channel__option::after\s*\{[^}]*inset:\s*-8px 0;/)
  const css = readFileSync(new URL('../../SettingsView/PlatformUpdates.css', import.meta.url), 'utf8')
  const at = css.indexOf('@media (pointer: coarse)')
  assert.ok(at > 0 && !css.slice(0, at).includes('min-height: 44px'))
  assert.match(css.slice(at), /\.settings-item__trail > \.settings__btn--sm::after\s*\{\s*inset:\s*-7px 0;/)
  assert.match(css.slice(at), /\.platform-updates__description > \.settings__btn--sm\s*\{\s*min-height:\s*44px/)
  assert.match(css, /\.platform-updates__description > \.settings__btn\s*\{\s*margin:\s*0 8px 8px 0/)
})


test('Customization: compact rows only with a fine pointer, and the windowing spacer matches', () => {
  const compact = drawerCss.slice(drawerCss.lastIndexOf('@media (pointer: fine)'))
  assert.match(compact, /html\[data-m-density="compact"\] \.drawer__row \{ height: 34px; \}/)
  assert.equal(DRAWER_ROW_HEIGHT_COMPACT, 34)
})

test('Customization: Hidden and Auto sidebars drop the rail and keep a way back', () => {
  assert.match(shellCss, /\.shell--rail-hidden \{\s*--desktop-rail-width: 0px;/)
  // A peek lays the sidebar over the content and never reserves its width.
  assert.match(shellCss, /\.shell--drawer-peek > \.shell__content \{\s*margin-left: 0;/)
  assert.match(shellCss, /\.shell__sidebar-handle \{/)
})
