// What Settings › Devices and Shared Möbius say about devices, offers and
// people, and how the overview rows read the shared list cache.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import {
  addressHost, appendTail, connectionLine, connectionStopped, deviceLine, devicesSummary, finishedLine, grantLine, grantReady,
  offersFullAccess, offersNeedingYou, outputPage, pairingExpired, removalOf, runnerUpdateFeedback, sentOfferNotice,
  sharedSummary, shownGrants, unreadInvitations,
} from '../devices.js'
import { DevicesSummary, SharedMobiusSummary } from '../../components/SettingsView/DevicesSummary.jsx'
import { DEVICE_LISTS } from '../../components/SettingsView/deviceLists.js'

const NOW = 1_800_000_000

test('a device line says what it is doing, or when it was last seen', () => {
  assert.equal(deviceLine({ paired: false, platform: 'linux' }, NOW), 'Linux · Waiting to pair')
  assert.equal(deviceLine({ paired: true, online: true, platform: 'darwin', active_commands: [{}, {}] }, NOW), 'macOS · Running 2 commands')
  assert.equal(deviceLine({ paired: true, online: true, platform: 'Windows 11', active_commands: [{}] }, NOW), 'Windows · Running 1 command')
  assert.equal(deviceLine({ paired: true, online: true, busy: true }, NOW), 'Working')
  assert.equal(deviceLine({ paired: true, online: true, platform: 'linux' }, NOW), 'Linux · Online')
  assert.equal(deviceLine({ paired: true, online: false, last_seen: NOW - 3 * 3600 }, NOW), 'Offline · last seen 3h ago')
  assert.equal(deviceLine({ paired: true, online: false }, NOW), 'Offline')
})

test('a finished command says how it went in plain words', () => {
  const at = NOW - 7 * 3600
  assert.equal(finishedLine({ outcome: 'completed', exit_code: 0, finished_at: at }, NOW), 'Succeeded · 7h ago')
  assert.equal(finishedLine({ outcome: 'completed', exit_code: 2, finished_at: at }, NOW), 'Failed (exit 2) · 7h ago')
  assert.equal(finishedLine({ outcome: 'canceled', exit_code: 130, finished_at: at }, NOW), 'Stopped · 7h ago')
  assert.equal(finishedLine({ outcome: 'timed_out', exit_code: 124, finished_at: at }, NOW), 'Ran out of time · 7h ago')
  assert.equal(finishedLine({ outcome: 'lost', exit_code: 125, finished_at: at }, NOW), 'Connection lost · 7h ago')
  assert.equal(finishedLine({ outcome: 'expired', exit_code: 124, finished_at: at }, NOW), 'Never started · 7h ago')
})

test('a pairing command is shown again only while it still works', () => {
  assert.equal(pairingExpired({ expires_at: NOW + 1 }, NOW), false)
  assert.equal(pairingExpired({ expires_at: NOW }, NOW), true)
  assert.equal(pairingExpired({}, NOW), false)
  assert.equal(pairingExpired(undefined, NOW), false)
})

test('an address the directory got wrong is shown as it came', () => {
  assert.equal(addressHost('https://robin.example.com'), 'robin.example.com')
  assert.equal(addressHost('robin'), 'robin')
  assert.equal(addressHost(null), '')
})

test('the overview counts devices and what needs the owner, never ordinary states', () => {
  assert.equal(devicesSummary([]), 'Let agents work on your other devices')
  assert.equal(devicesSummary([{ online: true }]), '1 device · 1 online')
  assert.equal(devicesSummary([{ online: true }, { online: false }, { online: false }]), '3 devices · 1 online')
  assert.equal(offersNeedingYou({ received: [{ status: 'pending' }, { status: 'accepted' }, { status: 'expired' }] }), 1)
  assert.equal(offersNeedingYou(undefined), 0)
  assert.equal(unreadInvitations([
    { status: 'invited', unread: true }, { status: 'invited', unread: false }, { status: 'accepted', unread: true },
  ]), 1)
  assert.equal(sharedSummary([], []), 'Let people you trust use this Möbius')
  assert.equal(sharedSummary([{ status: 'active' }, { status: 'revoked' }], []), '1 person has access')
  assert.equal(sharedSummary([{ status: 'active' }, { status: 'pending' }], [{}, {}]), '2 people have access · 2 shared with you')
  assert.equal(sharedSummary([], [{}]), '1 shared with you')
})

test('a runner update reports success only from a fresh, current connection', () => {
  const host = { id: 'h1', paired: true, online: true, runner_update_available: false }
  assert.equal(runnerUpdateFeedback(host, { hostId: 'other', exitCode: 0 }), null)
  assert.equal(runnerUpdateFeedback(host, { hostId: 'h1', exitCode: 0, outcome: 'completed' }).tone, 'success')
  assert.equal(runnerUpdateFeedback(host, { hostId: 'h1', exitCode: 0, outcome: 'completed' }, true).tone, 'waiting')
  assert.equal(runnerUpdateFeedback({ ...host, runner_update_available: true }, { hostId: 'h1', exitCode: 0 }).tone, 'waiting')
  assert.equal(runnerUpdateFeedback(host, { hostId: 'h1', outcome: 'lost' }).tone, 'success')
  assert.equal(runnerUpdateFeedback({ ...host, online: false }, { hostId: 'h1', outcome: 'lost' }).tone, 'waiting')
  assert.deepEqual(runnerUpdateFeedback(host, { hostId: 'h1', code: 'host_busy' }).retry, true)
  assert.equal(runnerUpdateFeedback(host, { hostId: 'h1', exitCode: 2 }).message, 'Update command failed (exit 2). Try again.')
})

test('an output page advances by sequence and refuses one that does not', () => {
  const page = outputPage({ chunks: [{ seq: 4, text: 'a' }, { seq: 6, text: 'b' }], next: 6, has_more: true, output_complete: false }, 3)
  assert.deepEqual(page, { text: 'ab', next: 6, hasMore: true, complete: false, preview: '' })
  assert.throws(() => outputPage({ chunks: [], next: 3, has_more: true }, 3), /did not advance/)
  assert.throws(() => outputPage({ chunks: [], next: 2, has_more: false }, 3), /invalid/)
  assert.throws(() => outputPage({ next: 4, has_more: false }, 3), /invalid/)
  assert.equal(outputPage({ chunks: [], next: 3, has_more: false, result: { stdout: 'out', stderr: 'err' } }, 3).preview, 'out\nerr')
})

test('a running tail keeps only its last lines and characters', () => {
  assert.equal(appendTail('one\n', [{ text: 'two\n' }, { text: 'three' }], 2), 'two\nthree')
  assert.equal(appendTail('a\nb\n', [{ text: 'c\n' }], 2), 'b\nc\n')
  assert.equal(appendTail('', [{ text: 'abcdef' }], 12, 3), 'def')
  assert.equal(appendTail(null, null), '')
})

test('removing a device says what happens, by its state', () => {
  assert.equal(removalOf({ name: 'Box', paired: false }).action, 'Remove')
  assert.match(removalOf({ name: 'Box', paired: true, online: false }).message, /uninstall command/)
  const live = removalOf({ name: 'Box', paired: true, online: true })
  assert.equal(live.action, 'Disconnect')
  assert.equal(live.title, 'Disconnect Box?')
})

test('a sent offer is acknowledged only by its saved outcome', () => {
  assert.match(sentOfferNotice({ status: 'pending', handle: 'casey' }, 'them', false), /^Offer sent to @casey\./)
  assert.match(sentOfferNotice({ status: 'pending', handle: 'casey' }, 'them', true), /didn’t confirm the offer to @casey/)
  assert.match(sentOfferNotice({ status: 'connected' }, 'Casey', false), /^Casey already accepted/)
  assert.equal(sentOfferNotice({ status: 'mystery' }, 'Casey', false), null)
  assert.equal(sentOfferNotice(null, 'Casey', false), null)
})

test('a grant goes out only as the form shows it', () => {
  const base = { via: 'handle', byHandle: true, connectionsShown: true, stale: false, offersPaused: false, handle: '@casey', agentSupported: true }
  assert.equal(grantReady(base), true)
  assert.equal(grantReady({ ...base, byHandle: false }), false)
  assert.equal(grantReady({ ...base, stale: true }), false)
  assert.equal(grantReady({ ...base, offersPaused: true }), false)
  assert.equal(grantReady({ ...base, handle: 'x' }), false)
  assert.equal(grantReady({ ...base, pending: ['send-offer'] }), false)
  assert.equal(grantReady({ ...base, agent: true, agentSupported: false }), false)
  const byCommand = { ...base, via: 'command', byHandle: false, label: 'Rivera', command: 'mobius-connect …' }
  assert.equal(grantReady(byCommand), true)
  assert.equal(grantReady({ ...byCommand, command: ' ' }), false)
})

test('connections and grants read by their saved state', () => {
  assert.equal(connectionLine({ online: true, target: 'a.example' }), 'a.example')
  assert.equal(connectionLine({ online: false, target: 'a.example', status: 'error' }), 'a.example · Stopped unexpectedly')
  assert.equal(connectionStopped({ online: false, status: 'ended' }), true)
  assert.equal(connectionStopped({ online: true, status: 'ended' }), false)
  assert.equal(offersFullAccess({ kind: 'account', full_access: false, status: 'active' }), true)
  assert.equal(offersFullAccess({ kind: 'account', full_access: false, status: 'pending' }), false)
  assert.equal(offersFullAccess({ kind: 'link', full_access: false, status: 'active' }), false)
  assert.equal(grantLine({ kind: 'account', status: 'pending' }), 'mobius.you account · registration pending')
  assert.equal(grantLine({ kind: 'link', status: 'invited' }), 'One-time link · never accepted')
  assert.deepEqual(shownGrants([
    { id: 1, status: 'active' }, { id: 2, status: 'revoked' }, { id: 3, status: 'revoked', stop_pending: true },
  ]).map(grant => grant.id), [1, 3])
})

function overviewRow(Row, lists) {
  const client = new QueryClient({ defaultOptions: { queries: { enabled: false } } })
  for (const [name, data] of Object.entries(lists)) client.setQueryData(DEVICE_LISTS[name].key, data)
  return renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(Row, { onOpen() {} })))
}

test('the Devices row counts devices and badges offers and invitations waiting for an answer', () => {
  const waiting = overviewRow(DevicesSummary, {
    hosts: { hosts: [{ online: true }, { online: false }] },
    offers: { received: [{ status: 'pending' }], sent: [{ status: 'pending' }] },
    shared: { instances: [{ status: 'invited', unread: true }, { status: 'accepted', unread: false }] },
  })
  assert.match(waiting, /2 devices · 1 online/)
  assert.match(waiting, /2 need you/)
  assert.doesNotMatch(waiting, /settings-item__chevron/)

  const calm = overviewRow(DevicesSummary, { hosts: { hosts: [] }, offers: { received: [], sent: [] } })
  assert.match(calm, /Let agents work on your other devices/)
  assert.doesNotMatch(calm, /settings-badge/)

  assert.match(overviewRow(DevicesSummary, {}), /Checking…/)
})

test('the Shared Möbius row counts people and badges unread invitations', () => {
  const row = overviewRow(SharedMobiusSummary, {
    grants: { grants: [{ status: 'active' }] },
    shared: { instances: [{ status: 'invited', unread: true }, { status: 'invited', unread: true }] },
  })
  assert.match(row, /1 person has access · 2 shared with you/)
  assert.match(row, /2 need you/)
})
