import { test } from 'node:test'
import assert from 'node:assert/strict'

import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import { createCallProvider, MEDIA_CALL } from '../callSession.js'
import { CallIndicator } from '../../components/AppCanvas/AppCanvas.jsx'
import { createCallTileLayer } from '../callTileLayer.js'
import { createCapabilityHost } from '../capabilityHost.js'
import { builtInCapabilityProviders } from '../capabilityProviders.js'

const tick = () => new Promise((resolve) => setImmediate(resolve))
async function settle(rounds = 60) {
  for (let round = 0; round < rounds; round += 1) await tick()
}

function domError(name) {
  return Object.assign(new Error(name), { name })
}

class FakeTrack {
  constructor(kind, { remote = false } = {}) {
    this.kind = kind
    this.enabled = true
    this.contentHint = ''
    this.readyState = 'live'
    this.muted = remote
    this.level = 0
    this.stops = 0
    this.onended = this.onmute = this.onunmute = null
  }

  stop() {
    this.stops += 1
    this.readyState = 'ended'
  }

  setMuted(muted) {
    if (this.muted === muted) return
    this.muted = muted
    ;(muted ? this.onmute : this.onunmute)?.({})
  }

  end() {
    this.readyState = 'ended'
    this.onended?.({})
  }
}

class FakeStream {
  constructor(tracks = []) { this.tracks = [...tracks] }
  getTracks() { return [...this.tracks] }
  getAudioTracks() { return this.tracks.filter((track) => track.kind === 'audio') }
  getVideoTracks() { return this.tracks.filter((track) => track.kind === 'video') }
}

// `plan.audio` / `plan.video` fail that kind with the given DOMException name;
// `plan.deferMedia` keeps a device prompt open until the test settles `prompts`;
// `plan.display` fails the screen picker, and `plan.deferDisplay` keeps it open
// until the test settles `pickers`. The plan stays mutable between requests.
function fakeDevices(plan = {}) {
  const devices = {
    plan, requests: [], granted: [], displayRequests: [], displays: [], pickers: [], prompts: [],
    async getUserMedia(constraints) {
      devices.requests.push(constraints)
      if (plan.deferMedia) return new Promise((resolve, reject) => devices.prompts.push({ resolve, reject }))
      const tracks = []
      for (const kind of ['audio', 'video']) {
        if (!constraints[kind]) continue
        if (plan[kind]) throw domError(plan[kind])
        tracks.push(new FakeTrack(kind))
      }
      const stream = new FakeStream(tracks)
      devices.granted.push(stream)
      return stream
    },
    getDisplayMedia(constraints) {
      devices.displayRequests.push(constraints)
      if (plan.deferDisplay) return new Promise((resolve, reject) => devices.pickers.push({ resolve, reject }))
      if (plan.display) return Promise.reject(domError(plan.display))
      const stream = new FakeStream([new FakeTrack('video')])
      devices.displays.push(stream)
      return Promise.resolve(stream)
    },
  }
  return devices
}

function audioContextClass(contexts, { state = 'running', resumable = true } = {}) {
  return class FakeAudioContext {
    constructor() {
      this.state = state
      this.resumable = resumable
      this.currentTime = 0
      this.destination = { inputs: [] }
      this.nodes = []
      contexts.push(this)
    }

    node(extra) {
      const node = {
        inputs: [],
        disconnected: false,
        connect(target) { target.inputs?.push(this); return target },
        disconnect() { this.disconnected = true },
        ...extra,
      }
      this.nodes.push(node)
      return node
    }

    createGain() {
      return this.node({ gain: { value: 1, setTargetAtTime(value) { this.value = value } } })
    }

    createAnalyser() {
      const analyser = this.node({ fftSize: 2048 })
      analyser.getFloatTimeDomainData = (samples) => {
        samples.fill(analyser.inputs[0]?.stream?.getTracks()[0]?.level ?? 0)
      }
      return analyser
    }

    createMediaStreamSource(stream) { return this.node({ stream }) }

    resume() {
      if (this.resumable && this.state === 'suspended') {
        this.state = 'running'
        this.onstatechange?.({})
      }
      return Promise.resolve()
    }

    close() {
      this.state = 'closed'
      return Promise.resolve()
    }
  }
}

function fakeDocument() {
  const document = {
    createElement(tag) {
      return {
        tagName: tag.toUpperCase(),
        ownerDocument: document,
        style: {},
        children: [],
        parentNode: null,
        srcObject: null,
        setAttribute() {},
        appendChild(child) { child.parentNode = this; this.children.push(child); return child },
        remove() {
          if (this.parentNode) this.parentNode.children = this.parentNode.children.filter((c) => c !== this)
          this.parentNode = null
        },
        play() { return Promise.resolve() },
      }
    },
  }
  return document
}

// A description names its connection and lists one `m=` line per transceiver,
// plus the state channel's, like a browser's SDP.
// `ufrag` changes only on an ICE restart, as in a browser.
function fakeSdp(pc, media, ufrag = `${pc}u0`) {
  return ['v=0', `a=fake-pc:${pc}`, `a=ice-ufrag:${ufrag}`, ...media.map((kind) => `m=${kind} 9 UDP/TLS/RTP/SAVPF 96`), 'm=application 9 UDP/DTLS/SCTP webrtc-datachannel'].join('\r\n')
}

function readFakeSdp(sdp) {
  return {
    pc: sdp.match(/^a=fake-pc:(\S+)/m)[1],
    media: [...sdp.matchAll(/^m=(audio|video) /gm)].map((match) => match[1]),
  }
}

// One audio and one video transceiver per side, matched by position. A sender's
// track reaches the far receiver once both descriptions are applied and that
// direction sends; a missing or ended track leaves the far receiver muted.
function fakeRtc() {
  const instances = []

  class FakePeerConnection {
    constructor(config) {
      this.id = `pc${instances.length + 1}`
      instances.push(this)
      this.config = config
      this.transceivers = []
      this.signalingState = 'stable'
      this.connectionState = 'new'
      this.iceConnectionState = 'new'
      this.localDescription = null
      this.remote = null
      this.channel = null
      this.offers = 0
      this.restarts = 0
      this.candidates = []
      this.closed = false
    }

    transceiver(kind, direction) {
      const pc = this
      const transceiver = {
        direction,
        receiver: { track: new FakeTrack(kind, { remote: true }) },
        sender: {
          track: null,
          replaceTrack(track) {
            this.track = track
            pc.flow()
            return Promise.resolve()
          },
        },
      }
      this.transceivers.push(transceiver)
      return transceiver
    }

    addTransceiver(kind, { direction }) {
      const transceiver = this.transceiver(kind, direction)
      this.needed()
      return transceiver
    }

    getTransceivers() { return [...this.transceivers] }

    createDataChannel(_label, { id }) {
      const pc = this
      this.channel = {
        id,
        readyState: 'connecting',
        sent: [],
        send(data) {
          this.sent.push(data)
          const far = pc.remote?.channel
          setImmediate(() => { if (far?.readyState === 'open') far.onmessage?.({ data }) })
        },
        close() { this.readyState = 'closed' },
      }
      this.needed()
      return this.channel
    }

    // Like a browser, changes in one task raise a single negotiationneeded.
    needed() {
      if (this.negotiationQueued) return
      this.negotiationQueued = true
      setImmediate(() => {
        this.negotiationQueued = false
        if (!this.closed && this.signalingState === 'stable') this.onnegotiationneeded?.({})
      })
    }

    async setLocalDescription() {
      await tick()
      const type = this.signalingState === 'have-remote-offer' ? 'answer' : 'offer'
      if (type === 'offer') this.offers += 1
      const media = this.transceivers.map((t) => t.receiver.track.kind)
      this.localDescription = { type, sdp: fakeSdp(this.id, media, `${this.id}u${this.restarts}`) }
      this.signalingState = type === 'offer' ? 'have-local-offer' : 'stable'
      const candidate = { candidate: `candidate:${this.id}`, sdpMid: '0', sdpMLineIndex: 0 }
      setImmediate(() => this.onicecandidate?.({ candidate: { ...candidate, toJSON: () => candidate } }))
      if (type === 'answer') this.connect()
    }

    async setRemoteDescription({ type, sdp }) {
      await tick()
      if (this.signalingState !== (type === 'offer' ? 'stable' : 'have-local-offer')) throw domError('InvalidStateError')
      const { pc, media } = readFakeSdp(sdp)
      this.remote = instances.find((candidate) => candidate.id === pc)
      for (const kind of media.slice(this.transceivers.length)) this.transceiver(kind, 'recvonly')
      this.signalingState = type === 'offer' ? 'have-remote-offer' : 'stable'
      for (const transceiver of this.transceivers) this.ontrack?.({ track: transceiver.receiver.track })
      if (type === 'answer') this.connect()
    }

    addIceCandidate(candidate) {
      this.candidates.push(candidate)
      return Promise.resolve()
    }

    restartIce() {
      this.restarts += 1
      this.needed()
    }

    connect() {
      const far = this.remote
      if (far?.remote !== this || this.signalingState !== 'stable' || far.signalingState !== 'stable') return
      for (const pc of [this, far]) {
        if (pc.connectionState === 'connected') continue
        pc.connectionState = 'connected'
        pc.onconnectionstatechange?.({})
        pc.channel.readyState = 'open'
        pc.channel.onopen?.({})
      }
      this.flow()
    }

    // Each receiver hears the far side's matching sender, when it sends.
    flow() {
      const far = this.remote
      if (!far || this.connectionState !== 'connected') return
      for (const [from, to] of [[this, far], [far, this]]) {
        from.transceivers.forEach((transceiver, i) => {
          const sends = transceiver.direction === 'sendrecv' && transceiver.sender.track?.readyState === 'live'
          to.transceivers[i]?.receiver.track.setMuted(!sends)
        })
      }
    }

    close() {
      this.closed = true
      this.connectionState = 'closed'
    }
  }

  return { instances, FakePeerConnection }
}

function environment({ devices = fakeDevices(), rtc = fakeRtc(), audio = {} } = {}) {
  const document = fakeDocument()
  const contexts = []
  const layer = document.createElement('div')
  const timers = new Map()
  const timeouts = new Map()
  const indicators = []
  let clock = 1000
  let nextTimer = 0
  const env = {
    devices,
    rtc,
    contexts,
    layer,
    indicators,
    get indicator() { return indicators.at(-1) ?? null },
    get ask() { return indicators.at(-1)?.ask ?? null },
    advance(ms) { clock += ms },
    fireTimers() { for (const callback of timers.values()) callback() },
    // Runs every pending timeout set for at most `ms`, apart from the clock.
    elapse(ms) {
      for (const [id, { callback, delay }] of [...timeouts]) {
        if (delay <= ms && timeouts.delete(id)) callback()
      }
    },
    // The owner answers the shell's question.
    answer(allowed = true) {
      const { ask } = env
      assert.ok(ask, 'the shell is asking the owner')
      if (allowed) ask.allow()
      else ask.deny()
    },
    get timerCount() { return timers.size + timeouts.size },
    deps: {
      mediaDevices: devices,
      RTCPeerConnectionCtor: rtc.FakePeerConnection,
      MediaStreamCtor: FakeStream,
      AudioContextCtor: audioContextClass(contexts, audio),
      createElement: (tag) => document.createElement(tag),
      createSurface: () => createCallTileLayer({ getContainer: () => layer }),
      onIndicator: (state) => indicators.push(state),
      now: () => clock,
      setInterval: (callback) => { timers.set(++nextTimer, callback); return nextTimer },
      clearInterval: (id) => timers.delete(id),
      setTimeout: (callback, delay) => { timeouts.set(++nextTimer, { callback, delay }); return nextTimer },
      clearTimeout: (id) => timeouts.delete(id),
    },
  }
  return env
}

function recorder() {
  const log = []
  const listeners = new Map()
  let settleReady
  let settleResult
  const ready = new Promise((resolve, reject) => { settleReady = { resolve, reject } })
  const result = new Promise((resolve, reject) => { settleResult = { resolve, reject } })
  ready.catch(() => {})
  result.catch(() => {})
  return {
    log,
    ready,
    result,
    channel: {
      ready(value) { log.push(['ready', value]); settleReady.resolve(value) },
      event(name, value) {
        log.push([name, value])
        for (const listener of listeners.get(name) || []) listener(value)
      },
      result(value) { log.push(['result', value]); settleReady.resolve(undefined); settleResult.resolve(value) },
      error(error) { log.push(['failure', error]); settleReady.reject(error); settleResult.reject(error) },
    },
    on(name, listener) { listeners.set(name, [...(listeners.get(name) || []), listener]) },
    events(name) { return log.filter(([entry]) => entry === name).map(([, value]) => value) },
  }
}

// Opens a call and, unless `start` is false, has the owner press Start.
function openCall(env, input = {}, limits = { max_peers: 8 }, { start = true, declaration = {} } = {}) {
  const session = recorder()
  // One provider per app canvas, as in AppCanvas: a Not now outlives a call.
  env.provider ??= createCallProvider(env.deps)
  const handle = env.provider.open({ input, declaration: { version: 1, limits, ...declaration }, channel: session.channel })
  session.control = (action, value) => handle.control(action, value)
  if (start) env.answer(true)
  return session
}

// Everything an app can observe is plain JSON.
function assertPlainJson(value, path = 'value') {
  if (value === null || ['string', 'boolean'].includes(typeof value)) return
  if (typeof value === 'number') return assert.ok(Number.isFinite(value), path)
  const prototype = Object.getPrototypeOf(value)
  assert.ok(prototype === Object.prototype || prototype === Array.prototype, `${path} is plain`)
  for (const [key, child] of Object.entries(value)) assertPlainJson(child, `${path}.${key}`)
}

function assertAppSawOnlyJson(session) {
  for (const [kind, value] of session.log) if (kind !== 'failure') assertPlainJson(value, kind)
}

// Delivers one side's signals to the other after `delay` ticks, in order.
function relay(from, fromName, to, toName, delay = 1) {
  from.on('signal', ({ peer, data }) => {
    if (peer !== toName) return
    const copy = JSON.parse(JSON.stringify(data))
    const deliver = (left) => (left ? setImmediate(() => deliver(left - 1)) : to.control('signal', { peer: fromName, data: copy }))
    deliver(delay)
  })
}

// Alice (impolite, she offers) and Bob (polite), connected and relaying.
async function connectedPair({ aliceInput = { audio: true, video: true }, aliceDevices } = {}) {
  const rtc = fakeRtc()
  const aliceEnv = environment({ rtc, devices: aliceDevices })
  const bobEnv = environment({ rtc })
  const alice = openCall(aliceEnv, aliceInput)
  const bob = openCall(bobEnv, { audio: true, video: true })
  await alice.ready
  await bob.ready
  relay(alice, 'alice', bob, 'bob')
  relay(bob, 'bob', alice, 'alice')
  alice.control('connect', { peer: 'bob', polite: false })
  bob.control('connect', { peer: 'alice', polite: true })
  await settle()
  const [alicePc, bobPc] = rtc.instances
  return { aliceEnv, bobEnv, alice, bob, alicePc, bobPc }
}

const lastPeer = (session) => session.events('peer').at(-1)
const painted = (env) => env.layer.children.map((tile) => ({ video: tile.children[0], style: tile.style }))

test('media.call checks its input before touching any device', () => {
  const env = environment()
  const provider = createCallProvider(env.deps)
  const channel = { ready() {}, event() {}, result() {}, error() {} }
  for (const input of [
    { camera: true }, { audio: 'yes' }, { iceServers: 'stun:x' }, { iceServers: [null] },
    { iceServers: Array.from({ length: 5 }, () => ({ urls: 'stun:x' })) },
    { iceServers: [{ urls: 'https://x.example.com' }] }, { iceServers: [{ urls: 'turn:x.example.com' }] },
  ]) {
    assert.throws(() => provider.open({ input, declaration: { version: 1, origins: ['turn:x.example.com'] }, channel }),
      (error) => error.code === 'invalid_request', JSON.stringify(input))
  }
  assert.deepEqual(env.devices.requests, [])
  assert.equal(env.contexts.length, 0)
})

test('a call may use only the STUN and TURN servers its manifest names for review', async () => {
  const env = environment()
  const declaration = { version: 1, origins: ['stun:stun.example.com:3478', 'turns:turn.example.com:443?transport=tcp'] }
  const channel = { ready() {}, event() {}, result() {}, error() {} }
  const open = (iceServers, origins = declaration.origins) => createCallProvider(env.deps)
    .open({ input: { audio: false, iceServers }, declaration: { ...declaration, origins }, channel })
  for (const urls of ['stun:stun.other.com', 'stun:stun.example.com', 'turn:turn.example.com:443?transport=tcp']) {
    assert.throws(() => open([{ urls, username: 'u', credential: 'c' }]), (error) => error.code === 'undeclared', urls)
  }
  assert.throws(() => open([{ urls: 'stun:stun.example.com:3478' }], null), (error) => error.code === 'undeclared',
    'a manifest that names no servers allows none')
  assert.equal(env.contexts.length, 0)

  // The reviewed servers, in any case, reach the connection in reviewed form;
  // TURN credentials stay runtime values.
  const session = openCall(env, {
    audio: false,
    iceServers: [{ urls: ['STUN:Stun.Example.com:3478'] }, { urls: 'turns:turn.example.com:443?transport=tcp', username: 'u', credential: 'c' }],
  }, undefined, { declaration })
  await session.ready
  session.control('connect', { peer: 'p1', polite: false })
  assert.deepEqual(env.rtc.instances[0].config.iceServers, [
    { urls: ['stun:stun.example.com:3478'] },
    { urls: ['turns:turn.example.com:443?transport=tcp'], username: 'u', credential: 'c' },
  ])
})

test('a listener joins without devices, and a missing half of the devices is reported', async () => {
  const listener = environment()
  const session = openCall(listener, { audio: false, video: false })
  assert.deepEqual(await session.ready, { audio: false, video: false, playback: 'running' })
  assert.deepEqual(listener.devices.requests, [])

  const noCamera = openCall(environment({ devices: fakeDevices({ video: 'NotAllowedError' }) }), { audio: true, video: true })
  assert.deepEqual(await noCamera.ready, { audio: true, video: false, playback: 'running', videoError: 'denied' })
  const noMicrophone = openCall(environment({ devices: fakeDevices({ audio: 'NotFoundError' }) }), { audio: true, video: true })
  assert.deepEqual(await noMicrophone.ready, { audio: false, video: true, playback: 'running', audioError: 'unavailable' })
  const nothing = openCall(environment({ devices: fakeDevices({ audio: 'NotAllowedError' }) }), { audio: true })
  await assert.rejects(nothing.ready, (error) => error.code === 'denied')
})

test('the impolite side offers, the polite side answers, and media flows both ways', async () => {
  const { aliceEnv, bobEnv, alice, bob, alicePc, bobPc } = await connectedPair()
  assert.equal(alicePc.offers, 1)
  assert.equal(bobPc.offers, 0, 'the polite side never offers')
  assert.deepEqual(lastPeer(alice), { peer: 'bob', state: 'connected', audio: true, video: true, screen: false })
  assert.deepEqual(lastPeer(bob), { peer: 'alice', state: 'connected', audio: true, video: true, screen: false })
  assert.ok(alicePc.candidates.length && bobPc.candidates.length, 'candidates were relayed')

  // A volume reaches the playing audio; tiles paint the far video and your own.
  bob.control('volume', { gains: { alice: 0.4 } })
  assert.equal(bobEnv.contexts[0].nodes.find((node) => node.gain).gain.value, 0.4)
  bob.control('tiles', { tiles: [{ peer: 'alice', x: 4, y: 5, width: 80, height: 60 }, { peer: 'self', x: 90, y: 5, width: 80, height: 60 }] })
  const [far, self] = painted(bobEnv)
  assert.equal(far.video.srcObject.getTracks()[0], bobPc.transceivers[1].receiver.track)
  assert.equal(far.video.style.objectFit, 'cover')
  assert.equal(far.style.left, '4px')
  assert.equal(self.video.style.transform, 'scaleX(-1)', 'your own camera is mirrored')

  aliceEnv.devices.granted[0].getAudioTracks()[0].level = 0.5
  bobPc.transceivers[0].receiver.track.level = 0.5
  bobEnv.fireTimers()
  assert.ok(bob.events('levels').at(-1).peers.alice > 0)
  assertAppSawOnlyJson(alice)
  assertAppSawOnlyJson(bob)
})

test('an offer that arrived before the polite side connected is sent again, so the call still connects', async () => {
  const rtc = fakeRtc()
  const aliceEnv = environment({ rtc })
  const bobEnv = environment({ rtc })
  const alice = openCall(aliceEnv, { audio: true, video: true })
  const bob = openCall(bobEnv, { audio: true, video: true })
  await alice.ready
  await bob.ready
  relay(alice, 'alice', bob, 'bob')
  relay(bob, 'bob', alice, 'alice')
  alice.control('connect', { peer: 'bob', polite: false })
  await settle()
  // Bob's app had not connected Alice yet, so her offer was dropped.
  assert.equal(bob.events('error').at(-1)?.code, 'invalid_request')
  assert.equal(rtc.instances.length, 1)
  assert.equal(rtc.instances[0].offers, 1)

  bob.control('connect', { peer: 'alice', polite: true })
  await settle()
  assert.deepEqual(lastPeer(alice), { peer: 'bob', state: 'connected', audio: true, video: true, screen: false })
  assert.deepEqual(lastPeer(bob), { peer: 'alice', state: 'connected', audio: true, video: true, screen: false })
  assert.equal(rtc.instances[0].offers, 1, 'the same offer was resent, not renegotiated')
})

test('a resent offer that crosses the answer is ignored, with no second answer and no error', async () => {
  const rtc = fakeRtc()
  const alice = openCall(environment({ rtc }))
  const bob = openCall(environment({ rtc }))
  await alice.ready
  await bob.ready
  // A slow relay: Bob's `waiting` reaches Alice after she has offered, so she
  // sends the offer again, and it reaches Bob after he has answered.
  relay(alice, 'alice', bob, 'bob', 4)
  relay(bob, 'bob', alice, 'alice', 4)
  alice.control('connect', { peer: 'bob', polite: false })
  bob.control('connect', { peer: 'alice', polite: true })
  await settle(120)
  const descriptions = (session, type) => session.events('signal').filter(({ data }) => data.description?.type === type)
  assert.equal(descriptions(alice, 'offer').length, 2, 'the offer was resent')
  assert.equal(descriptions(bob, 'answer').length, 1, 'the repeat drew no second answer')
  assert.deepEqual(alice.events('error'), [])
  assert.deepEqual(bob.events('error'), [])
  assert.equal(lastPeer(alice).state, 'connected')
  assert.equal(lastPeer(bob).state, 'connected')

  // An ICE restart is a new offer, never mistaken for a repeat.
  const [alicePc] = rtc.instances
  alicePc.iceConnectionState = 'failed'
  alicePc.oniceconnectionstatechange?.({})
  await settle(120)
  assert.equal(descriptions(bob, 'answer').length, 2, 'the restart was answered')
  assert.deepEqual(alice.events('error'), [])
})

test('two polite sides are reported instead of both waiting forever', async () => {
  const rtc = fakeRtc()
  const a = openCall(environment({ rtc }))
  const b = openCall(environment({ rtc }))
  await a.ready
  await b.ready
  relay(a, 'a', b, 'b')
  relay(b, 'b', a, 'a')
  a.control('connect', { peer: 'b', polite: true })
  await settle(4) // a's `waiting` reaches b before b connects, and is dropped
  b.control('connect', { peer: 'a', polite: true })
  await settle()
  for (const side of [a, b]) {
    assert.deepEqual(side.events('error').map((e) => e.code), ['invalid_request'], 'each side hears it once')
    assert.match(side.events('error')[0].message, /polite: false/)
  }
})

test('two impolite sides are reported instead of colliding', async () => {
  const rtc = fakeRtc()
  const a = openCall(environment({ rtc }))
  const b = openCall(environment({ rtc }))
  await a.ready
  await b.ready
  relay(a, 'a', b, 'b')
  relay(b, 'b', a, 'a')
  a.control('connect', { peer: 'b', polite: false })
  b.control('connect', { peer: 'a', polite: false })
  await settle()
  assert.equal(a.events('error').at(-1).code, 'invalid_request')
  assert.notEqual(lastPeer(a).state, 'connected')
})

test('muting and the camera switch what is sent without renegotiating', async () => {
  const { aliceEnv, bobEnv, alice, bob, alicePc } = await connectedPair()
  bob.control('tiles', { tiles: [{ peer: 'alice', x: 0, y: 0, width: 80, height: 60 }] })
  assert.equal(bobEnv.layer.children.length, 1)

  alice.control('local', { video: false, audio: false })
  await settle(10)
  assert.deepEqual(alice.events('local').at(-1), { audio: false, video: false, screen: false })
  assert.deepEqual(lastPeer(bob), { peer: 'alice', state: 'connected', audio: false, video: false, screen: false })
  assert.equal(bobEnv.layer.children.length, 0, 'a camera turned off clears its tile')

  // Both were allowed at Start, so turning them back on asks nothing.
  alice.control('local', { video: true, audio: true })
  assert.equal(aliceEnv.ask, null)
  await settle(10)
  assert.deepEqual(lastPeer(bob), { peer: 'alice', state: 'connected', audio: true, video: true, screen: false })
  assert.equal(alicePc.offers, 1, 'no renegotiation')
})

test('a listener turns a device on later, and the latest choice wins while asking', async () => {
  const { alice, bob, aliceEnv, alicePc } = await connectedPair({ aliceInput: { audio: false, video: false } })
  assert.equal(lastPeer(bob).audio, false)

  alice.control('local', { audio: true })
  alice.control('local', { audio: true })
  aliceEnv.answer(true)
  await settle(20)
  assert.equal(aliceEnv.devices.requests.length, 1, 'asked once')
  assert.ok(aliceEnv.devices.requests[0].audio && !aliceEnv.devices.requests[0].video)
  assert.deepEqual(alice.events('local').at(-1), { audio: true, video: false, screen: false })
  assert.equal(lastPeer(bob).audio, true)
  assert.equal(alicePc.offers, 1, 'no renegotiation')

  // Turned off again before the camera arrives: it arrives off.
  alice.control('local', { video: true })
  aliceEnv.answer(true)
  alice.control('local', { video: false })
  await settle(20)
  assert.equal(aliceEnv.devices.granted.at(-1).getVideoTracks()[0].enabled, false)
  assert.equal(lastPeer(bob).video, false)

  // A refusal is reported and the call carries on.
  const refused = await connectedPair({ aliceInput: { audio: false, video: false }, aliceDevices: fakeDevices({ audio: 'NotAllowedError' }) })
  refused.alice.control('local', { audio: true })
  refused.aliceEnv.answer(true)
  await settle(20)
  assert.equal(refused.alice.events('error').at(-1).code, 'denied')
  assert.deepEqual(refused.alice.events('failure'), [])
})

test('a shared screen takes the camera\'s place and is letterboxed', async () => {
  const { aliceEnv, bobEnv, alice, bob, alicePc } = await connectedPair()
  bob.control('tiles', { tiles: [{ peer: 'alice', x: 0, y: 0, width: 320, height: 180 }] })
  alice.control('tiles', { tiles: [{ peer: 'self', x: 0, y: 0, width: 160, height: 90 }] })

  alice.control('screen', { share: true })
  aliceEnv.answer(true)
  await settle(20)
  assert.deepEqual(aliceEnv.devices.displayRequests, [{
    video: { frameRate: { ideal: 15, max: 30 }, width: { max: 1920 }, height: { max: 1080 } },
    audio: false,
    selfBrowserSurface: 'exclude',
  }], 'the Möbius tab itself is never offered for sharing')
  const [screen] = aliceEnv.devices.displays[0].getVideoTracks()
  assert.equal(alicePc.transceivers[1].sender.track, screen)
  assert.equal(screen.contentHint, 'detail')
  assert.deepEqual(alice.events('local').at(-1), { audio: true, video: true, screen: true })
  assert.deepEqual(lastPeer(bob), { peer: 'alice', state: 'connected', audio: true, video: true, screen: true })
  assert.equal(painted(bobEnv)[0].video.style.objectFit, 'contain')
  const [preview] = painted(aliceEnv)
  assert.equal(preview.video.srcObject.getTracks()[0], screen)
  assert.equal(preview.video.style.transform, '', 'a screen preview is not mirrored')

  alice.control('screen', { share: true })
  assert.equal(aliceEnv.ask, null, 'one screen at a time: sharing again asks nothing')
  assert.equal(aliceEnv.devices.displayRequests.length, 1)

  // The browser's own stop button ends it, and the camera returns.
  screen.end()
  await settle(10)
  assert.equal(screen.stops, 1)
  assert.equal(alicePc.transceivers[1].sender.track, aliceEnv.devices.granted[0].getVideoTracks()[0])
  assert.equal(lastPeer(bob).screen, false)
  assert.equal(alicePc.offers, 1, 'no renegotiation')
})

test('a refused or late screen picker never ends the call or leaks a capture', async () => {
  const devices = fakeDevices({ display: 'NotAllowedError' })
  const env = environment({ devices })
  const session = openCall(env)
  await session.ready
  session.control('screen', { share: true })
  env.answer(true)
  await settle(10)
  assert.equal(session.events('error').at(-1).code, 'denied')

  devices.plan.display = undefined
  devices.plan.deferDisplay = true
  session.control('screen', { share: true })
  session.control('finish')
  await session.result
  const late = new FakeTrack('video')
  devices.pickers[0].resolve(new FakeStream([late]))
  await settle(10)
  assert.equal(late.stops, 1)
})

test('limits, bad controls and an ICE failure never end the call', async () => {
  const crowded = openCall(environment(), {}, { max_peers: 1 })
  await crowded.ready
  crowded.control('connect', { peer: 'p1', polite: true })
  crowded.control('connect', { peer: 'p2', polite: true })
  assert.equal(crowded.events('error').at(-1).code, 'limit_exceeded')

  const { alice, alicePc } = await connectedPair()
  for (const [action, value] of [
    ['connect', { peer: 'self', polite: true }],
    ['tiles', { tiles: [{ peer: 'bob', x: 0, y: 0, width: -1, height: 1 }] }],
    ['local', { audio: 'on' }],
    ['signal', { peer: 'bob', data: { description: { type: 'pranswer', sdp: 'x' } } }],
    ['dance', {}],
  ]) {
    alice.control(action, value)
  }
  assert.equal(alice.events('error').filter((e) => e.code === 'invalid_request').length, 5)
  assert.deepEqual(alice.events('failure'), [])

  alicePc.iceConnectionState = 'failed'
  alicePc.oniceconnectionstatechange?.({})
  await settle(10)
  assert.equal(alicePc.restarts, 1)
  assert.equal(alicePc.offers, 2, 'the offering side restarts ICE')
})

test('finish releases every device, connection, tile and the audio context', async () => {
  const { aliceEnv, alice, alicePc } = await connectedPair()
  alice.control('tiles', { tiles: [{ peer: 'bob', x: 0, y: 0, width: 10, height: 10 }] })
  alice.control('screen', { share: true })
  aliceEnv.answer(true)
  await settle(10)
  aliceEnv.advance(4250)
  alice.control('finish')
  assert.deepEqual(await alice.result, { durationMs: 4250, reason: 'finish' })
  assert.ok(alicePc.closed)
  assert.ok(aliceEnv.devices.granted[0].getTracks().every((track) => track.stops === 1))
  assert.equal(aliceEnv.devices.displays[0].getTracks()[0].stops, 1)
  assert.equal(aliceEnv.layer.children.length, 0)
  assert.equal(aliceEnv.contexts[0].state, 'closed')
  assert.equal(aliceEnv.timerCount, 0)
  const logged = alice.log.length
  alice.control('finish')
  alice.control('connect', { peer: 'p3', polite: false })
  assert.equal(alice.log.length, logged, 'idempotent')
})

test('an offer from a peer the app never connected opens nothing and sends no media', async () => {
  const rtc = fakeRtc()
  const env = environment({ rtc })
  const session = openCall(env, { audio: true, video: true }, { max_peers: 1 })
  await session.ready
  // A real offer, from a connection the stranger made on its own.
  const stranger = new rtc.FakePeerConnection({})
  stranger.addTransceiver('audio', { direction: 'sendrecv' })
  stranger.addTransceiver('video', { direction: 'sendrecv' })
  await stranger.setLocalDescription()
  const offer = { description: { type: 'offer', sdp: stranger.localDescription.sdp } }
  for (const peer of ['stranger', 'another']) session.control('signal', { peer, data: offer })
  session.control('signal', { peer: 'stranger', data: { candidate: { candidate: 'candidate:x' } } })
  await settle(10)

  assert.equal(rtc.instances.length, 1, 'no connection was created for a stranger')
  assert.equal(stranger.remote, null, 'nothing answered the stranger')
  assert.deepEqual(session.events('error').map(({ peer, code }) => [peer, code]),
    [['stranger', 'invalid_request'], ['another', 'invalid_request']])
  assert.deepEqual(session.events('signal'), [])

  // Strangers took no slot: the one peer the app chooses still connects.
  session.control('connect', { peer: 'friend', polite: false })
  assert.equal(rtc.instances.length, 2)
  assert.equal(session.events('error').length, 2)
})

test('a description with extra audio or video sections is refused, and a replaced audio track stops playing', async () => {
  const { bob, bobEnv, bobPc } = await connectedPair()
  const gainsBefore = bobEnv.contexts[0].nodes.filter((node) => node.gain).length
  // A renegotiation offer adding two more audio sections, and one with no video.
  for (const media of [['audio', 'audio', 'audio', 'video'], ['audio'], ['audio', 'video', 'video']]) {
    bob.control('signal', { peer: 'alice', data: { description: { type: 'offer', sdp: fakeSdp('pc1', media) } } })
  }
  await settle(10)
  assert.equal(bob.events('error').filter((e) => e.code === 'invalid_request' && e.peer === 'alice').length, 3)
  assert.equal(bobPc.transceivers.length, 2, 'the browser never saw the extra sections')
  assert.equal(bobEnv.contexts[0].nodes.filter((node) => node.gain).length, gainsBefore)

  // Should a browser ever swap the audio receiver, the old graph is released, so
  // one volume still governs everything this person plays.
  const oldGain = bobEnv.contexts[0].nodes.find((node) => node.gain)
  const oldTrack = bobPc.transceivers[0].receiver.track
  assert.equal(typeof oldTrack.onmute, 'function')
  bobPc.ontrack({ track: new FakeTrack('audio', { remote: true }) })
  assert.deepEqual([oldTrack.onmute, oldTrack.onunmute, oldTrack.onended], [null, null, null], 'the old track is let go')
  bob.control('volume', { gains: { alice: 0 } })
  assert.ok(oldGain.disconnected)
  const live = bobEnv.contexts[0].nodes.filter((node) => node.gain && !node.disconnected)
  assert.deepEqual(live.map((node) => node.gain.value), [0])
})

test('a call cancelled while a device prompt is open asks for nothing more', async () => {
  const devices = fakeDevices({ deferMedia: true })
  const session = openCall(environment({ devices }), { audio: true, video: true })
  await settle(4)
  assert.equal(devices.requests.length, 1)
  session.control('cancel')
  // The camera prompt is refused after cancellation: no audio-only or
  // video-only fallback prompt follows.
  devices.prompts[0].reject(domError('NotAllowedError'))
  await settle(10)
  assert.equal(devices.requests.length, 1)
  assert.equal(session.events('error').length, 0)
  await assert.rejects(session.result, (error) => error.code === 'aborted')

  // A grant that lands after cancellation is released at once.
  const late = fakeDevices({ deferMedia: true })
  const other = openCall(environment({ devices: late }), { audio: true })
  await settle(4)
  other.control('cancel')
  const track = new FakeTrack('audio')
  late.prompts[0].resolve(new FakeStream([track]))
  await settle(10)
  assert.equal(track.stops, 1)
  assert.equal(late.requests.length, 1)
})

test('a microphone that ended (unplugged or revoked) is asked for again when turned back on', async () => {
  const { aliceEnv, alice, bob, alicePc } = await connectedPair()
  const [microphone] = aliceEnv.devices.granted[0].getAudioTracks()
  microphone.end()
  await settle(10)
  assert.deepEqual(alice.events('local').at(-1), { audio: false, video: true, screen: false })
  assert.equal(lastPeer(bob).audio, false)

  // The owner allowed the microphone at Start: getting it back asks only the browser.
  alice.control('local', { audio: true })
  assert.equal(aliceEnv.ask, null)
  await settle(20)
  assert.equal(aliceEnv.devices.requests.length, 2, 'a fresh microphone was requested')
  const [fresh] = aliceEnv.devices.granted[1].getAudioTracks()
  assert.equal(alicePc.transceivers[0].sender.track, fresh)
  assert.deepEqual(alice.events('local').at(-1), { audio: true, video: true, screen: false })
  assert.equal(lastPeer(bob).audio, true)
  assert.equal(alicePc.offers, 1, 'no renegotiation')
})

test('a call starts only when the owner presses Start on the shell\'s own prompt', async () => {
  const env = environment()
  const session = openCall(env, { audio: true, video: true }, undefined, { start: false })
  assert.deepEqual({ ...env.ask, allow: undefined, deny: undefined },
    { start: true, audio: true, video: true, screen: false, allow: undefined, deny: undefined })
  assert.equal(env.indicator.live, false)
  await settle(4)
  assert.deepEqual(env.devices.requests, [], 'nothing is asked of the browser before Start')
  assert.equal(session.events('ready').length, 0)
  env.answer(true)
  assert.equal(env.devices.requests.length, 1, 'the devices are asked for from the Start click')
  assert.deepEqual(await session.ready, { audio: true, video: true, playback: 'running' })
  assert.equal(env.indicator.live, true)
  assert.equal(env.ask, null)

  // Not now, or no answer within a minute, refuses the call and touches nothing.
  for (const answer of [(refusing) => refusing.answer(false), (refusing) => refusing.elapse(60_000)]) {
    const refusing = environment()
    const refused = openCall(refusing, { audio: false }, undefined, { start: false })
    answer(refusing)
    assert.equal(refused.log.find(([kind]) => kind === 'failure')?.[1].code, 'denied')
    assert.deepEqual(refusing.devices.requests, [])
    assert.equal(refusing.indicator, null)
    assert.equal(refusing.contexts[0].state, 'closed')
    assert.equal(refusing.timerCount, 0)
  }

  // Hiding the app while the owner is being asked withdraws the question.
  const hidden = environment()
  const withdrawn = openCall(hidden, { audio: true }, undefined, { start: false })
  withdrawn.control('cancel')
  assert.equal(hidden.indicator, null)
  assert.equal(hidden.timerCount, 0)
  await assert.rejects(withdrawn.result, (error) => error.code === 'aborted')
  assert.deepEqual(hidden.devices.requests, [])
})

test('each device is asked about once per call: muting and unmuting it after that asks nothing', async () => {
  const { aliceEnv, alice, bob, alicePc } = await connectedPair({ aliceInput: { audio: true, video: false } })
  // The microphone was allowed at Start, so the app mutes and unmutes freely
  // while it stays open; the shell's indicator always shows which it is.
  alice.control('local', { audio: false })
  await settle(10)
  assert.equal(aliceEnv.ask, null, 'muting asks nothing')
  assert.equal(aliceEnv.indicator.audio, 'muted')
  assert.equal(lastPeer(bob).audio, false)
  alice.control('local', { audio: true })
  await settle(10)
  assert.equal(aliceEnv.ask, null, 'unmuting an allowed microphone asks nothing')
  assert.equal(aliceEnv.indicator.audio, 'on')
  assert.equal(lastPeer(bob).audio, true)
  assert.equal(aliceEnv.devices.requests.length, 1, 'the open microphone is reused')

  // A device not yet allowed asks; requests made meanwhile join one question,
  // and an answer to the narrower wording cannot approve the wider one.
  alice.control('local', { video: true })
  const narrower = aliceEnv.ask
  alice.control('screen', { share: true })
  narrower.allow()
  assert.deepEqual({ ...aliceEnv.ask, allow: undefined, deny: undefined },
    { start: false, audio: false, video: true, screen: true, allow: undefined, deny: undefined })
  assert.equal(aliceEnv.devices.displayRequests.length, 0)

  // An app that turns a device off again withdraws it from the question.
  alice.control('local', { video: false })
  assert.deepEqual([aliceEnv.ask.video, aliceEnv.ask.screen], [false, true])
  aliceEnv.answer(true)
  await settle(10)
  assert.equal(aliceEnv.devices.displayRequests.length, 1)
  assert.equal(aliceEnv.indicator.screen, true)
  // Once allowed, sharing again goes straight to the browser's picker.
  alice.control('screen', { share: false })
  alice.control('screen', { share: true })
  assert.equal(aliceEnv.ask, null)
  assert.equal(aliceEnv.devices.displayRequests.length, 2)
  assert.equal(alicePc.offers, 1, 'no renegotiation')

  alice.control('local', { video: true })
  alice.control('local', { video: false })
  assert.equal(aliceEnv.ask, null, 'a withdrawn question disappears')
  const events = alice.log.length
  alice.control('local', { audio: true, video: false })
  assert.equal(alice.log.length, events, 'a control that changes nothing reports nothing')
})

test('after Not now the app must wait before asking again, longer each time', async () => {
  const env = environment()
  const first = openCall(env, { audio: true }, undefined, { start: false })
  env.answer(false)
  assert.equal(first.log.find(([kind]) => kind === 'failure')?.[1].code, 'denied')
  // A repeat open inside the back-off is refused without a prompt.
  assert.throws(() => openCall(env, { audio: true }, undefined, { start: false }), (error) => error.code === 'retry_later')
  assert.equal(env.indicator, null)
  env.advance(10_000)
  // No answer is not a Not now (the prompt may have been hidden under the
  // shell's drawer): the call is refused, but the app may ask again at once.
  const unanswered = openCall(env, { audio: true }, undefined, { start: false })
  env.elapse(60_000)
  assert.equal(unanswered.log.find(([kind]) => kind === 'failure')?.[1].code, 'denied')
  openCall(env, { audio: true }, undefined, { start: false })
  env.answer(false) // a second Not now: the wait doubles
  env.advance(19_999)
  assert.throws(() => openCall(env, { audio: true }, undefined, { start: false }), (error) => error.code === 'retry_later')
  env.advance(1)
  const call = openCall(env, { audio: true })
  await call.ready

  // An app that keeps opening and ending calls to raise the Start prompt again
  // is backed off as if the owner had said Not now.
  call.control('finish')
  await call.result
  const withdrawn = openCall(env, { audio: true }, undefined, { start: false })
  withdrawn.control('finish')
  assert.throws(() => openCall(env, { audio: true }, undefined, { start: false }), (error) => error.code === 'retry_later')
  env.advance(10_000)
  const again = openCall(env, { audio: true })
  await again.ready

  // Start forgave it; a refused device starts a new back-off for devices too.
  const requests = env.devices.requests.length
  again.control('local', { video: true })
  env.answer(false)
  again.control('local', { video: true })
  assert.equal(env.ask, null)
  assert.deepEqual(again.events('error').map((e) => e.code), ['denied', 'retry_later'])
  env.advance(10_000)
  again.control('local', { video: true })
  assert.equal(env.ask.video, true)
  assert.equal(env.devices.requests.length, requests)

  // Allow sends nothing to the app until the camera actually arrives.
  const locals = again.events('local').length
  env.answer(true)
  assert.equal(again.events('local').length, locals)
  await settle(10)
  assert.deepEqual(again.events('local').slice(locals), [{ audio: true, video: true, screen: false }])
})

test('a call holds Safari\'s recording audio session only while it has a microphone', async () => {
  const audioSession = { type: 'auto' }
  Object.defineProperty(globalThis.navigator, 'audioSession', { value: audioSession, configurable: true })
  try {
    const listenerEnv = environment()
    const listener = openCall(listenerEnv, { audio: false })
    await listener.ready
    assert.equal(audioSession.type, 'auto', 'a listener keeps the ordinary session')
    // Held before the microphone is asked for, then released when it ends.
    listener.control('local', { audio: true })
    listenerEnv.answer(true)
    assert.equal(audioSession.type, 'play-and-record')
    await settle(10)
    listenerEnv.devices.granted[0].getAudioTracks()[0].end()
    assert.equal(audioSession.type, 'auto')

    const speaker = openCall(environment(), { audio: true })
    assert.equal(audioSession.type, 'play-and-record')
    await speaker.ready
    speaker.control('finish')
    assert.equal(audioSession.type, 'auto')
    listener.control('finish')
  } finally {
    delete globalThis.navigator.audioSession
  }
})

test('the shell shows its own indicator while a call is live, and its End finishes the call', async () => {
  const { aliceEnv, alice, alicePc } = await connectedPair()
  assert.deepEqual({ ...aliceEnv.indicator, end: typeof aliceEnv.indicator.end },
    { live: true, audio: 'on', video: 'on', screen: false, endsIn: null, ask: null, end: 'function' })
  alice.control('local', { audio: false })
  alice.control('screen', { share: true })
  aliceEnv.answer(true)
  await settle(10)
  assert.deepEqual({ ...aliceEnv.indicator, end: undefined }, { live: true, audio: 'muted', video: 'on', screen: true, endsIn: null, ask: null, end: undefined })

  aliceEnv.advance(1500)
  aliceEnv.indicator.end()
  assert.deepEqual(await alice.result, { durationMs: 1500, reason: 'owner' })
  assert.equal(aliceEnv.indicator, null)
  assert.ok(alicePc.closed)
  assert.ok(aliceEnv.devices.granted[0].getTracks().every((track) => track.stops === 1))
  assert.equal(aliceEnv.devices.displays[0].getTracks()[0].stops, 1)

  // A listener is in a call too.
  const listener = environment()
  await openCall(listener, { audio: false }).ready
  assert.deepEqual({ ...listener.indicator, end: undefined }, { live: true, audio: 'off', video: 'off', screen: false, endsIn: null, ask: null, end: undefined })
})

test('a call ends by itself at its reviewed length', async () => {
  const env = environment()
  const session = openCall(env, { audio: true }, { max_peers: 2, max_call_minutes: 2 })
  await session.ready
  env.advance(59_000)
  env.fireTimers()
  assert.equal(env.indicator.endsIn, null, 'no countdown before the last minute')
  env.advance(1_000)
  env.fireTimers()
  assert.equal(env.indicator.endsIn, 60, 'the shell warns a minute before the end')
  env.advance(59_000)
  env.fireTimers()
  assert.equal(env.indicator.endsIn, 1)
  assert.equal(session.events('result').length, 0)
  env.advance(1_000)
  env.fireTimers()
  assert.deepEqual(session.events('result'), [{ durationMs: 120_000, reason: 'time_limit' }])
  assert.equal(env.devices.granted[0].getTracks()[0].stops, 1)
  assert.equal(env.indicator, null)
  assert.equal(env.timerCount, 0)

  // An unreviewed or out-of-range length falls back to an hour, at most four.
  for (const [limit, minutes] of [[undefined, 60], [10_000, 240]]) {
    const capped = environment()
    const call = openCall(capped, { audio: false }, { max_call_minutes: limit })
    await call.ready
    capped.advance(minutes * 60_000 - 1)
    capped.fireTimers()
    assert.equal(call.events('result').length, 0)
    capped.advance(1)
    capped.fireTimers()
    assert.equal(call.events('result')[0]?.reason, 'time_limit')
  }
})

test('the host keeps one call per frame and ends it on deactivation and detach', async () => {
  const env = environment()
  const providers = builtInCapabilityProviders({ call: env.deps })
  const sent = []
  const source = { id: 'frame' }
  const host = createCapabilityHost({
    providers: { [MEDIA_CALL]: providers[MEDIA_CALL] },
    getDeclaration: () => ({ version: 1, lifecycle: 'active_frame', limits: { max_peers: 4 } }),
    isActive: () => true,
    send(_target, message) { sent.push(message) },
  })
  const message = (requestId, type, fields) => host.handle(source, { type, requestId, capability: MEDIA_CALL, ...fields })
  const of = (requestId, type) => sent.filter((m) => m.requestId === requestId && m.type === type)

  message('call-1', 'moebius:capability-open', { version: 1, input: { audio: true, video: true } })
  // Sent before readiness, it waits for the owner and the devices.
  message('call-1', 'moebius:capability-control', { action: 'connect', value: { peer: 'p1', polite: false } })
  await settle(4)
  assert.equal(env.rtc.instances.length, 0)
  env.answer(true)
  await settle()
  assert.equal(of('call-1', 'moebius:capability-ready').length, 1)
  assert.equal(env.rtc.instances.length, 1)
  message('call-2', 'moebius:capability-open', { version: 1, input: {} })
  assert.equal(of('call-2', 'moebius:capability-error')[0].code, 'busy')

  host.deactivate()
  await settle(4)
  assert.equal(of('call-1', 'moebius:capability-error')[0].code, 'aborted')
  assert.ok(env.rtc.instances[0].closed)
  assert.equal(env.contexts[0].state, 'closed')

  // Detached while the owner is still being asked: the question goes too.
  message('call-3', 'moebius:capability-open', { version: 1, input: {} })
  await settle()
  assert.equal(env.ask.start, true)
  host.detachSource(source)
  await settle(4)
  assert.equal(of('call-3', 'moebius:capability-error')[0].code, 'aborted')
  assert.equal(env.indicator, null)
  for (const entry of sent) assertPlainJson(entry.value ?? null, entry.type)
})

test('the tile layer reuses elements, stacks in list order, and clears on destroy', () => {
  const document = fakeDocument()
  const container = document.createElement('div')
  const layer = createCallTileLayer({ getContainer: () => container })
  const a = new FakeStream([new FakeTrack('video')])
  const b = new FakeStream([new FakeTrack('video')])
  const tile = (peer, stream, x) => ({ peer, stream, x, y: 0, width: 10, height: 10, radius: 2, opacity: 1, fit: 'cover', mirror: false })
  layer.paint([tile('p1', a, 0), tile('p2', b, 20)])
  const [first, second] = container.children
  layer.paint([tile('p1', a, 5), tile('p2', b, 20), tile('p1', a, 40)])
  assert.equal(container.children[0], first, 'moved in place')
  assert.equal(first.style.left, '5px')
  assert.equal(container.children[1], second)
  assert.equal(container.children.length, 3, 'a person can be painted twice')
  assert.equal(container.children[2].style.zIndex, '3')
  layer.paint([tile('p2', b, 20)])
  assert.equal(container.children.length, 1)
  layer.destroy()
  assert.equal(container.children.length, 0)
})

test('a candidate relayed ahead of its description waits for it', async () => {
  const rtc = fakeRtc()
  const env = environment({ rtc })
  const session = openCall(env, { audio: true })
  await session.ready
  session.control('connect', { peer: 'p1', polite: true })
  const [pc] = rtc.instances
  for (let i = 0; i < 34; i += 1) {
    session.control('signal', { peer: 'p1', data: { candidate: { candidate: `candidate:${i}`, sdpMLineIndex: 0 } } })
  }
  await settle(10)
  assert.deepEqual(pc.candidates, [], 'nothing reaches the browser before the description')
  assert.equal(session.events('error').filter((e) => e.code === 'limit_exceeded').length, 2, 'at most 32 wait')

  const far = new rtc.FakePeerConnection({})
  far.addTransceiver('audio', { direction: 'sendrecv' })
  far.addTransceiver('video', { direction: 'sendrecv' })
  await far.setLocalDescription()
  session.control('signal', { peer: 'p1', data: { description: { type: 'offer', sdp: far.localDescription.sdp } } })
  await settle(10)
  assert.deepEqual(pc.candidates.map((c) => c.candidate), Array.from({ length: 32 }, (_, i) => `candidate:${i}`))
  session.control('signal', { peer: 'p1', data: { candidate: { candidate: 'candidate:late' } } })
  await settle(4)
  assert.equal(pc.candidates.at(-1).candidate, 'candidate:late')
})

test('the shell\'s call indicator names the app\'s question, keeps Start asleep at first, and offers End while live', () => {
  const render = (call) => renderToStaticMarkup(createElement(CallIndicator, { call, appName: 'Party' }))
  const noop = () => {}
  assert.equal(render(null), '')

  const starting = render({ live: false, audio: 'off', video: 'off', screen: false, end: null,
    ask: { start: true, audio: true, video: true, screen: false, allow: noop, deny: noop } })
  assert.match(starting, /Party wants to start a call with your mic, camera/)
  assert.doesNotMatch(starting, />End</)
  // A question that has just appeared cannot be answered yet: the shell's
  // answer guard keeps Start asleep until it has been seen.
  assert.match(starting, /<button[^>]*aria-disabled="true"[^>]*>Start<\/button>/)
  assert.match(starting, /<button[^>]*>Not now<\/button>/)

  const live = render({ live: true, audio: 'off', video: 'on', screen: true, end: noop,
    ask: { start: false, audio: true, video: false, screen: false, allow: noop, deny: noop } })
  assert.match(live, /In a call: camera on, screen shared/)
  assert.match(live, /<button[^>]*>End<\/button>/)
  assert.match(live, /Party wants to turn on your mic/)
  assert.match(live, /<button[^>]*aria-disabled="true"[^>]*>Allow<\/button>/)

  assert.match(render({ live: true, audio: 'off', video: 'off', screen: false, end: noop, ask: null }), /In a call: listening/)
  // A muted device is still open, and says so; the last minute counts down.
  const muted = render({ live: true, audio: 'muted', video: 'on', screen: false, endsIn: 42, end: noop, ask: null })
  assert.match(muted, /In a call: mic muted, camera on/)
  assert.match(muted, /Ends in 0:42/)

  // While the shell covers the app, the question is not shown at all, so it
  // starts its wait afresh when revealed; End stays available.
  const asking = { live: true, audio: 'on', video: 'off', screen: false, end: noop,
    ask: { start: false, audio: false, video: true, screen: false, allow: noop, deny: noop } }
  const covered = renderToStaticMarkup(createElement(CallIndicator, { call: asking, appName: 'Party', covered: true }))
  assert.doesNotMatch(covered, /Allow|wants to/)
  assert.match(covered, />End</)
  assert.equal(renderToStaticMarkup(createElement(CallIndicator, {
    call: { ...asking, live: false, end: null, ask: { ...asking.ask, start: true } }, appName: 'Party', covered: true,
  })), '')
})
