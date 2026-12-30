import test from 'node:test'
import assert from 'node:assert/strict'
import { appBadgeIntent, appBadgeLabel, drawerRowUnread } from '../../components/Drawer/appBadge.js'

test('no pill for an empty, cleared, or malformed count', () => {
  for (const count of [0, -3, undefined, null, '', 'abc', Number.NaN, 0.5,
    Number.POSITIVE_INFINITY]) {
    assert.equal(appBadgeLabel(count), null, `count ${String(count)}`)
  }
})

test('counts show as whole numbers up to the cap, then 99+', () => {
  assert.equal(appBadgeLabel(1), '1')
  assert.equal(appBadgeLabel('7'), '7')
  assert.equal(appBadgeLabel(99), '99')
  assert.equal(appBadgeLabel(100), '99+')
  assert.equal(appBadgeLabel(2 ** 53), '99+')
})

test('an app with unread items shows the pill instead of the activity dot', () => {
  const unread = { badgeLabel: '3', badgeAnnouncement: '3 unread', attentionDot: false }
  assert.deepEqual(drawerRowUnread('app', { badge_count: 3 }, true), unread)
  assert.deepEqual(drawerRowUnread('app', { badge_count: 3, badge_kind: 'unread' }, true), unread)
})

test('an updates count keeps the activity dot beside it for other new activity', () => {
  assert.deepEqual(drawerRowUnread('app', { badge_count: 3, badge_kind: 'updates' }, true),
    { badgeLabel: '3', badgeAnnouncement: '3 updates available', attentionDot: true })
  assert.equal(
    drawerRowUnread('app', { badge_count: 3, badge_kind: 'updates' }, false).attentionDot, false)
})

test('an updates count is announced as available updates, never as unread', () => {
  const announce = count =>
    drawerRowUnread('app', { badge_count: count, badge_kind: 'updates' }, false).badgeAnnouncement
  assert.equal(announce(1), '1 update available')
  assert.equal(announce(2), '2 updates available')
  assert.equal(announce(150), '99+ updates available')
})

test('tapping an updates count opens the updates; an unread count opens the app', () => {
  assert.equal(appBadgeIntent({ badge_count: 2, badge_kind: 'updates' }), 'updates')
  assert.equal(appBadgeIntent({ badge_count: 2, badge_kind: 'unread' }), undefined)
  assert.equal(appBadgeIntent({ badge_count: 2 }), undefined)
})

test('an app without a count keeps the activity dot for new activity', () => {
  assert.deepEqual(drawerRowUnread('app', { badge_count: 0 }, true),
    { badgeLabel: null, badgeAnnouncement: null, attentionDot: true })
  assert.deepEqual(drawerRowUnread('app', { badge_count: 0, badge_kind: 'updates' }, true),
    { badgeLabel: null, badgeAnnouncement: null, attentionDot: true })
  assert.deepEqual(drawerRowUnread('app', {}, false),
    { badgeLabel: null, badgeAnnouncement: null, attentionDot: false })
})

test('chat and project rows never show an app pill', () => {
  assert.deepEqual(drawerRowUnread('chat', { badge_count: 5 }, true),
    { badgeLabel: null, badgeAnnouncement: null, attentionDot: true })
  assert.deepEqual(drawerRowUnread('project', { badge_count: 5 }, false),
    { badgeLabel: null, badgeAnnouncement: null, attentionDot: false })
})
