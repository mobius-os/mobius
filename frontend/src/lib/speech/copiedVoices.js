import { copiedVoiceBytes, readVoicePrint, voicePrintFrames } from './voiceCopy/voicePrint.js'

// Voices copied from a recording, as this device keeps them. A copy is a voice
// print of about 15 KB, never the recording: Voice stores that on the owner's
// Möbius, and hands each device the print to read with.

const LIBRARY_KEY = 'mobius:speech:copied-voices:v1'
export const MAX_COPIED_VOICES = 12
const ID = /^[a-z0-9-]{8,64}$/i

function speechError(message, code = 'invalid_request') {
  const error = new Error(message)
  error.code = code
  error.name = code === 'invalid_request' ? 'TypeError' : 'CapabilityError'
  return error
}

const named = (value) => Boolean(value) && ID.test(value.id) && typeof value.name === 'string'

/** `{ id, name, print }` if it is one a device can speak with, else null. */
function reviewed(value) {
  if (!named(value) || !readVoicePrint(value.print)) return null
  return Object.freeze({
    id: value.id,
    name: value.name.trim().slice(0, 40) || 'My voice',
    print: value.print,
    voiceBytes: copiedVoiceBytes(voicePrintFrames(value.print)),
  })
}

/** The copied voices on this device, oldest first. */
export function copiedVoices(storage = globalThis.localStorage) {
  let saved
  try { saved = JSON.parse(storage?.getItem?.(LIBRARY_KEY) || '[]') } catch { return [] }
  return Array.isArray(saved) ? saved.map(reviewed).filter(Boolean) : []
}

function keep(storage, voices) {
  try {
    storage.setItem(LIBRARY_KEY, JSON.stringify(voices.map(({ id, name, print }) => ({ id, name, print }))))
  } catch {
    throw speechError('This device has no room left to save a voice.', 'storage')
  }
}

/** The other copied voices here, if `{ id, name }` can join them. Throws if it cannot. */
export function roomForCopiedVoice(value, storage = globalThis.localStorage) {
  if (!named(value)) throw speechError('That copied voice could not be read.')
  const others = copiedVoices(storage).filter((item) => item.id !== value.id)
  if (others.length >= MAX_COPIED_VOICES) {
    throw speechError('Remove a copied voice before adding another.', 'limit')
  }
  return others
}

/** Adds a copied voice, or replaces the one with the same id. */
export function saveCopiedVoice(value, storage = globalThis.localStorage) {
  const voice = reviewed(value)
  if (!voice) throw speechError('That copied voice could not be read.')
  keep(storage, [...roomForCopiedVoice(voice, storage), voice])
  return voice
}

export function forgetCopiedVoice(id, storage = globalThis.localStorage) {
  keep(storage, copiedVoices(storage).filter((voice) => voice.id !== id))
}
