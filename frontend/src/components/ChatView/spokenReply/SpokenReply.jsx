/* The Listen control an agent adds to a reply it was asked to read aloud, and
   the voice setup it opens on a device that has no voice yet. */
import { useCallback, useContext, useEffect, useId, useRef, useState, useSyncExternalStore } from 'react'
import { PauseSm, PlaySm, StopSm, X } from '@openai/apps-sdk-ui/components/Icon'
import { appQueries } from '../../../hooks/queries.js'
import Button from '../../ui/Button.jsx'
import Spinner from '../../ui/Spinner.jsx'
import { findAppStoreApp } from '../../../lib/appRecovery.js'
import { ChatSurfaceHiddenContext } from '../chatSurfaceHiddenContext.js'
import { AppLink, installedApp } from '../markdown/AppBlockParts.jsx'
import { useKeptFocus } from '../markdown/blockFocus.js'
import { SpokenReplyContext } from './spokenReplyContext.js'
import { spokenReplyPlayer as player } from './spokenReplyPlayer.js'
import { remainingBytes, unspokenLanguage, voiceLanguage } from './voiceChoice.js'
import './SpokenReply.css'

const SPOKEN_CHARS_PER_SECOND = 15

function spokenLength(document) {
  const chars = document.segments.reduce((total, segment) => total + (segment?.text?.length || 0), 0)
  const seconds = Math.max(5, Math.round(chars / SPOKEN_CHARS_PER_SECOND / 5) * 5)
  return seconds < 60 ? `About ${seconds} seconds` : `About ${Math.round(seconds / 60)} min`
}

const megabytes = bytes => `${Math.max(1, Math.round(bytes / 1_048_576))} MB`

/** One short recording at a time, so voices can be compared before any
 *  download. */
function useVoiceSample(appId) {
  const audio = useRef(null)
  const [playing, setPlaying] = useState('')
  const stop = () => {
    audio.current?.pause()
    audio.current = null
    setPlaying('')
  }
  useEffect(() => () => audio.current?.pause(), [])
  const toggle = voice => {
    stop()
    if (playing === voice.id) return
    const next = new window.Audio(`/app-assets/by-id/${appId}/voice-samples/${voice.id}.wav`)
    const ended = () => { if (audio.current === next) stop() }
    audio.current = next
    next.onended = ended
    next.onerror = ended
    setPlaying(voice.id)
    next.play().catch(ended)
  }
  return { playing, toggle, stop }
}

function VoiceSetup({ speech, spoken, onReady, onInternalNav }) {
  const apps = appQueries.list.useQuery()
  const voiceApp = installedApp(apps.data, 'voice')
  const store = findAppStoreApp(apps.data)
  // Setup reaches its full height once the installed apps are known.
  const ready = Boolean(apps.data)
  useEffect(() => { if (ready) onReady() }, [ready, onReady])
  const titleId = useId()
  const [chosenId, setChosenId] = useState(speech.picked)
  const sample = useVoiceSample(voiceApp?.id)
  const { offers, fallback, error } = speech
  const chosen = offers.find(voice => voice.id === chosenId) || offers[0]
  const missing = unspokenLanguage(spoken.document.locale)
  const language = voiceLanguage(spoken.document.locale)

  if (!voiceApp) {
    const title = ready ? 'Add Voice to listen' : apps.isError ? 'Voices could not be checked' : 'Checking for voices…'
    return <div className="spoken-setup" role="group" aria-labelledby={titleId}>
      <p className="spoken-setup__title" id={titleId}>{title}</p>
      {ready ? <p className="spoken-setup__note">Replies are read by the Voice app. Get it from the App Store, then tap Listen again.</p> : null}
      <div className="spoken-setup__actions">
        <Button variant="ghost" onClick={player.stop}>Not now</Button>
        {store ? <AppLink className="m-btn" href={`/shell/?app=${store.id}`} onInternalNav={onInternalNav}>Open App Store</AppLink> : null}
      </div>
    </div>
  }

  const resuming = chosen?.cachedBytes > 0
  return <div className="spoken-setup" role="group" aria-labelledby={titleId}>
    <p className="spoken-setup__title" id={titleId}>{fallback && language ? `Choose a ${language} voice` : 'Choose a voice'}</p>
    <p className="spoken-setup__note">
      {missing ? `There is no ${missing} voice yet, so an English one will read this. ` : ''}
      It downloads once, then reads right on this device.
    </p>
    <div className="spoken-setup__voices" role="radiogroup" aria-labelledby={titleId}>
      {offers.map(voice => <div className="spoken-voice" key={voice.id}>
        <label className="spoken-voice__choice">
          <input type="radio" name={titleId} value={voice.id} checked={voice.id === chosen?.id}
            onChange={() => setChosenId(voice.id)} />
          <span>{voice.name}</span>
        </label>
        <button type="button" className="spoken-voice__sample" onClick={() => sample.toggle(voice)}
          aria-label={sample.playing === voice.id ? `Stop ${voice.name}` : `Hear ${voice.name}`}>
          {sample.playing === voice.id ? <StopSm width={20} height={20} /> : <PlaySm width={20} height={20} />}
        </button>
      </div>)}
    </div>
    {error ? <p className="spoken-setup__error" role="alert">{error}</p> : null}
    <div className="spoken-setup__actions">
      <AppLink className="spoken-setup__more" href="/shell/?app=voice" onInternalNav={onInternalNav}>More in Voice</AppLink>
      {fallback
        ? <Button variant="ghost" onClick={() => { sample.stop(); player.listen({ ...spoken, voice: fallback }) }}>Use {fallback.name}</Button>
        : <Button variant="ghost" onClick={player.stop}>Not now</Button>}
      <Button disabled={!chosen} onClick={() => {
        sample.stop()
        player.downloadAndListen({ ...spoken, voice: chosen, appId: voiceApp.id })
      }}>{resuming ? 'Continue' : 'Download'} · {megabytes(remainingBytes(chosen))}</Button>
    </div>
  </div>
}

function VoiceDownload({ speech }) {
  return <div className="spoken-setup" role="group" aria-label={`Downloading ${speech.voice.name}`}>
    <p className="spoken-setup__title">Downloading {speech.voice.name}<span className="spoken-setup__percent">{speech.percent}%</span></p>
    <progress className="spoken-setup__progress" max="100" value={speech.percent} aria-label={`Downloading ${speech.voice.name}`} />
    <div className="spoken-setup__actions">
      <p className="spoken-setup__note">It starts reading when it’s ready. You can keep chatting.</p>
      <Button variant="ghost" onClick={player.cancelDownload}>Cancel</Button>
    </div>
  </div>
}

const Bars = () => <span className="spoken-reply__bars" aria-hidden="true"><i /><i /><i /></span>

/** The control's own row: Listen, and while it reads, Pause and Stop. */
function ListenControl({ speech, spoken, onListen }) {
  const { phase } = speech
  const speaking = phase === 'playing' || phase === 'paused'
  const waiting = phase === 'checking' || phase === 'loading'
  const label = { playing: 'Pause', paused: 'Resume', checking: 'Stop', loading: 'Stop', error: 'Try again' }[phase] || 'Listen'
  const detail = phase === 'playing' ? speech.voice.name
    : phase === 'paused' ? 'Paused'
      : phase === 'loading' ? `Getting ${speech.voice.name} ready…`
        : phase === 'checking' ? 'Getting ready…'
          : phase === 'error' ? '' : spokenLength(spoken.document)
  return <div className="spoken-reply">
    <div className="spoken-reply__row">
      <button type="button" className="spoken-reply__main"
        onClick={speaking ? player.togglePause : waiting ? player.stop : onListen}>
        <span className="spoken-reply__icon" aria-hidden="true">
          {phase === 'playing' ? <PauseSm width={20} height={20} /> : waiting ? <Spinner size={16} /> : <PlaySm width={20} height={20} />}
        </span>
        <span className="spoken-reply__label">{label}</span>
        {detail ? <span className="spoken-reply__detail">{detail}</span> : null}
        {phase === 'playing' ? <Bars /> : null}
      </button>
      {speaking ? <button type="button" className="spoken-reply__stop" onClick={player.stop} aria-label="Stop reading">
        <X width={16} height={16} /></button> : null}
    </div>
    {phase === 'error' ? <p className="spoken-reply__error" role="alert">{speech.error}</p> : null}
  </div>
}

export default function SpokenReply({ document, onInternalNav }) {
  const reveal = useContext(SpokenReplyContext)
  const hidden = useContext(ChatSurfaceHiddenContext)
  // The words are the reply's identity: the same reply in two panes shows one
  // state, and a re-rendered block keeps its own.
  const key = JSON.stringify(document)
  const current = useSyncExternalStore(player.subscribe, player.snapshot, player.snapshot)
  // A chat stays mounted behind another project tab or a full-screen app.
  useEffect(() => hidden ? undefined : player.attach(key), [key, hidden])
  // Focus outlives a control that is replaced under it.
  const [root, setRoot] = useState(null)
  useKeptFocus(root)
  const speech = current.key === key ? current : { phase: 'idle' }
  const { phase } = speech
  const spoken = { key, document }

  // Setup is taller than the control, so it opens in full view rather than
  // behind the composer; but only for the tap that asked for it.
  const opening = useRef(false)
  useEffect(() => { if (phase !== 'checking' && phase !== 'setup') opening.current = false }, [phase])
  const showSetup = useCallback(() => {
    if (opening.current && root) reveal?.(root)
    opening.current = false
  }, [reveal, root])

  if (!reveal) return null
  return <div className="spoken" ref={setRoot}>
    {phase === 'setup' ? <VoiceSetup speech={speech} spoken={spoken} onReady={showSetup} onInternalNav={onInternalNav} />
      : phase === 'downloading' ? <VoiceDownload speech={speech} />
        : <ListenControl speech={speech} spoken={spoken} onListen={() => {
          opening.current = true
          player.listen(spoken)
        }} />}
  </div>
}
