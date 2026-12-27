import initPhononRuntime, { Model } from './phononRuntime.js'

// Gradium's Phonon behind the speaker shape the worker drives (see
// `pocketSpeaker` in pocketTtsWorkerEntry.js for the other one).

// Selects how numbers, dates and symbols are read out. The shipped checkpoint
// speaks English only.
const LANGUAGE = 'en'
// The default of Gradium's own packages. A fixed seed reads the same text the
// same way every time.
const SEED = 4242424242424242n
// What the runtime throws for text it reads out as nothing, such as an emoji
// or a dash on its own. It does speak symbols like "%" and "&", so only the
// runtime knows which text that is.
const NOTHING_TO_SAY = 'nothing to synthesize: the text is empty'

/** Load the runtime binary; `source` is its URL (or, in tests, its bytes). */
export function preparePhonon(source) {
  return initPhononRuntime({ module_or_path: source })
}

/** @param {Record<'model'|'tokenizer'|'config'|'voice', Uint8Array>} assets */
export async function phononSpeaker(assets) {
  const model = await Model.load(
    assets.model, assets.tokenizer, assets.config, 'q8', LANGUAGE, 'default', undefined, 'cpu',
  )
  const voice = model.add_voice(assets.voice)
  await model.flush()
  return {
    sampleRate: model.sample_rate(),
    /** Audio for `text`, one 80 ms Float32Array at a time. */
    async* speak(text, temperature) {
      // Phonon splits long text into sentence groups itself; each one is a
      // `next_chunk`, generated to its end by `generation_step`.
      try {
        model.start_generation(voice, text, temperature, SEED)
      } catch (error) {
        // Silence, so the rest of the document is still read.
        if (String(error?.message ?? error).includes(NOTHING_TO_SAY)) return
        throw error
      }
      while (model.next_chunk() !== undefined) {
        for (;;) {
          const samples = await model.generation_step()
          if (samples === undefined) break
          yield samples
        }
      }
    },
    free() { model.free() },
  }
}
