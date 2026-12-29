import { SPEECH_RUNTIME } from '../speechWorkerAsset.js'

// Runs the encoder in its own worker, for one recording, and gives its memory
// (about 100 MB) back as soon as the print is made. It is the speech engine's
// worker script, which already runs wherever that engine does.

/** The voice print of 24 kHz mono `samples`. `onProgress` gets 0…100. */
export function voicePrintInWorker({ encoder, samples, signal, onProgress }) {
  return new Promise((resolve, reject) => {
    const worker = new Worker(SPEECH_RUNTIME.worker)
    const cancel = () => settle(reject, new DOMException('Copying stopped.', 'AbortError'))
    function settle(finish, value) {
      signal?.removeEventListener('abort', cancel)
      worker.terminate()
      finish(value)
    }
    worker.onmessage = ({ data }) => {
      if (data.type === 'copy-progress') onProgress?.(data.percent)
      else if (data.type === 'copy-complete') settle(resolve, data.print)
      else if (data.type === 'worker-error') settle(reject, new Error(data.error.message))
    }
    worker.onerror = (event) => settle(reject, new Error(
      event.message || 'This device could not copy the voice. Close other apps and try again.',
    ))
    if (signal?.aborted) cancel()
    else {
      signal?.addEventListener('abort', cancel, { once: true })
      worker.postMessage({ type: 'copy-voice', encoder, samples }, [encoder.buffer])
    }
  })
}
