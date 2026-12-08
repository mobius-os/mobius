// window.mobius.live: realtime rooms shared by one app's frames.
//
//   const room = window.mobius.live.join('match-AB12', { public: true, name: 'Ana', max: 4 })
//   room.onStatus((status) => ...)    // 'connecting' | 'open' | 'error' | 'closed'
//   room.onPresence((members) => ...) // [{id, name, role}], everyone incl. you
//   room.onMessage(({ from, role, data }) => ...)
//   room.send(data)                   // to everyone else; false while not open
//   room.send(data, [memberId, ...])  // to specific members
//   room.sync()                       // ask the relay for the roster again
//   room.close()
//   room.status, room.error, room.you ({id, name, role} once open), room.members
//
// Roles come from the server, never from a client: 'owner' is the owner's
// own frame of this app, 'guest' an anonymous visitor on its published page.
// A room is private unless joined with { public: true }; a private and a
// public room of the same name are different rooms. Private rooms hold the
// owner's frames only. A public room is hosted by the owner: an owner frame
// opens it (its `max`, 2..16, sizes the room), guests can join only while an
// owner frame is in it, and they are disconnected when the last one leaves.
// A guest must join with { public: true }.
//
// room.error says why the room is not open: while status is 'connecting' it
// is null (network), 'no-host' (no owner frame hosts this public room yet) or
// 'busy' (the relay is at a limit), and the runtime keeps retrying. Status
// 'error' is final: 'unauthorized', 'private' (a guest asked for a private
// room), 'full', 'too-large' (a message over 16 KiB) or 'rejected'.
//
// A room is a relay: it carries small JSON messages between the members of
// one room of one app, and stores nothing. Delivery is lossy and newest-wins:
// a slow receiver loses the oldest queued messages, and member ids change on
// every reconnect. Send state that a newer message supersedes, and treat the
// latest roster as the truth. The relay is `/api/apps/{appId}/live/{room}`
// (backend/app/routes/live_rooms.py; trust model in backend/app/live_rooms.py).

import { appTokenClaims, tokenMatchesRuntime } from './token.js'

const RETRY_MS = [500, 1000, 2000, 4000, 8000, 15000, 30000]
const ROOM_NAME = /^[A-Za-z0-9_.:-]{1,64}$/
const FINAL = { 4400: 'rejected', 4403: 'private', 4409: 'full', 4413: 'too-large' }
const RETRY = { 4404: 'no-host', 4429: 'busy' }
const UNAUTHORIZED = 4401

// The only bearers a live socket may carry: this frame's own app token, or
// the public page's token for this same app. Anything else stays home.
export function liveTokenMatchesRuntime(token, appId, appInstanceId) {
  if (tokenMatchesRuntime(token, appId, appInstanceId)) return true
  const claims = appTokenClaims(token)
  return !!claims && claims.scope === 'public_app' && String(claims.app_id) === String(appId)
}

// The frame document is served from `/api/apps/{id}/frame`, so its URL names
// the origin that serves the API; every runtime request resolves against it.
export function liveSocketUrl(appId, name, documentUrl = globalThis.location.href) {
  const url = new URL(`/api/apps/${encodeURIComponent(appId)}/live/${encodeURIComponent(name)}`, documentUrl)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  url.search = ''
  url.hash = ''
  return url.toString()
}

// `getToken` must already be filtered by liveTokenMatchesRuntime (index.js).
export function makeLive({ appId, getToken, WebSocketImpl = globalThis.WebSocket }) {
  const open = new Set()

  function join(name, opts = {}) {
    if (typeof name !== 'string' || !ROOM_NAME.test(name)) {
      throw new Error('mobius.live.join: the room name must be 1-64 of A-Z a-z 0-9 _ . : -')
    }
    const hello = { t: 'hello', public: opts.public === true }
    if (opts.name != null) hello.name = String(opts.name).slice(0, 24)
    if (Number.isInteger(opts.max)) hello.max = opts.max
    const handlers = { message: new Set(), presence: new Set(), status: new Set() }
    const room = { status: 'connecting', error: null, you: null, members: [], public: hello.public }
    let ws = null
    let closed = false
    let attempt = 0
    let timer = null
    let refreshed = false

    const emit = (set, value) => { for (const cb of [...set]) { try { cb(value) } catch (e) {} } }
    const setStatus = (status, error = null) => {
      if (room.status === status && room.error === error) return
      room.status = status
      room.error = error
      emit(handlers.status, status)
    }
    const sub = (set) => (cb) => {
      if (typeof cb !== 'function') return () => {}
      set.add(cb)
      return () => { set.delete(cb) }
    }
    const retry = (error, delay = RETRY_MS[Math.min(attempt++, RETRY_MS.length - 1)]) => {
      room.you = null
      setStatus('connecting', error)
      timer = setTimeout(connect, delay)
    }

    async function connect(options) {
      if (closed) return
      let token = null
      try { token = await getToken(options) } catch (e) {}
      if (closed) return
      if (!token) {
        room.you = null
        setStatus('error', 'unauthorized')
        return
      }
      let socket
      try { socket = new WebSocketImpl(liveSocketUrl(appId, name)) } catch (e) { retry(null); return }
      ws = socket
      socket.onopen = () => { socket.send(JSON.stringify({ ...hello, token })) }
      socket.onmessage = (event) => {
        let msg
        try { msg = JSON.parse(event.data) } catch (e) { return }
        if (!msg || typeof msg !== 'object') return
        if (msg.t === 'welcome') {
          attempt = 0
          refreshed = false
          room.you = msg.you
          room.members = msg.members || []
          setStatus('open')
          emit(handlers.presence, room.members)
        } else if (msg.t === 'presence') {
          room.members = msg.members || []
          emit(handlers.presence, room.members)
        } else if (msg.t === 'msg') {
          emit(handlers.message, { from: msg.from, role: msg.role, data: msg.data })
        }
      }
      socket.onclose = (event) => {
        if (ws === socket) ws = null
        if (closed) return
        if (FINAL[event.code]) {
          room.you = null
          setStatus('error', FINAL[event.code])
        } else if (event.code === UNAUTHORIZED) {
          // Expired or stale: one fresh token, as for any runtime request.
          if (refreshed) { room.you = null; setStatus('error', 'unauthorized'); return }
          refreshed = true
          room.you = null
          setStatus('connecting')
          timer = setTimeout(() => connect({ forceRefresh: true }), 0)
        } else {
          retry(RETRY[event.code] || null)
        }
      }
      socket.onerror = () => {}
    }

    const transmit = (payload) => {
      if (ws && ws.readyState === 1 && room.status === 'open') { ws.send(JSON.stringify(payload)); return true }
      return false
    }

    Object.assign(room, {
      onMessage: sub(handlers.message),
      onPresence: sub(handlers.presence),
      onStatus: sub(handlers.status),
      send(data, to) {
        const frame = { t: 'send', data }
        if (to !== undefined) {
          // A malformed recipient list must never widen a direct message to
          // the whole room.
          if (!Array.isArray(to) || !to.every((id) => typeof id === 'string')) {
            throw new TypeError('room.send: to must be an array of member ids')
          }
          frame.to = to
        }
        return transmit(frame)
      },
      sync() { return transmit({ t: 'sync' }) },
      close() {
        if (closed) return
        closed = true
        clearTimeout(timer)
        open.delete(room)
        try { ws?.close(1000) } catch (e) {}
        ws = null
        room.you = null
        room.members = []
        setStatus('closed')
      },
    })
    open.add(room)
    connect()
    return room
  }

  return {
    join,
    _destroy() { for (const room of [...open]) room.close() },
  }
}
