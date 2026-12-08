/**
 * Shell side of `media.call` v1: live calls for opaque apps.
 *
 * The shell holds the microphone, camera, any shared screen, every
 * RTCPeerConnection, Web Audio playback and the painted video tiles. The app
 * relays the opaque `signal` payloads between participants and steers volumes
 * and tile rectangles; every value it sees is plain JSON.
 *
 * Each connection has one audio and one video sender from the start: the
 * impolite side offers them, the polite side answers. Muting, a device turned
 * on later and a shared screen (which takes the camera's place) only swap the
 * track being sent, so a connection never renegotiates except to restart ICE.
 * A negotiated data channel carries each side's `{audio, video, screen}` state,
 * so a camera turned off clears its tile instead of painting black frames.
 *
 * Consent: the app's reviewed grant only lets it ask. A call starts, and the
 * microphone, camera or a screen turns on, only when the owner presses Start
 * or Allow on the shell's own indicator (`onIndicator`), which also carries End
 * while the call is live. The call ends when the app is hidden, and by itself
 * after the reviewed `max_call_minutes`. Only a peer the app connected receives
 * media: an offer from any other peer is dropped. The app chooses its peers,
 * so it can be one itself: whatever is sent may reach the app's own service.
 */

import { acquireAudioSession } from './audioSession.js'

export const MEDIA_CALL = 'media.call'
const SELF = 'self'

const PEER_ID = /^[A-Za-z0-9_.:~@-]{1,80}$/
// `scheme:host[:port][?transport=udp|tcp]`, compared in lower case against the
// reviewed `origins` (backend `_normalize_ice_servers` makes the same form).
const ICE_URL = /^(stuns?|turns?):([a-z0-9.-]+)(?::(\d{1,5}))?(\?transport=(?:udp|tcp))?$/
const DEFAULT_MAX_PEERS = 8
const HARD_MAX_PEERS = 16
const DEFAULT_MAX_MINUTES = 60
const HARD_MAX_MINUTES = 240
const MAX_ICE_SERVERS = 4
const MAX_SDP = 100 * 1024
const MAX_CANDIDATE = 2048
const MAX_FIELD = 256
const MAX_GAINS = 64
const MAX_PENDING = 256
const MAX_EARLY_CANDIDATES = 32
const MAX_COORDINATE = 100_000
const TICK_MS = 200
// An unanswered question to the owner lapses, as Not now, after this long.
const ASK_TIMEOUT_MS = 60_000
// After Not now the app may not ask again for this long, doubling per refusal.
const BACKOFF_FIRST_MS = 10_000
const BACKOFF_MAX_MS = 5 * 60_000
// The shell's indicator counts down this last stretch before the time limit.
const WARN_BEFORE_END_MS = 60_000
const STATE_CHANNEL_ID = 0
const CONTROLS = new Set(['connect', 'signal', 'disconnect', 'volume', 'tiles', 'local', 'screen'])
const CONNECTED = new Set(['connected', 'completed'])
const ENDED = new Set(['disconnected', 'failed', 'closed'])
// Screens favour legible detail over motion, capped at 1080p for the mesh. The
// Möbius tab itself is left out of the picker: sharing it would show peers the
// owner's chats and other apps.
const DISPLAY = {
  video: { frameRate: { ideal: 15, max: 30 }, width: { max: 1920 }, height: { max: 1080 } },
  audio: false,
  selfBrowserSurface: 'exclude',
}

// --- Checking what the app sends ---------------------------------------------------------

function callError(code, message, name = 'CapabilityError') {
  return Object.assign(new Error(message), { name, code })
}

const invalid = (message) => callError('invalid_request', message, 'TypeError')
const retryLater = (ms) => callError('retry_later',
  `The owner chose Not now. The app can ask again in ${Math.ceil(ms / 1000)} seconds.`, 'NotAllowedError')
const deviceWords = (kinds) => [kinds.audio && 'microphone', kinds.video && 'camera', kinds.screen && 'screen share'].filter(Boolean)
const isNumber = (value) => typeof value === 'number' && Number.isFinite(value)
const clamp = (value, low, high) => Math.min(high, Math.max(low, value))
const isText = (value, max) => typeof value === 'string' && value.length <= max

function isPlainObject(value) {
  if (!value || typeof value !== 'object') return false
  const prototype = Object.getPrototypeOf(value)
  return prototype === Object.prototype || prototype === null
}

function fields(value, allowed, label) {
  if (!isPlainObject(value)) throw invalid(`${label} must be an object.`)
  const unknown = Object.keys(value).filter((key) => !allowed.includes(key))
  if (unknown.length) throw invalid(`Unknown ${label} field: ${unknown.slice(0, 4).map((k) => k.slice(0, 40)).join(', ')}.`)
  return value
}

const readPeer = (value) => (typeof value === 'string' && value !== SELF && PEER_ID.test(value) ? value : null)

function requirePeer(value) {
  const id = readPeer(value)
  if (!id) throw invalid('A call peer id must be 1-80 letters, digits, or `_.:~@-` characters, and not `self`.')
  return id
}

function canonicalIceUrl(url) {
  const match = isText(url, 512) && ICE_URL.exec(url.trim().toLowerCase())
  if (!match) return null
  const [, scheme, host, port, transport = ''] = match
  return `${scheme}:${host}${port ? `:${Number(port)}` : ''}${transport}`
}

// The owner's device contacts every STUN/TURN server a call uses, so only the
// servers the manifest names in its reviewed `origins` may be used.
function readIceServer(entry, index, reviewed) {
  fields(entry, ['urls', 'username', 'credential'], `iceServers[${index}]`)
  const given = typeof entry.urls === 'string' ? [entry.urls] : entry.urls
  const urls = Array.isArray(given) ? given.map(canonicalIceUrl) : []
  if (!urls.length || urls.length > 4 || urls.includes(null)) {
    throw invalid(`iceServers[${index}].urls must be 1-4 stun:, stuns:, turn:, or turns: server URLs.`)
  }
  const unreviewed = urls.find((url) => !reviewed.includes(url))
  if (unreviewed) {
    throw callError('undeclared', `iceServers[${index}] uses ${unreviewed}, which the app's \`media.call\` origins do not name.`)
  }
  const server = { urls }
  for (const key of ['username', 'credential']) {
    if (entry[key] === undefined) continue
    if (!isText(entry[key], MAX_FIELD)) throw invalid(`iceServers[${index}].${key} must be a string of at most ${MAX_FIELD} characters.`)
    server[key] = entry[key]
  }
  if (urls.some((u) => u.startsWith('turn')) && !(server.username && server.credential)) {
    throw invalid(`iceServers[${index}] needs a username and credential for its TURN URLs.`)
  }
  return server
}

function readRequest(input, declaration) {
  fields(input ?? {}, ['audio', 'video', 'iceServers'], 'media.call input')
  const { audio = true, video = false, iceServers = [] } = input ?? {}
  if (typeof audio !== 'boolean' || typeof video !== 'boolean') throw invalid('Call `audio` and `video` must be true or false.')
  if (!Array.isArray(iceServers) || iceServers.length > MAX_ICE_SERVERS) {
    throw invalid(`Call \`iceServers\` must be an array of at most ${MAX_ICE_SERVERS} servers.`)
  }
  const reviewed = (key, fallback, ceiling) => {
    const value = Math.floor(Number(declaration?.limits?.[key]))
    return value >= 1 ? Math.min(ceiling, value) : fallback
  }
  return {
    audio,
    video,
    iceServers: iceServers.map((entry, index) => readIceServer(entry, index, Array.isArray(declaration?.origins) ? declaration.origins : [])),
    maxPeers: reviewed('max_peers', DEFAULT_MAX_PEERS, HARD_MAX_PEERS),
    maxDurationMs: reviewed('max_call_minutes', DEFAULT_MAX_MINUTES, HARD_MAX_MINUTES) * 60_000,
  }
}

// Every connection carries exactly one audio and one video section (plus the
// state channel). A description with more would add receivers the app's
// per-peer volume cannot reach, so it is refused before the browser sees it.
function hasOneSectionEach(sdp) {
  const media = sdp.match(/^m=\S+/gm) || []
  const count = (kind) => media.filter((line) => line === `m=${kind}`).length
  return count('audio') === 1 && count('video') === 1 && count('application') <= 1
    && media.length === 2 + count('application')
}

function readSignal(data) {
  const keys = isPlainObject(data) ? Object.keys(data) : []
  if (keys.length !== 1 || !['description', 'candidate', 'waiting'].includes(keys[0])) {
    throw invalid('Call signal `data` must contain exactly one `description`, `candidate` or `waiting`.')
  }
  if (keys[0] === 'waiting') {
    if (data.waiting !== true) throw invalid('A call `waiting` signal must be true.')
    return { waiting: true }
  }
  if (data.description) {
    const { type, sdp } = fields(data.description, ['type', 'sdp'], 'call description')
    if ((type !== 'offer' && type !== 'answer') || !sdp || !isText(sdp, MAX_SDP)) {
      throw invalid(`A call description needs type \`offer\` or \`answer\` and an sdp of 1-${MAX_SDP} characters.`)
    }
    if (!hasOneSectionEach(sdp)) throw invalid('A call description must carry exactly one audio and one video section.')
    return { description: { type, sdp } }
  }
  if (data.candidate === null) return { candidate: null }
  const { candidate, sdpMid, sdpMLineIndex, usernameFragment } = fields(
    data.candidate, ['candidate', 'sdpMid', 'sdpMLineIndex', 'usernameFragment'], 'call candidate',
  )
  const optional = (value) => value === undefined || value === null || isText(value, MAX_FIELD)
  const index = sdpMLineIndex === undefined || sdpMLineIndex === null
    || (Number.isInteger(sdpMLineIndex) && sdpMLineIndex >= 0 && sdpMLineIndex <= 65_535)
  if (!isText(candidate, MAX_CANDIDATE) || !optional(sdpMid) || !optional(usernameFragment) || !index) {
    throw invalid('A call candidate has a field of the wrong type or size.')
  }
  const value = { candidate }
  if (sdpMid !== undefined) value.sdpMid = sdpMid
  if (sdpMLineIndex !== undefined) value.sdpMLineIndex = sdpMLineIndex
  if (usernameFragment !== undefined) value.usernameFragment = usernameFragment
  return { candidate: value }
}

function readTiles(value, maxTiles) {
  fields(value, ['tiles'], 'call tiles control')
  if (!Array.isArray(value.tiles)) throw invalid('Call `tiles` must be an array.')
  if (value.tiles.length > maxTiles) throw callError('limit_exceeded', `At most ${maxTiles} call tiles can be painted.`, 'RangeError')
  return value.tiles.map((tile, i) => {
    const label = `tiles[${i}]`
    fields(tile, ['peer', 'x', 'y', 'width', 'height', 'radius', 'mirror', 'opacity'], label)
    const peer = tile.peer === SELF ? SELF : readPeer(tile.peer)
    if (!peer) throw invalid(`${label}.peer must be \`self\` or a call peer id.`)
    if (![tile.x, tile.y, tile.width, tile.height].every(isNumber) || tile.width <= 0 || tile.height <= 0) {
      throw invalid(`${label} needs finite x and y and a positive width and height.`)
    }
    if (![tile.radius, tile.opacity].every((v) => v === undefined || isNumber(v))) throw invalid(`${label} radius and opacity must be numbers.`)
    if (tile.mirror !== undefined && typeof tile.mirror !== 'boolean') throw invalid(`${label}.mirror must be true or false.`)
    return {
      peer,
      x: clamp(tile.x, -MAX_COORDINATE, MAX_COORDINATE),
      y: clamp(tile.y, -MAX_COORDINATE, MAX_COORDINATE),
      width: Math.min(tile.width, MAX_COORDINATE),
      height: Math.min(tile.height, MAX_COORDINATE),
      radius: clamp(tile.radius ?? 0, 0, MAX_COORDINATE),
      mirror: tile.mirror,
      opacity: clamp(tile.opacity ?? 1, 0, 1),
    }
  })
}

// --- Media helpers -----------------------------------------------------------------------

const deniedMedia = (error) => ['NotAllowedError', 'PermissionDeniedError', 'SecurityError'].includes(error?.name)

function mediaFailure(errors) {
  const denied = errors.find(deniedMedia)
  return denied
    ? callError('denied', 'Microphone or camera access was denied. Allow it for this site in the browser, then try again.', 'NotAllowedError')
    : callError('unavailable', 'No usable microphone or camera was found, or another app is using it.', 'NotFoundError')
}

function screenFailure(error) {
  if (error?.name === 'InvalidStateError') {
    return callError('denied', 'Screen sharing must start from a click or key press in the app.', 'NotAllowedError')
  }
  return deniedMedia(error)
    ? callError('denied', 'Screen sharing was cancelled or blocked.', 'NotAllowedError')
    : callError('unavailable', 'No screen could be shared from this device.', 'NotFoundError')
}

function mediaConstraints(audio, video) {
  return {
    audio: audio && { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    video: video && { facingMode: 'user', width: { ideal: 640 }, height: { ideal: 360 }, frameRate: { ideal: 24 } },
  }
}

const live = (track) => Boolean(track) && track.readyState !== 'ended' && track.enabled !== false
const receiving = (track) => Boolean(track) && track.readyState !== 'ended' && !track.muted

function stopTracks(stream) {
  for (const track of stream?.getTracks?.() || []) {
    track.onended = null
    try { track.stop() } catch { /* already stopped */ }
  }
}

function disconnect(...nodes) {
  for (const node of nodes) {
    try { node?.disconnect?.() } catch { /* already disconnected */ }
  }
}

function createMeter(audioContext, stream) {
  const source = audioContext.createMediaStreamSource(stream)
  const analyser = audioContext.createAnalyser()
  analyser.fftSize = 512
  source.connect(analyser)
  return { source, analyser, samples: new Float32Array(analyser.fftSize), smoothed: 0 }
}

// A smoothed 0..1 speaking level: -60 dBFS is silence and -10 dBFS full. It
// rises fast and falls slowly, so meters do not flicker between words.
function measure(meter) {
  meter.analyser.getFloatTimeDomainData(meter.samples)
  let sum = 0
  for (const sample of meter.samples) sum += sample * sample
  const rms = Math.sqrt(sum / meter.samples.length)
  const raw = rms > 0 ? clamp((20 * Math.log10(rms) + 60) / 50, 0, 1) : 0
  meter.smoothed = raw >= meter.smoothed ? raw * 0.7 + meter.smoothed * 0.3 : raw * 0.35 + meter.smoothed * 0.65
  return Math.round(meter.smoothed * 100) / 100
}

function candidateSignal(candidate) {
  if (!candidate) return { candidate: null }
  const { candidate: text = '', sdpMid, sdpMLineIndex, usernameFragment } = candidate.toJSON?.() ?? candidate
  const value = { candidate: text }
  if (typeof sdpMid === 'string') value.sdpMid = sdpMid
  if (Number.isInteger(sdpMLineIndex)) value.sdpMLineIndex = sdpMLineIndex
  if (typeof usernameFragment === 'string') value.usernameFragment = usernameFragment
  return { candidate: value }
}

// --- The owner's consent -------------------------------------------------------------------
//
// The app's reviewed grant only lets it ask. Starting a call, and the first use
// in it of the microphone, camera or a screen, each wait for the owner to press
// Start or Allow on the shell's own indicator, which the app can neither press
// nor paint over; the indicator keeps that button asleep until the question has
// been seen (AppCanvas's CallIndicator). An allowed device may then be muted
// and unmuted freely, and turning anything off never asks.

const kindsOf = (question) => ({ audio: Boolean(question.audio), video: Boolean(question.video), screen: Boolean(question.screen) })

function createOwnerConsent(env, onChange) {
  const { refusals, now } = env
  // What the owner has allowed in this call.
  const allowed = { audio: false, video: false, screen: false }
  let open = null // the question the indicator is putting to the owner

  function backOff() {
    const wait = refusals.wait(now())
    if (wait > 0) throw retryLater(wait)
  }

  function ask(question) {
    const asked = { ...question }
    open = asked
    asked.timer = env.startTimeout(() => settle(asked, false, 'timeout'), ASK_TIMEOUT_MS)
    onChange()
  }

  function clear() {
    if (open) env.stopTimeout(open.timer)
    open = null
  }

  function settle(asked, yes, why = 'declined') {
    if (open !== asked) return
    clear()
    const kinds = kindsOf(asked)
    if (yes) {
      refusals.forgive()
      for (const kind of Object.keys(kinds)) allowed[kind] ||= kinds[kind]
      asked.allow(kinds)
    } else {
      // Only the owner's own Not now backs the app off. A question that went
      // unanswered may simply have been hidden under the shell's drawer.
      if (why !== 'timeout') refusals.note(now())
      asked.deny(kinds, why)
    }
    onChange()
  }

  return {
    allowed,
    backOff,
    start(question) {
      backOff()
      ask(question)
    },
    // Further device requests join the open question as a new one: an Allow
    // given to the narrower wording can never approve the wider, and the
    // indicator waits again before its Allow wakes.
    devices(kinds, handlers) {
      if (!open) backOff()
      const joined = open?.devices ? { ...kindsOf(open), ...kinds } : kinds
      clear()
      ask({ devices: true, ...joined, ...handlers })
    },
    // An app that turns a device off again withdraws it from the question.
    withdraw(kind) {
      if (!open?.devices || !open[kind]) return
      open[kind] = false
      if (!open.audio && !open.video && !open.screen) clear()
      onChange()
    },
    // The call ended with the question still open. An app that keeps opening
    // and ending calls to raise the Start prompt is backed off as for Not now.
    abandon() {
      if (open && !open.devices) refusals.note(now())
      clear()
    },
    view() {
      const asked = open
      return asked && {
        start: !asked.devices,
        ...kindsOf(asked),
        allow: () => settle(asked, true),
        deny: () => settle(asked, false),
      }
    },
  }
}

// --- One peer connection -------------------------------------------------------------------
//
// Each connection has one audio and one video sender from the start: the
// impolite side offers them, the polite side answers. A negotiated data channel
// carries each side's `{audio, video, screen}` state. `call` is the session the
// link belongs to: its devices, playback and the app's channel.

const iceUfrag = (sdp) => sdp.match(/^a=ice-ufrag:(\S+)/m)?.[1] ?? null

function createPeerLink(id, polite, call) {
  const { env, request, channel, audioContext } = call
  const pc = new env.RTCPeerConnectionCtor({ iceServers: request.iceServers })
  const early = [] // candidates relayed ahead of the description
  let senders = null
  let remote = { audio: true, video: true, screen: false }
  let stateChannel = null
  let queue = Promise.resolve()
  let reported = ''
  let described = false
  let answeredUfrag = null // the polite side's last offer, by its ICE ufrag
  let collided = false
  let closed = false
  const link = { id, polite, audio: null, video: null, snapshot, sendLocal, signal, close }
  const current = () => !closed && call.isLive()

  function snapshot() {
    const raw = pc.connectionState ?? pc.iceConnectionState
    const state = CONNECTED.has(raw) ? 'connected' : ENDED.has(raw) ? raw : 'connecting'
    const flowing = state === 'connected'
    const video = flowing && (remote.video || remote.screen) && receiving(link.video?.track)
    return { peer: id, state, audio: flowing && remote.audio && receiving(link.audio?.track), video, screen: video && remote.screen }
  }

  function refresh() {
    if (!current()) return
    const value = snapshot()
    const key = `${value.state}|${value.audio}|${value.video}|${value.screen}`
    if (reported === key) return
    reported = key
    channel.event('peer', value)
    call.changed()
  }

  function sendLocal() {
    if (senders) {
      const sent = call.sending()
      for (const kind of ['audio', 'video']) senders[kind].replaceTrack(sent[kind] || null).catch(() => {})
    }
    if (stateChannel?.readyState !== 'open') return
    try { stateChannel.send(JSON.stringify(call.localState())) } catch { /* closing */ }
  }

  function receiveState(data) {
    let state
    try { state = JSON.parse(isText(data, 128) ? data : 'null') } catch { return }
    if (!current() || !isPlainObject(state) || !['audio', 'video', 'screen'].every((k) => typeof state[k] === 'boolean')) return
    remote = { audio: state.audio, video: state.video, screen: state.screen }
    refresh()
  }

  function releaseAudio() {
    const audio = link.audio
    if (!audio) return
    audio.track.onmute = audio.track.onunmute = audio.track.onended = null
    disconnect(audio.source, audio.analyser, audio.gain)
    if (audio.sink) audio.sink.srcObject = null
    link.audio = null
  }

  function playAudio(track) {
    // A connection has one audio section, so this replaces only a receiver the
    // browser swapped; the old graph must never keep playing past `volume`.
    releaseAudio()
    const stream = new env.MediaStreamCtor([track])
    // Chrome feeds a remote stream into Web Audio only while a media element
    // also plays it. The element stays muted; sound comes from the gain node.
    const sink = env.createElement('audio')
    if (sink) {
      sink.muted = true
      sink.srcObject = stream
      sink.play?.()?.catch?.(() => {})
    }
    const meter = createMeter(audioContext, stream)
    const gain = audioContext.createGain()
    gain.gain.value = call.gainFor(id)
    meter.source.connect(gain)
    gain.connect(audioContext.destination)
    link.audio = { track, sink, gain, ...meter }
    call.resumeAudio()
  }

  function receiveTrack(track) {
    if (!current() || !track) return
    if (track.kind === 'audio' && link.audio?.track !== track) {
      try { playAudio(track) } catch { call.report(id, callError('provider_error', 'This person\'s audio could not be played.')) }
    } else if (track.kind === 'video' && link.video?.track !== track) {
      link.video = { track, stream: new env.MediaStreamCtor([track]) }
    }
    track.onmute = track.onunmute = track.onended = refresh
    refresh()
  }

  function sendDescription() {
    const { type, sdp } = pc.localDescription
    channel.event('signal', { peer: id, data: { description: { type, sdp } } })
  }

  async function negotiate() {
    try {
      await pc.setLocalDescription()
      if (current()) sendDescription()
    } catch {
      if (current()) call.report(id, callError('provider_error', 'The call connection could not be negotiated.'))
    }
  }

  // A `waiting` from the far side. On the impolite side it means the polite
  // side has only now connected, so an offer sent earlier may have been
  // dropped as coming from a stranger: until an answer arrives the offer goes
  // again, by now carrying the candidates gathered so far. On a polite side
  // with no offer yet it means both sides passed `polite: true`; each side
  // reports it once and answers in kind, so the other learns of it too.
  function noteWaiting() {
    if (!polite) {
      if (!described && pc.localDescription?.type === 'offer') sendDescription()
      return
    }
    if (described || collided) return
    collided = true
    call.report(id, invalid('Both sides of a call connection passed `polite: true`; one side must pass `polite: false`.'))
    channel.event('signal', { peer: id, data: { waiting: true } })
  }

  async function receive({ description, candidate }) {
    if (!current()) return
    if (!description) {
      // End-of-candidates is optional; ICE completes without it.
      if (!candidate) return
      if (described) await pc.addIceCandidate(candidate)
      else if (early.length < MAX_EARLY_CANDIDATES) early.push(candidate)
      else call.report(id, callError('limit_exceeded', `At most ${MAX_EARLY_CANDIDATES} candidates can wait for a connection's description.`, 'RangeError'))
      return
    }
    // The impolite side only offers and the polite side only answers.
    if ((description.type === 'offer') !== polite) {
      call.report(id, invalid('Both sides of a call connection passed the same `polite` value.'))
      return
    }
    // A resent offer (noteWaiting) that crossed this side's answer repeats what
    // is already in place; answering it again would draw an error on the far
    // side. An ICE restart brings a new ufrag, so it is never mistaken for one.
    const ufrag = iceUfrag(description.sdp)
    if (description.type === 'offer' && described && ufrag && ufrag === answeredUfrag) return
    await pc.setRemoteDescription(description)
    if (!current()) return
    described = true
    for (const waiting of early.splice(0)) {
      await pc.addIceCandidate(waiting).catch(() => call.report(id, invalid('The browser rejected a call candidate from this person.')))
    }
    if (description.type === 'answer' || !current()) return
    answeredUfrag = ufrag
    if (!senders) {
      // Send on the transceivers the offer created.
      const senderFor = (kind) => {
        const transceiver = pc.getTransceivers().find((t) => t.receiver?.track?.kind === kind)
        if (transceiver) transceiver.direction = 'sendrecv'
        return transceiver?.sender
      }
      senders = { audio: senderFor('audio'), video: senderFor('video') }
      if (!senders.audio || !senders.video) {
        senders = null
        throw invalid('A call offer must carry one audio and one video section.')
      }
      sendLocal()
    }
    await negotiate()
  }

  function signal(data) {
    if (data.waiting) return noteWaiting()
    queue = queue.then(() => receive(data)).catch((error) => {
      // Our own errors carry a string code; browser errors get a stable message.
      if (current()) call.report(id, typeof error?.code === 'string' ? error : invalid('The browser rejected a call signal from this person.'))
    })
  }

  function close() {
    closed = true
    pc.onicecandidate = pc.ontrack = pc.onconnectionstatechange = pc.oniceconnectionstatechange = pc.onnegotiationneeded = null
    if (stateChannel) {
      stateChannel.onopen = stateChannel.onmessage = null
      try { stateChannel.close() } catch { /* already closed */ }
    }
    if (link.video) link.video.track.onmute = link.video.track.onunmute = link.video.track.onended = null
    releaseAudio()
    try { pc.close() } catch { /* already closed */ }
  }

  pc.onicecandidate = (event) => {
    if (current()) channel.event('signal', { peer: id, data: candidateSignal(event?.candidate) })
  }
  pc.ontrack = (event) => receiveTrack(event?.track)
  pc.onconnectionstatechange = refresh
  pc.oniceconnectionstatechange = () => {
    // Only the offering side restarts ICE, so the two sides never offer at once.
    if (current() && pc.iceConnectionState === 'failed' && !polite) pc.restartIce?.()
    refresh()
  }
  pc.onnegotiationneeded = () => {
    if (current() && !polite) void negotiate()
  }
  try {
    stateChannel = pc.createDataChannel('mobius-call-state', { negotiated: true, id: STATE_CHANNEL_ID })
    stateChannel.onopen = sendLocal
    stateChannel.onmessage = (event) => receiveState(event?.data)
  } catch { /* remote media falls back to track liveness */ }
  if (!polite) {
    senders = {
      audio: pc.addTransceiver('audio', { direction: 'sendrecv' }).sender,
      video: pc.addTransceiver('video', { direction: 'sendrecv' }).sender,
    }
    sendLocal()
  } else {
    // The polite side says it is waiting for an offer (see noteWaiting).
    channel.event('signal', { peer: id, data: { waiting: true } })
  }
  refresh()
  return link
}

// --- The session ----------------------------------------------------------------------------
//
// Owns the local devices and screen, the tiles, levels, time limit and
// lifecycle, and dispatches the app's controls. Consent and each connection
// are the two helpers above.

function startCall(request, channel, env) {
  const { mediaDevices, RTCPeerConnectionCtor, MediaStreamCtor, AudioContextCtor, createSurface, now, onIndicator } = env
  if (![RTCPeerConnectionCtor, MediaStreamCtor, AudioContextCtor].every((ctor) => typeof ctor === 'function')
    || ((request.audio || request.video) && typeof mediaDevices?.getUserMedia !== 'function')
    || typeof onIndicator !== 'function') {
    throw callError('unavailable', 'Live calls are unavailable in this browser.', 'NotSupportedError')
  }
  const consent = createOwnerConsent(env, () => showIndicator())
  consent.backOff()
  let audioContext
  try {
    audioContext = new AudioContextCtor()
  } catch {
    throw callError('unavailable', 'Call audio is unavailable in this browser.', 'NotSupportedError')
  }
  const peers = new Map()
  const gains = new Map()
  const pending = []
  // Local tracks, the self-view streams painted for them, and requests in flight.
  const local = { audio: null, video: null, screen: null }
  const selfView = { video: null, screen: null }
  const asking = new Map() // kind -> the on/off the app wants once the device arrives
  let picking = null // the screen picker in flight
  let endsIn = null // whole seconds left, once inside WARN_BEFORE_END_MS
  let selfMeter = null
  let phase = 'starting'
  let startedAt = 0
  let tickTimer = null
  let tiles = []
  let surface = null
  let playback = audioContext.state === 'running' ? 'running' : 'suspended'
  let releaseRecording = null

  function report(peer, error) {
    if (phase === 'ended') return
    channel.event('error', {
      peer: peer || null,
      code: typeof error?.code === 'string' ? error.code : 'provider_error',
      message: typeof error?.message === 'string' && error.message ? error.message : 'The call hit an unexpected problem.',
    })
  }

  function notePlayback() {
    const next = audioContext.state === 'running' ? 'running' : 'suspended'
    if (phase === 'ended' || next === playback) return
    playback = next
    if (phase === 'live') channel.event('playback', { state: next })
  }

  function resumeAudio() {
    if (phase === 'ended' || audioContext.state !== 'suspended') return
    Promise.resolve(audioContext.resume?.()).then(notePlayback, () => {})
  }

  // Safari's page-wide audio session must allow recording before a microphone
  // opens, and only while one is held or being asked for: a listener keeps the
  // ordinary playback session.
  function holdRecording(on) {
    if (on && !releaseRecording) releaseRecording = acquireAudioSession('play-and-record')
    else if (!on && releaseRecording) {
      releaseRecording()
      releaseRecording = null
    }
  }

  const syncRecording = () => holdRecording(phase !== 'ended' && Boolean(local.audio || asking.has('audio')))

  // The shell's own indicator: the question it is asking, what a live call
  // holds, and End. `null` once there is neither.
  function showIndicator() {
    const ask = consent.view()
    const inCall = phase === 'live'
    if (!inCall && !ask) return onIndicator(null)
    const held = (track) => (!track ? 'off' : live(track) ? 'on' : 'muted')
    onIndicator({
      live: inCall,
      audio: held(local.audio),
      video: held(local.video),
      screen: Boolean(local.screen),
      endsIn,
      ask: ask || null,
      end: inCall ? () => end('owner') : null,
    })
  }

  // --- local media

  const localState = () => ({ audio: live(local.audio), video: live(local.video), screen: Boolean(local.screen) })

  function localChanged() {
    if (phase !== 'live') return
    syncRecording()
    for (const peer of peers.values()) peer.sendLocal()
    channel.event('local', localState())
    showIndicator()
    repaint()
  }

  // Applies a change, then tells the app and the peers only if what this side
  // sends really changed; the indicator is refreshed either way.
  function changeLocal(apply) {
    const before = JSON.stringify(localState())
    apply()
    if (JSON.stringify(localState()) !== before) localChanged()
    else showIndicator()
  }

  // A device that is unplugged or whose permission is revoked ends its track.
  // Forget it, so turning that kind on again asks for the device afresh.
  function dropTrack(kind, track) {
    if (local[kind] !== track) return
    track.onended = null
    local[kind] = null
    if (kind === 'audio') {
      if (selfMeter) disconnect(selfMeter.source, selfMeter.analyser)
      selfMeter = null
    } else {
      selfView.video = null
    }
    localChanged()
  }

  function adoptTrack(kind, track) {
    local[kind] = track
    track.onended = () => dropTrack(kind, track)
    if (kind === 'audio') {
      try { selfMeter = createMeter(audioContext, new MediaStreamCtor([track])) } catch { selfMeter = null }
    } else {
      selfView.video = new MediaStreamCtor([track])
    }
  }

  async function acquireMedia() {
    if (!request.audio && !request.video) return {}
    const failures = []
    const attempt = async (audio, video) => {
      // A call cancelled while a prompt was open asks for nothing more.
      if (phase !== 'starting') throw callError('aborted', 'The call ended before its devices arrived.', 'AbortError')
      return mediaDevices.getUserMedia(mediaConstraints(audio, video)).catch((error) => { failures.push(error); return null })
    }
    let stream = await attempt(request.audio, request.video)
    if (stream) return { stream }
    if (!request.audio || !request.video) throw mediaFailure(failures)
    // Keep whichever half works. A refused microphone is not asked about again.
    stream = await attempt(true, false)
    if (stream) return { stream, videoError: deniedMedia(failures[0]) ? 'denied' : 'unavailable' }
    if (deniedMedia(failures[1])) throw mediaFailure(failures)
    stream = await attempt(false, true)
    if (stream) return { stream, audioError: deniedMedia(failures[1]) ? 'denied' : 'unavailable' }
    throw mediaFailure(failures)
  }

  // The owner pressed Start: ask the browser for the devices from that click.
  function startAcquiring() {
    resumeAudio()
    holdRecording(request.audio)
    acquireMedia().then(begin).catch((error) => {
      if (phase === 'ended') return
      teardown()
      channel.error(error)
    })
  }

  function refuseStart(_kinds, why) {
    teardown()
    channel.error(callError('denied', why === 'timeout'
      ? 'The call did not start: nobody answered the request.'
      : 'The call did not start: the owner chose Not now.', 'NotAllowedError'))
  }

  function begin({ stream, audioError, videoError }) {
    if (phase !== 'starting') {
      stopTracks(stream) // Cancelled while the permission prompt was open.
      return
    }
    const [audio] = stream?.getAudioTracks() || []
    const [video] = stream?.getVideoTracks() || []
    if (audio) adoptTrack('audio', audio)
    if (video) adoptTrack('video', video)
    phase = 'live'
    syncRecording()
    startedAt = now()
    tickTimer = env.startInterval(tick, TICK_MS)
    channel.ready({ audio: Boolean(audio), video: Boolean(video), playback, ...(audioError && { audioError }), ...(videoError && { videoError }) })
    showIndicator()
    for (const [action, value] of pending.splice(0)) apply(action, value)
    resumeAudio()
  }

  // A kind the call has no device for is asked of the browser once the owner
  // allows it; the latest on or off applies when the device arrives.
  function askDevice(kind, on) {
    if (asking.has(kind)) {
      asking.set(kind, on)
      return
    }
    if (!on) return
    asking.set(kind, true)
    syncRecording()
    new Promise((resolve) => resolve(mediaDevices.getUserMedia(mediaConstraints(kind === 'audio', kind === 'video')))).then((stream) => {
      const wanted = asking.get(kind)
      asking.delete(kind)
      const track = stream?.getTracks().find((t) => t.kind === kind)
      if (phase !== 'live' || !track || local[kind]) {
        stopTracks(stream)
        syncRecording()
        if (phase === 'live' && !track) report(null, mediaFailure([]))
        return
      }
      for (const other of stream.getTracks()) if (other !== track) other.stop()
      track.enabled = wanted
      adoptTrack(kind, track)
      localChanged()
    }, (error) => {
      asking.delete(kind)
      syncRecording()
      if (phase === 'live') report(null, mediaFailure([error]))
    })
  }

  // Runs from the owner's Allow, so the screen picker opens on that click.
  function turnOn(kinds) {
    changeLocal(() => {
      for (const kind of ['audio', 'video']) {
        if (!kinds[kind]) continue
        if (local[kind]) local[kind].enabled = true
        else askDevice(kind, true)
      }
    })
    if (kinds.screen) pickScreen()
  }

  function refuseDevices(kinds, why) {
    const named = deviceWords(kinds).join(' and ')
    report(null, callError('denied', why === 'timeout'
      ? `Nobody answered the request to turn on the ${named}.`
      : `The owner did not turn on the ${named}.`, 'NotAllowedError'))
  }

  function askOwnerFor(kinds) {
    try {
      consent.devices(kinds, { allow: turnOn, deny: refuseDevices })
    } catch (error) {
      report(null, error)
    }
  }

  // A device the owner has not allowed in this call asks first; muting and
  // unmuting an allowed one does not.
  function setLocal(value) {
    fields(value, ['audio', 'video'], 'call local control')
    for (const kind of ['audio', 'video']) {
      if (value[kind] !== undefined && typeof value[kind] !== 'boolean') throw invalid(`Call local \`${kind}\` must be true or false.`)
    }
    const unallowed = {}
    changeLocal(() => {
      for (const kind of ['audio', 'video']) {
        const on = value[kind]
        if (on === undefined) continue
        if (on && !consent.allowed[kind]) {
          unallowed[kind] = true
          continue
        }
        if (!on) consent.withdraw(kind)
        if (local[kind]) local[kind].enabled = on
        else askDevice(kind, on)
      }
    })
    if (Object.keys(unallowed).length) askOwnerFor(unallowed)
  }

  function stopScreen() {
    picking = null
    consent.withdraw('screen')
    const track = local.screen
    if (!track) return
    local.screen = null
    selfView.screen = null
    stopTracks({ getTracks: () => [track] })
    localChanged()
  }

  function shareScreen(value) {
    fields(value, ['share'], 'call screen control')
    if (typeof value.share !== 'boolean') throw invalid('Call `screen` needs a boolean `share`.')
    if (!value.share) return stopScreen()
    // One screen per call: asking again while sharing or choosing does nothing.
    if (local.screen || picking) return
    if (typeof mediaDevices?.getDisplayMedia !== 'function') {
      throw callError('unavailable', 'Screen sharing is unavailable in this browser.', 'NotSupportedError')
    }
    // Once allowed, sharing again goes straight to the browser's own picker,
    // which itself needs the click in the app that sent this control.
    if (consent.allowed.screen) pickScreen()
    else askOwnerFor({ screen: true })
  }

  function pickScreen() {
    if (local.screen || picking) return
    const pick = {}
    picking = pick
    // Called at once: the browser opens its picker only while the owner's
    // Allow click still activates the shell.
    new Promise((resolve) => resolve(mediaDevices.getDisplayMedia(DISPLAY))).then((stream) => {
      const track = stream?.getVideoTracks()[0]
      if (picking !== pick || phase !== 'live' || !track) {
        stopTracks(stream)
        if (picking === pick) {
          picking = null
          report(null, screenFailure(null))
        }
        return
      }
      picking = null
      for (const other of stream.getTracks()) if (other !== track) other.stop()
      if ('contentHint' in track) track.contentHint = 'detail'
      local.screen = track
      selfView.screen = new MediaStreamCtor([track])
      // The browser's own "Stop sharing" button ends the track.
      track.onended = stopScreen
      localChanged()
    }, (error) => {
      if (picking !== pick) return
      picking = null
      report(null, screenFailure(error))
    })
  }

  // --- peers

  // What each peer link may use of this session.
  const call = {
    env,
    request,
    channel,
    audioContext,
    isLive: () => phase === 'live',
    gainFor: (id) => gains.get(id) ?? 1,
    sending: () => ({ audio: local.audio, video: local.screen || local.video }),
    localState,
    report,
    resumeAudio,
    changed: () => repaint(),
  }

  function connect(value) {
    fields(value, ['peer', 'polite'], 'call connect control')
    const id = requirePeer(value.peer)
    if (typeof value.polite !== 'boolean') throw invalid('Call `connect` needs a boolean `polite` flag.')
    if (peers.has(id)) return
    if (peers.size >= request.maxPeers) {
      throw callError('limit_exceeded', `This app can connect to at most ${request.maxPeers} people at once.`, 'RangeError')
    }
    peers.set(id, createPeerLink(id, value.polite, call))
  }

  function signal(value) {
    fields(value, ['peer', 'data'], 'call signal control')
    const id = requirePeer(value.peer)
    const data = readSignal(value.data)
    const peer = peers.get(id)
    if (!peer) {
      // Only `connect` opens a connection, so a signal can never make the shell
      // send media to someone the app did not choose. Anything else for an
      // unknown peer is stale; a stray offer is reported so the app can see
      // it must connect first.
      if (data.description?.type === 'offer') {
        report(id, invalid('Connect this peer with `polite: true` before relaying its offer.'))
      }
      return
    }
    peer.signal(data)
  }

  function disconnectPeer(value) {
    fields(value, ['peer'], 'call disconnect control')
    const id = requirePeer(value.peer)
    gains.delete(id)
    const peer = peers.get(id)
    if (!peer) return
    peers.delete(id)
    peer.close()
    channel.event('peer', { peer: id, state: 'closed', audio: false, video: false, screen: false })
    repaint()
  }

  function setVolumes(value) {
    fields(value, ['gains'], 'call volume control')
    if (!isPlainObject(value.gains)) throw invalid('Call `gains` must map peer ids to numbers.')
    for (const [key, requested] of Object.entries(value.gains)) {
      const id = readPeer(key)
      if (!id || !isNumber(requested)) {
        report(id, invalid('Call volumes map peer ids to numbers from 0 to 1.'))
      } else if (!gains.has(id) && gains.size >= MAX_GAINS) {
        report(id, callError('limit_exceeded', `At most ${MAX_GAINS} call volumes are remembered.`, 'RangeError'))
      } else {
        // Remembered before a peer's audio arrives, so it starts at this level.
        gains.set(id, clamp(requested, 0, 1))
        const node = peers.get(id)?.audio?.gain
        node?.gain.setTargetAtTime(gains.get(id), audioContext.currentTime, 0.05)
      }
    }
  }

  // --- tiles, levels and the time limit

  const snapshotSelf = () => ({ video: Boolean(local.screen) || live(local.video), screen: Boolean(local.screen) })

  function repaint() {
    if (phase !== 'live') return
    const painted = []
    for (const tile of tiles) {
      // Your own tile shows what you send: the shared screen, else the camera.
      const self = tile.peer === SELF
      const peer = !self && peers.get(tile.peer)
      const shown = self ? snapshotSelf() : peer?.snapshot()
      if (!shown?.video) continue
      const stream = self ? (selfView.screen || selfView.video) : peer.video.stream
      // A screen is letterboxed rather than cropped, and never mirrored.
      painted.push({ ...tile, stream, fit: shown.screen ? 'contain' : 'cover', mirror: tile.mirror ?? (self && !shown.screen) })
    }
    if (!surface && painted.length) surface = createSurface?.() || null
    surface?.paint(painted)
  }

  function tick() {
    // The reviewed ceiling ends a call nobody finished, such as one left
    // running in a visible app after its owner walked away.
    const left = request.maxDurationMs - (now() - startedAt)
    if (left <= 0) return end('time_limit')
    emitLevels()
    const seconds = left <= WARN_BEFORE_END_MS ? Math.ceil(left / 1000) : null
    if (seconds !== endsIn) {
      endsIn = seconds
      showIndicator()
    }
  }

  function emitLevels() {
    const peersLevels = {}
    for (const peer of peers.values()) if (peer.audio) peersLevels[peer.id] = measure(peer.audio)
    const self = selfMeter ? measure(selfMeter) : 0
    if (selfMeter || Object.keys(peersLevels).length) {
      channel.event('levels', { self: live(local.audio) ? self : 0, peers: peersLevels })
    }
  }

  // --- controls and lifecycle

  function apply(action, value) {
    try {
      if (action === 'connect') connect(value)
      else if (action === 'signal') signal(value)
      else if (action === 'disconnect') disconnectPeer(value)
      else if (action === 'volume') setVolumes(value)
      else if (action === 'tiles') { tiles = readTiles(value, 2 * (request.maxPeers + 1)); repaint() }
      else if (action === 'local') setLocal(value)
      else if (action === 'screen') shareScreen(value)
    } catch (error) {
      // Bad payloads and per-peer problems never end the call.
      report(isPlainObject(value) ? readPeer(value.peer) : null, error)
    }
  }

  function teardown() {
    if (phase === 'ended') return
    phase = 'ended'
    pending.length = 0
    asking.clear()
    picking = null
    consent.abandon()
    if (tickTimer != null) env.stopInterval(tickTimer)
    for (const peer of peers.values()) peer.close()
    peers.clear()
    surface?.destroy()
    surface = null
    if (selfMeter) disconnect(selfMeter.source, selfMeter.analyser)
    stopTracks({ getTracks: () => [local.audio, local.video, local.screen].filter(Boolean) })
    audioContext.onstatechange = null
    Promise.resolve(audioContext.close?.()).catch(() => {})
    holdRecording(false)
    showIndicator()
  }

  // `reason` is `finish` (the app), `owner` (the shell's End) or `time_limit`.
  function end(reason) {
    if (phase === 'ended') return
    const durationMs = phase === 'live' ? Math.max(0, Math.round(now() - startedAt)) : 0
    teardown()
    channel.result({ durationMs, reason })
  }

  function control(action, value) {
    if (phase === 'ended') return
    if (action === 'finish') {
      end('finish')
    } else if (action === 'cancel') {
      teardown()
      // Settles after the host's own abort, which reports its own reason.
      Promise.resolve().then(() => channel.error(callError('aborted', 'The call ended because it was cancelled or this app is no longer visible.', 'AbortError')))
    } else if (action === 'audio-resume') {
      resumeAudio()
    } else if (!CONTROLS.has(action)) {
      report(null, invalid(`Unknown media.call control \`${String(action).slice(0, 40)}\`.`))
    } else if (phase === 'starting') {
      // Connections send the local tracks, so they wait for the devices.
      if (pending.length >= MAX_PENDING) report(null, callError('limit_exceeded', 'Too many call controls arrived before the call was ready.'))
      else pending.push([action, value])
    } else {
      apply(action, value)
    }
  }

  audioContext.onstatechange = notePlayback
  // Even listening plays audio and shares network addresses, so every call
  // waits for the owner's Start.
  consent.start({ audio: request.audio, video: request.video, allow: startAcquiring, deny: refuseStart })
  return { control }
}

// The owner's Not now holds for this app's provider, across calls: the app
// cannot raise the prompt again until a back-off passes, 10 s doubling to five
// minutes. A Start or Allow forgives it.
function createRefusals() {
  let count = 0
  let until = -Infinity
  return {
    wait: (at) => Math.max(0, until - at),
    note(at) {
      count += 1
      until = at + Math.min(BACKOFF_MAX_MS, BACKOFF_FIRST_MS * 2 ** (count - 1))
    },
    forgive() {
      count = 0
      until = -Infinity
    },
  }
}

/**
 * `media.call` v1 provider. `mediaDevices` supplies `getUserMedia` and
 * `getDisplayMedia`; `createSurface()` returns the tile painter for the frame;
 * `onIndicator(state)` drives the shell's own indicator and is required: it
 * receives `{live, audio, video, screen, ask, end}` while the call asks the
 * owner something or is live, and `null` otherwise. `ask` is
 * `{start, audio, video, screen, allow, deny}`; `end` is set while live.
 * `setTimeout`/`clearTimeout` time the owner's question.
 */
export function createCallProvider({
  mediaDevices = globalThis.navigator?.mediaDevices,
  RTCPeerConnectionCtor = globalThis.RTCPeerConnection,
  MediaStreamCtor = globalThis.MediaStream,
  AudioContextCtor = globalThis.AudioContext || globalThis.webkitAudioContext,
  createElement = (tag) => globalThis.document?.createElement?.(tag) || null,
  createSurface = null,
  onIndicator = null,
  now = () => globalThis.performance?.now?.() ?? Date.now(),
  setInterval: startInterval = (callback, ms) => globalThis.setInterval(callback, ms),
  clearInterval: stopInterval = (id) => globalThis.clearInterval(id),
  setTimeout: startTimeout = (callback, ms) => globalThis.setTimeout(callback, ms),
  clearTimeout: stopTimeout = (id) => globalThis.clearTimeout(id),
} = {}) {
  const env = { refusals: createRefusals(), mediaDevices, RTCPeerConnectionCtor, MediaStreamCtor, AudioContextCtor, createElement, createSurface, onIndicator, now, startInterval, stopInterval, startTimeout, stopTimeout }
  return {
    version: 1,
    // One call per app frame. Its `active_frame` lifecycle already cancels the
    // call when the app is hidden.
    exclusive: true,
    open({ input, declaration, channel }) {
      return startCall(readRequest(input, declaration), channel, env)
    },
  }
}
