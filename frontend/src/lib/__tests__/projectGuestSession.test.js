/* A project member's pass is kept per project in this browser, and only the
   pass a tab holds is ever renewed or forgotten by it. */
import test, { afterEach } from 'node:test'
import assert from 'node:assert/strict'
import {
  adoptRenewedToken, enterGuestSession, forgetGuestSession, guestSession, inviteDigest, keepGuestSession,
  openGuestSession, projectForInvite, RENEW_AFTER_MS, RENEW_RETRY_MS, renewalDue,
} from '../projectGuestSession.js'

function memoryStorage(entries = []) {
  const values = new Map(entries)
  return {
    values,
    get length() { return values.size },
    key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key),
  }
}

const saved = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
afterEach(() => {
  if (saved) Object.defineProperty(globalThis, 'localStorage', saved)
  else delete globalThis.localStorage
})

function useStorage(storage) {
  Object.defineProperty(globalThis, 'localStorage', { value: storage, configurable: true, writable: true })
  return storage
}

function useTabStorage(storage) {
  Object.defineProperty(globalThis, 'sessionStorage', { value: storage, configurable: true, writable: true })
  return storage
}

// A pass as the owner's Möbius signs it: one membership, running out at `exp`.
function signedPass(member, exp, projectId = 'project-9') {
  const claims = Buffer.from(JSON.stringify({ scope: 'project_collaborator', project_id: projectId, project_member: member, exp }))
  return `header.${claims.toString('base64url')}.signature`
}

test('a pass is kept per project and survives in browser storage, not the tab', () => {
  const storage = useStorage(memoryStorage())
  keepGuestSession('project-9', { token: 'pass-a', invite: 'digest-a' })
  keepGuestSession('project-10', { token: 'pass-b' })
  assert.deepEqual(guestSession('project-9'), { token: 'pass-a', invite: 'digest-a' })
  assert.deepEqual(guestSession('project-10'), { token: 'pass-b' })
  assert.equal(guestSession('project-11'), null)
  assert.deepEqual([...storage.values.keys()].sort(), ['mobius:project-session:project-10', 'mobius:project-session:project-9'])
})

test('a tab opened before passes were kept for the browser hands its pass over, and keeps its own copy', () => {
  const storage = useStorage(memoryStorage())
  const tab = useTabStorage(memoryStorage([['mobius:project-session:project-9', 'tab-pass']]))
  try {
    assert.equal(openGuestSession('project-9'), 'tab-pass')
    assert.deepEqual(guestSession('project-9'), { token: 'tab-pass' })
    assert.equal(tab.getItem('mobius:project-session:project-9'), 'tab-pass')
    assert.equal(openGuestSession('project-10'), '')
    assert.equal(storage.values.size, 1)
  } finally {
    delete globalThis.sessionStorage
  }
})

test('a new tab opens with the pass the browser keeps, and keeps a copy of it for its reloads', () => {
  useStorage(memoryStorage([['mobius:project-session:project-9', JSON.stringify({ token: 'kept-pass', invite: 'digest-a' })]]))
  const tab = useTabStorage(memoryStorage())
  try {
    assert.equal(openGuestSession('project-9'), 'kept-pass')
    assert.equal(tab.getItem('mobius:project-session:project-9'), 'kept-pass')
    assert.deepEqual(guestSession('project-9'), { token: 'kept-pass', invite: 'digest-a' })
  } finally {
    delete globalThis.sessionStorage
  }
})

test('a reloaded tab comes back as the member it was, leaving another membership’s pass kept for the browser', () => {
  const otherMember = { token: signedPass('member-b', 9000), invite: 'digest-b' }
  useStorage(memoryStorage([['mobius:project-session:project-9', JSON.stringify(otherMember)]]))
  const own = signedPass('member-a', 2000)
  const tab = useTabStorage(memoryStorage([['mobius:project-session:project-9', own]]))
  try {
    assert.equal(openGuestSession('project-9'), own)
    assert.deepEqual(guestSession('project-9'), otherMember)
    assert.equal(tab.getItem('mobius:project-session:project-9'), own)
    // A pass whose membership can't be read is not taken over either.
    keepGuestSession('project-9', { token: 'unreadable-pass' })
    assert.equal(openGuestSession('project-9'), own)
    assert.deepEqual(guestSession('project-9'), { token: 'unreadable-pass' })
  } finally {
    delete globalThis.sessionStorage
  }
})

test('a reloaded tab and the browser settle on the newer pass of the same membership', () => {
  useStorage(memoryStorage([['mobius:project-session:project-9', JSON.stringify({ token: signedPass('member-a', 3000), invite: 'digest-a' })]]))
  const tab = useTabStorage(memoryStorage([['mobius:project-session:project-9', signedPass('member-a', 2000)]]))
  try {
    // A sibling tab renewed it since: this tab takes the browser's newer pass.
    assert.equal(openGuestSession('project-9'), signedPass('member-a', 3000))
    assert.equal(tab.getItem('mobius:project-session:project-9'), signedPass('member-a', 3000))
    // The browser kept an older one (a save that failed): the tab's replaces it.
    tab.setItem('mobius:project-session:project-9', signedPass('member-a', 4000))
    assert.equal(openGuestSession('project-9'), signedPass('member-a', 4000))
    assert.deepEqual(guestSession('project-9'), { token: signedPass('member-a', 4000), invite: 'digest-a' })
  } finally {
    delete globalThis.sessionStorage
  }
})

test('a pass just given to a browser that can’t keep it stays with the tab, follows its renewals and goes when the session ends', () => {
  const storage = useStorage({ ...memoryStorage(), setItem() { throw new Error('QuotaExceededError') } })
  const tab = useTabStorage(memoryStorage())
  try {
    assert.equal(enterGuestSession('project-9', { token: 'joined-pass', invite: 'digest-a' }), 'joined-pass')
    assert.equal(storage.length, 0)
    // Reloading the tab still finds it.
    assert.equal(openGuestSession('project-9'), 'joined-pass')
    assert.equal(adoptRenewedToken('project-9', 'joined-pass', 'fresh-pass'), 'fresh-pass')
    assert.equal(openGuestSession('project-9'), 'fresh-pass')
    // An answer about the pass it no longer holds leaves it alone.
    forgetGuestSession('project-9', 'joined-pass')
    assert.equal(tab.getItem('mobius:project-session:project-9'), 'fresh-pass')
    forgetGuestSession('project-9', 'fresh-pass')
    assert.equal(tab.values.size, 0)
    assert.equal(openGuestSession('project-9'), '')
  } finally {
    delete globalThis.sessionStorage
  }
})

test('the invitation opened again chooses its own pass over the tab’s', () => {
  const kept = { token: signedPass('member-b', 2000), invite: 'digest-b' }
  useStorage(memoryStorage([['mobius:project-session:project-9', JSON.stringify(kept)]]))
  const tab = useTabStorage(memoryStorage([['mobius:project-session:project-9', signedPass('member-a', 2000)]]))
  try {
    assert.equal(openGuestSession('project-9', kept.token), kept.token)
    assert.equal(tab.getItem('mobius:project-session:project-9'), kept.token)
    assert.deepEqual(guestSession('project-9'), kept)
  } finally {
    delete globalThis.sessionStorage
  }
})

test('a damaged or empty entry reads as no pass', () => {
  useStorage(memoryStorage([
    ['mobius:project-session:bad-json', '{not json'],
    ['mobius:project-session:no-token', '{"invite":"x"}'],
    ['mobius:project-session:legacy-string', 'a-bare-token'],
  ]))
  for (const projectId of ['bad-json', 'no-token', 'legacy-string']) assert.equal(guestSession(projectId), null)
})

test('a renewal or ending touches only the pass this tab holds', () => {
  const storage = useStorage(memoryStorage())
  keepGuestSession('project-9', { token: 'old-pass', invite: 'digest-a' })
  assert.equal(adoptRenewedToken('project-9', 'old-pass', 'fresh-pass'), 'fresh-pass')
  assert.deepEqual(guestSession('project-9'), { token: 'fresh-pass', invite: 'digest-a' })

  // Another tab replaced it meanwhile: this tab's answers about its own pass
  // leave the browser's alone.
  keepGuestSession('project-9', { token: 'other-tab-pass', invite: 'digest-b' })
  forgetGuestSession('project-9', 'fresh-pass')
  assert.deepEqual(guestSession('project-9'), { token: 'other-tab-pass', invite: 'digest-b' })

  forgetGuestSession('project-9', 'other-tab-pass')
  assert.equal(guestSession('project-9'), null)
  assert.equal(storage.values.size, 0)
  // Nothing held: nothing to forget, nothing created.
  forgetGuestSession('', '')
  assert.equal(storage.values.size, 0)
  // Nothing kept for the browser any more: the tab's renewed pass is kept.
  assert.equal(adoptRenewedToken('project-9', 'pass', 'fresh'), 'fresh')
  assert.deepEqual(guestSession('project-9'), { token: 'fresh' })
})

test('a tab that lost a renewal race takes the newer pass its sibling kept for the same membership', () => {
  useStorage(memoryStorage())
  const opened = signedPass('member-a', 1000)
  const sibling = signedPass('member-a', 2001)
  keepGuestSession('project-9', { token: sibling, invite: 'digest-a' })
  assert.equal(adoptRenewedToken('project-9', opened, signedPass('member-a', 2000)), sibling)
  assert.deepEqual(guestSession('project-9'), { token: sibling, invite: 'digest-a' })
  // A late answer newer than what is kept replaces it, for the same member.
  const later = signedPass('member-a', 3000)
  assert.equal(adoptRenewedToken('project-9', opened, later), later)
  assert.deepEqual(guestSession('project-9'), { token: later, invite: 'digest-a' })
})

test('a renewal never takes on, nor overwrites, another membership’s pass kept for the project', () => {
  useStorage(memoryStorage())
  // The same project joined again through another invitation, in another tab.
  const otherMember = signedPass('member-b', 5000)
  keepGuestSession('project-9', { token: otherMember, invite: 'digest-b' })
  const fresh = signedPass('member-a', 9000)
  assert.equal(adoptRenewedToken('project-9', signedPass('member-a', 1000), fresh), fresh)
  assert.deepEqual(guestSession('project-9'), { token: otherMember, invite: 'digest-b' })
  // A pass whose membership can't be read is not taken over either.
  keepGuestSession('project-9', { token: 'unreadable-pass' })
  assert.equal(adoptRenewedToken('project-9', signedPass('member-a', 1000), fresh), fresh)
  assert.deepEqual(guestSession('project-9'), { token: 'unreadable-pass' })
})

test('when the browser can’t save a renewal, the tab goes on with its newest pass, not the older one kept', () => {
  const original = signedPass('member-a', 1000)
  const storage = useStorage(memoryStorage([['mobius:project-session:project-9', JSON.stringify({ token: original })]]))
  storage.setItem = () => { throw new Error('QuotaExceededError') }
  const first = signedPass('member-a', 2000)
  assert.equal(adoptRenewedToken('project-9', original, first), first)
  const second = signedPass('member-a', 3000)
  assert.equal(adoptRenewedToken('project-9', first, second), second)
  assert.deepEqual(guestSession('project-9'), { token: original })
})

test('a pass is renewed a day after its last renewal, and a failed attempt is retried within the hour', () => {
  const now = 10 * RENEW_AFTER_MS
  assert.equal(renewalDue({ token: '' }, now), false)
  // Never renewed in this tab (opened with a kept pass): due at once.
  assert.equal(renewalDue({ token: 'pass' }, now), true)
  assert.equal(renewalDue({ token: 'pass', renewedAt: now - RENEW_AFTER_MS + 1 }, now), false)
  assert.equal(renewalDue({ token: 'pass', renewedAt: now - RENEW_AFTER_MS }, now), true)
  // A failed attempt is not repeated on every return to the tab.
  assert.equal(renewalDue({ token: 'pass', triedAt: now - RENEW_RETRY_MS + 1 }, now), false)
  assert.equal(renewalDue({ token: 'pass', triedAt: now - RENEW_RETRY_MS }, now), true)
  assert.ok(RENEW_RETRY_MS < 60 * 60 * 1000)
})

test('a spent invitation is recognised by its digest, never by the secret itself', async () => {
  const storage = useStorage(memoryStorage([['unrelated', 'x']]))
  const secret = 'spent-invitation-secret-0123456789'
  const digest = await inviteDigest(secret)
  assert.match(digest, /^[0-9a-f]{64}$/)
  assert.notEqual(digest, await inviteDigest(`${secret}x`))
  keepGuestSession('project-9', { token: 'pass', invite: digest })
  assert.equal([...storage.values.values()].some(value => value.includes(secret)), false)
  assert.equal(projectForInvite(digest), 'project-9')
  assert.equal(projectForInvite(await inviteDigest('another-invitation-secret-000')), '')
  assert.equal(projectForInvite(''), '')
})

test('blocked browser storage leaves the tab working with nothing kept', () => {
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true, get() { throw new Error('SecurityError') },
  })
  keepGuestSession('project-9', { token: 'pass' })
  assert.equal(guestSession('project-9'), null)
  assert.equal(projectForInvite('digest'), '')
  assert.equal(adoptRenewedToken('project-9', 'pass', 'fresh'), 'fresh')
  forgetGuestSession('project-9', 'pass')
})

test('what a tab had open stays through a reload or a renewal, and goes with its pass or a change of membership', () => {
  useStorage(memoryStorage())
  const tab = useTabStorage(memoryStorage())
  const PLACE = 'mobius:project-open:member:project-9'
  const OTHER_PROJECT = 'mobius:project-open:member:project-10'
  const place = JSON.stringify({ tabs: ['file:notes/plan.md'], activeTab: 'file:notes/plan.md', files: null })
  const first = signedPass('member-1', 1000)
  enterGuestSession('project-9', { token: first })
  tab.setItem(PLACE, place)
  tab.setItem(OTHER_PROJECT, place)
  // A reload, a renewal, and the same membership handed over again keep it.
  assert.equal(openGuestSession('project-9'), first)
  const renewed = signedPass('member-1', 2000)
  assert.equal(adoptRenewedToken('project-9', first, renewed), renewed)
  enterGuestSession('project-9', { token: renewed })
  assert.equal(tab.getItem(PLACE), place)
  // Another membership's pass (another invitation or handoff): what the
  // earlier one had open is not its own.
  const other = signedPass('member-2', 3000)
  enterGuestSession('project-9', { token: other })
  assert.equal(tab.getItem(PLACE), null)
  // The tab's pass going (Leave, or the session ending) takes it too.
  tab.setItem(PLACE, place)
  forgetGuestSession('project-9', renewed)
  assert.equal(tab.getItem(PLACE), place, 'an older pass going is not this tab’s')
  forgetGuestSession('project-9', other)
  assert.equal(tab.getItem(PLACE), null)
  assert.equal(tab.getItem(OTHER_PROJECT), place, 'another project’s place stays')
})
