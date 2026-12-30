import { startMicrophoneCapture } from './microphoneCapture.js'
import { startCameraCapture } from './cameraCapture.js'
import { readCameraPreviewRect } from './cameraPreview.js'
import { createCallProvider, MEDIA_CALL } from './callSession.js'
import {
  createDeviceAssetCacheProvider,
  DEVICE_ASSET_CACHE,
} from './deviceAssetCache.js'
import {
  createScreenControlProvider,
  SCREEN_CONTROL,
} from './screenControlHost.js'
import {
  createDeviceStorageProvider,
  DEVICE_STORAGE,
} from './deviceStorage.js'
import {
  createLocationTrackingProvider,
  LOCATION_TRACKING,
} from './locationTrackingProvider.js'
import {
  createOwnerRequestAnswerProvider,
  OWNER_REQUEST_ANSWER,
} from './ownerRequestAnswer.js'

export const MICROPHONE_CAPTURE = 'media.microphone.capture'
export const CAMERA_CAPTURE = 'media.camera.capture'
export const SPEECH = 'media.speech'
export const SPEECH_MODELS = 'device.speech-models'

export function createSpeechProvider({
  loadRuntime = () => import('./speech/speechProviderRuntime.js'),
} = {}) {
  return {
    version: 1,
    // Catalog reads do not contend with playback. A new synthesis/model stream
    // is an explicit user intent and replaces stale speech work instead of
    // exposing a generic "already in use" dead end.
    contention({ input, activeInput }) {
      const operation = input?.operation || 'synthesize'
      const activeOperation = activeInput?.operation || 'synthesize'
      if (operation === 'catalog' || activeOperation === 'catalog') return 'share'
      if (operation !== 'synthesize' && operation !== 'model-stream') return 'share'
      return 'replace'
    },
    async open(context) {
      const runtime = await loadRuntime()
      return runtime.openSpeechCapability(context)
    },
  }
}

export function createSpeechModelsProvider({
  appId,
  loadRuntime = () => import('./speech/speechModelsProviderRuntime.js'),
} = {}) {
  return {
    version: 1,
    exclusive: true,
    onDeactivate: 'cancel',
    async open(context) {
      const runtime = await loadRuntime()
      return runtime.openSpeechModelsCapability({ ...context, appId })
    },
  }
}

export function createMicrophoneProvider({
  startCapture = startMicrophoneCapture,
  page = globalThis.document,
} = {}) {
  return {
    version: 1,
    exclusive: true,
    // Navigating away should finish and return the partial recording, matching
    // the visible app's explicit Finish action. Unmount/replacement still uses
    // cancel through capabilityHost.destroy().
    onDeactivate: 'finish',
    async open({ input, declaration, channel }) {
      const declaredMax = Number(declaration?.limits?.max_duration_ms) || 30_000
      const requestedMax = Number(input?.maxDurationMs)
      const maxDurationMs = Math.max(100, Math.min(
        declaredMax,
        Number.isFinite(requestedMax) ? requestedMax : declaredMax,
      ))
      const live = input?.stream === true
      // Live sound can last hours, so it also ends when the page itself is
      // hidden (another phone app, a locked screen), not only this app's pane.
      // Hiding while the browser still asks for the microphone counts too:
      // coming back must not start sound nobody asked for again.
      let capture
      let wasHidden = false
      const endWhenHidden = () => {
        if (!page?.hidden) return
        wasHidden = true
        capture?.stop()
      }
      const stopWatching = () => page?.removeEventListener('visibilitychange', endWhenHidden)
      if (live) {
        page?.addEventListener('visibilitychange', endWhenHidden)
        endWhenHidden()
      }
      try {
        if (!wasHidden) {
          capture = await startCapture({
            maxSeconds: maxDurationMs / 1000,
            onLevel(level) { channel.event('level', level) },
            onSamples: live
              ? (samples) => channel.event('samples', samples, [samples.buffer])
              : undefined,
            keepEcho: input?.keepEcho === true,
          })
        }
        if (wasHidden) {
          capture?.cancel()
          throw new DOMException('Live sound stopped because Möbius was hidden. Start it again.', 'AbortError')
        }
      } catch (error) {
        stopWatching()
        throw error
      }
      // Return the control surface before waiting for the first PCM frame, so
      // the app or lifecycle host can still cancel a stalled startup. The
      // capability itself is not ready until the recorder has received audio.
      capture.ready.then(() => {
        channel.ready({ sampleRate: capture.sampleRate })
        return capture.done
      }).then((result) => {
        const samples = result.samples
        channel.result(
          { samples, sampleRate: result.sampleRate },
          samples?.buffer ? [samples.buffer] : [],
        )
      }).catch((error) => channel.error(error))
        .finally(stopWatching)
      return {
        control(action) {
          if (action === 'finish') capture.stop()
          else if (action === 'cancel') capture.cancel()
        },
      }
    },
  }
}

function cameraRequest(input, declaration) {
  const allowed = new Set(['facingMode', 'maxDurationMs', 'audio'])
  const unknown = Object.keys(input || {}).filter((key) => !allowed.has(key))
  if (unknown.length) {
    throw new TypeError(`Unknown camera capture input: ${unknown.sort().join(', ')}.`)
  }

  const facingMode = input?.facingMode ?? 'environment'
  if (facingMode !== 'environment' && facingMode !== 'user') {
    throw new TypeError('Camera facingMode must be `environment` or `user`.')
  }
  const audio = input?.audio ?? false
  if (typeof audio !== 'boolean') {
    throw new TypeError('Camera audio must be true or false.')
  }

  const declaredDuration = Number(declaration?.limits?.max_duration_ms) || 60_000
  const requestedDuration = input?.maxDurationMs == null
    ? declaredDuration
    : input.maxDurationMs
  if (
    typeof requestedDuration !== 'number'
    || !Number.isFinite(requestedDuration)
    || requestedDuration <= 0
  ) {
    throw new TypeError('Camera maxDurationMs must be a positive number.')
  }
  const maxBytes = Number(declaration?.limits?.max_bytes)
  if (!Number.isFinite(maxBytes) || maxBytes <= 0) {
    throw new TypeError('Camera capture requires a reviewed max_bytes limit.')
  }

  return {
    facingMode,
    audio,
    maxDurationMs: Math.max(100, Math.min(declaredDuration, requestedDuration)),
    maxBytes,
  }
}

export function createCameraProvider({
  startCapture = startCameraCapture,
  onPreview,
} = {}) {
  return {
    version: 1,
    exclusive: true,
    onDeactivate: 'finish',
    open({ input, declaration, channel }) {
      const request = cameraRequest(input, declaration)
      let previewStream = null
      let previewRect = null

      function publishPreview() {
        if (typeof onPreview !== 'function') return
        try {
          onPreview(previewStream && previewRect ? {
            stream: previewStream,
            rect: previewRect,
            facingMode: request.facingMode,
          } : null)
        } catch {}
      }

      const capture = startCapture({
        ...request,
        onProgress(value) { channel.event('progress', value) },
        onPreviewStream(stream) {
          previewStream = stream
          publishPreview()
        },
      })
      capture.ready.then((value) => {
        channel.ready(value)
        return capture.done
      }).then((result) => {
        channel.result(result, result?.bytes ? [result.bytes] : [])
      }).catch((error) => channel.error(error))
      return {
        control(action, value) {
          if (action === 'finish') capture.stop()
          else if (action === 'cancel') capture.cancel()
          else if (action === 'preview-rect') {
            previewRect = readCameraPreviewRect(value)
            publishPreview()
          }
        },
      }
    },
  }
}

export function builtInCapabilityProviders(options = {}) {
  return {
    [DEVICE_ASSET_CACHE]: createDeviceAssetCacheProvider(options.deviceAssets),
    [DEVICE_STORAGE]: createDeviceStorageProvider(options.deviceStorage),
    [CAMERA_CAPTURE]: createCameraProvider(options.camera),
    [LOCATION_TRACKING]: createLocationTrackingProvider(options.locationTracking),
    [MEDIA_CALL]: createCallProvider(options.call),
    [MICROPHONE_CAPTURE]: createMicrophoneProvider(options.microphone),
    [OWNER_REQUEST_ANSWER]: createOwnerRequestAnswerProvider(options.ownerRequestAnswer),
    [SPEECH]: createSpeechProvider(options.speech),
    [SPEECH_MODELS]: createSpeechModelsProvider({
      appId: options.deviceAssets?.appId,
      ...options.speechModels,
    }),
    [SCREEN_CONTROL]: createScreenControlProvider(options.screenControl),
  }
}
