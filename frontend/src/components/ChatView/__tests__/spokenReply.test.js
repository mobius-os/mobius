// The spoken companion of a reply: what counts as one, that Copy never leaks
// it, which voice reads it, and the player's life from first tap to silence.
import test from 'node:test'
import assert from 'node:assert/strict'
import { tokenize } from '../markdown/markdownParser.js'
import { speechFromToken, withoutSpeech } from '../markdown/speechCarrier.js'
import { messageCopyText, replyProse } from '../messageCopy.js'
import { chooseVoice, unspokenLanguage } from '../spokenReply/voiceChoice.js'
import { createSpokenReplyPlayer } from '../spokenReply/spokenReplyPlayer.js'

const speech = (text, locale = 'en-GB') => ({ version: 1, locale, segments: [{ kind: 'summary', text }] })
const carrier = document => `<section data-chat-speech hidden>
  <script type="application/mobius-speech+json">
  ${JSON.stringify(document)}
  </script>
</section>`
const spokenIn = markdown => tokenize(markdown).map(speechFromToken).filter(Boolean)

test('a reply carries speech only in a complete, valid spoken companion', () => {
  const document = speech('Hello there.')
  assert.deepEqual(spokenIn(`The answer.\n\n${carrier(document)}`), [document])
  assert.deepEqual(spokenIn(`The answer.\n\n${carrier(document).slice(0, 90)}`), [], 'still streaming')
  assert.deepEqual(spokenIn(carrier({ version: 1, segments: [{ text: ' ' }] })), [], 'nothing to say')
  assert.deepEqual(spokenIn(carrier({ version: 2, segments: [{ text: 'Hi' }] })), [], 'another version')
  assert.deepEqual(spokenIn(`\`\`\`html\n${carrier(document)}\n\`\`\``), [], 'quoted as code')
})

test('copying a reply never includes its spoken companion', () => {
  const content = `The **answer**.\n\n${carrier(speech('Spoken words.'))}`
  assert.equal(messageCopyText({ role: 'assistant', content }), 'The **answer**.')
  assert.deepEqual(replyProse([{ role: 'assistant', blocks: [{ type: 'text', content }] }]),
    [{ message: 0, block: 0, markdown: 'The **answer**.' }])
  assert.deepEqual(replyProse([{ role: 'assistant', content: carrier(speech('Only spoken.')) }]), [])
  const quoted = `\`\`\`html\n${carrier(speech('Quoted.'))}\n\`\`\``
  assert.equal(withoutSpeech(quoted), quoted)
})

const model = (id, language, state = 'missing', extra = {}) => ({ id, name: id, language, state, totalBytes: 100, cachedBytes: 0, ...extra })

test('the selected voice reads a reply in its language, another ready voice reads its own', () => {
  const catalog = {
    activeModelId: 'alba',
    models: [model('jean', 'English', 'ready'), model('alba', 'English', 'ready'), model('juergen', 'German', 'ready'), model('lola', 'Spanish')],
  }
  assert.equal(chooseVoice(catalog, 'en-GB').voice.id, 'alba')
  assert.equal(chooseVoice(catalog, 'de').voice.id, 'juergen')
  assert.equal(chooseVoice(catalog, 'fr').voice.id, 'alba', 'a language with no voice uses the selected one')
  assert.equal(chooseVoice(catalog, undefined).voice.id, 'alba')
  const spanish = chooseVoice(catalog, 'es-ES')
  assert.equal(spanish.voice, null)
  assert.deepEqual(spanish.offers.map(voice => voice.id), ['lola'])
  assert.equal(spanish.fallback.id, 'alba')
  assert.equal(unspokenLanguage('fr-FR'), 'French')
  assert.equal(unspokenLanguage('pt-BR'), '')
})

const settle = () => new Promise(resolve => setTimeout(resolve, 5))
const deferred = () => {
  const promise = {}
  promise.done = new Promise((resolve, reject) => Object.assign(promise, { resolve, reject }))
  return promise
}

/** A player over a fake device: `voices` is its catalogue, and the test ends
 *  each download, reading and sound itself. */
function device(voices) {
  const contexts = []
  const readings = []
  const downloads = []
  const player = createSpokenReplyPlayer({
    createContext() {
      const context = {
        state: 'suspended', currentTime: 0, sources: [],
        resume: async () => { context.state = 'running' },
        suspend: async () => { context.state = 'suspended' },
        close: async () => { context.state = 'closed' },
        createBuffer: (channels, length, rate) => ({ duration: length / rate, copyToChannel() {} }),
        createBufferSource() {
          const source = { connect() {}, start() {}, stop() {} }
          context.sources.push(source)
          return source
        },
      }
      contexts.push(context)
      return context
    },
    loadModules: async () => ({
      limits: {},
      speechModelCatalog: async () => ({ activeModelId: 'alba', models: voices }),
      installSpeechModel(id, options) {
        const download = { id, options, ...deferred() }
        options.signal.addEventListener('abort', () => download.reject(options.signal.reason))
        downloads.push(download)
        return download.done
      },
      synthesizeSpeech(options) {
        const reading = { options, ...deferred() }
        options.signal.addEventListener('abort', () => reading.reject(options.signal.reason))
        readings.push(reading)
        return { result: reading.done }
      },
    }),
  })
  return { player, contexts, readings, downloads, phase: () => player.snapshot().phase }
}

const reply = (key, text = 'Hello.') => ({ key, document: speech(text) })

test('a ready voice reads, pauses, resumes and ends only when the last sound has played', async () => {
  const { player, contexts, readings, phase } = device([model('alba', 'English', 'ready')])
  player.attach('a')
  player.listen(reply('a'))
  assert.equal(contexts[0].state, 'running', 'audio starts inside the tap')
  await settle()
  assert.equal(phase(), 'loading')
  readings[0].options.onAudio(new Float32Array(2400))
  assert.equal(phase(), 'playing')
  await player.togglePause()
  assert.equal(phase(), 'paused')
  await player.togglePause()
  readings[0].resolve()
  await settle()
  assert.equal(phase(), 'playing', 'generated, but still being heard')
  contexts[0].sources[0].onended()
  assert.equal(phase(), 'idle')
  assert.equal(contexts[0].state, 'closed')
})

test('without a voice, setup opens; the chosen voice downloads and reads the reply', async () => {
  const { player, readings, downloads, phase } = device([model('alba', 'English'), model('jean', 'English')])
  player.attach('a')
  await player.listen(reply('a'))
  assert.equal(phase(), 'setup')
  const voice = player.snapshot().offers[1]
  player.downloadAndListen({ ...reply('a'), voice, appId: 103 })
  await settle()
  downloads[0].options.onProgress({ downloadedBytes: 40, totalBytes: 100 })
  assert.equal(player.snapshot().percent, 40)
  player.stop()
  assert.equal(phase(), 'downloading', 'only Cancel ends a download')
  downloads[0].resolve()
  await settle()
  assert.equal(readings[0].options.modelId, 'jean')
  assert.equal(phase(), 'loading')
})

test('a cancelled or failed download returns to setup, and only a failure explains itself', async () => {
  const { player, downloads, phase } = device([model('alba', 'English'), model('jean', 'English')])
  player.attach('a')
  await player.listen(reply('a'))
  const voice = player.snapshot().offers[1]
  player.downloadAndListen({ ...reply('a'), voice, appId: 103 })
  await settle()
  player.cancelDownload()
  await settle()
  assert.equal(phase(), 'setup')
  assert.equal(player.snapshot().error, '')
  assert.equal(player.snapshot().picked, 'jean', 'their choice is kept')
  player.downloadAndListen({ ...reply('a'), voice, appId: 103 })
  await settle()
  downloads[1].reject(new Error('network'))
  await settle()
  assert.equal(phase(), 'setup')
  assert.match(player.snapshot().error, /download stopped/)
})

test('a download outlives its chat, but does not start talking to an empty room', async () => {
  const { player, readings, downloads, phase } = device([model('alba', 'English')])
  const leave = player.attach('a')
  await player.listen(reply('a'))
  player.downloadAndListen({ ...reply('a'), voice: player.snapshot().offers[0], appId: 103 })
  await settle()
  leave()
  await settle()
  assert.equal(downloads[0].options.signal.aborted, false)
  downloads[0].resolve()
  await settle()
  assert.equal(phase(), 'idle')
  assert.equal(readings.length, 0)
})

test('listening to another reply takes over the reading, or the waiting download', async () => {
  const ready = device([model('alba', 'English', 'ready')])
  ready.player.listen(reply('a'))
  await settle()
  ready.player.listen(reply('b'))
  await settle()
  assert.equal(ready.readings[0].options.signal.aborted, true)
  assert.equal(ready.player.snapshot().key, 'b')

  const { player, readings, downloads } = device([model('alba', 'English')])
  player.attach('b')
  await player.listen(reply('a'))
  player.downloadAndListen({ ...reply('a'), voice: player.snapshot().offers[0], appId: 103 })
  await settle()
  player.listen(reply('b', 'The second one.'))
  assert.equal(player.snapshot().key, 'b')
  downloads[0].resolve()
  await settle()
  assert.equal(downloads.length, 1)
  assert.equal(readings[0].options.document.segments[0].text, 'The second one.')
})

test('the last tap wins between pause and resume, and the control follows what the browser does', async () => {
  const { player, contexts, readings, phase } = device([model('alba', 'English', 'ready')])
  player.attach('a')
  player.listen(reply('a'))
  await settle()
  readings[0].options.onAudio(new Float32Array(10))
  const [context] = contexts
  player.togglePause()
  assert.equal(phase(), 'paused', 'shown with the tap')
  player.togglePause()
  await settle()
  assert.equal(phase(), 'playing')

  context.state = 'interrupted'
  context.onstatechange()
  assert.equal(phase(), 'paused', 'a phone call silenced it')
  context.resume = async () => { throw new Error('still on the call') }
  await player.togglePause()
  assert.equal(phase(), 'paused')
})

test('a fallback voice reads a reply its language has no downloaded voice for', async () => {
  const { player, readings, phase } = device([model('alba', 'English', 'ready'), model('lola', 'Spanish')])
  player.attach('a')
  const spanish = { key: 'a', document: speech('Hola.', 'es') }
  await player.listen(spanish)
  assert.equal(phase(), 'setup')
  player.listen({ ...spanish, voice: player.snapshot().fallback })
  await settle()
  assert.equal(readings[0].options.modelId, 'alba')
})

test('leaving the chat stops the voice; re-rendering its block does not', async () => {
  const { player, readings, phase } = device([model('alba', 'English', 'ready')])
  const leave = player.attach('a')
  player.listen(reply('a'))
  await settle()
  readings[0].options.onAudio(new Float32Array(10))
  leave()
  const leaveAgain = player.attach('a')
  await settle()
  assert.equal(phase(), 'playing')
  leaveAgain()
  await settle()
  assert.equal(phase(), 'idle')
  assert.equal(readings[0].options.signal.aborted, true)
})
