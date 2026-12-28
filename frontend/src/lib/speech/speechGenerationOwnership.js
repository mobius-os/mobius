export class SpeechGenerationOwnership {
  constructor() {
    this.activeRequestId = ''
  }

  claim(requestId) {
    if (this.activeRequestId) throw new Error('The speech reader is already speaking.')
    this.activeRequestId = requestId
  }

  cancel() {
    this.activeRequestId = ''
  }

  owns(requestId) {
    return this.activeRequestId === requestId
  }

  release(requestId) {
    if (!this.owns(requestId)) return false
    this.activeRequestId = ''
    return true
  }

  /**
   * Hand each chunk of `speech` to `onSamples` until it ends or `requestId` is
   * no longer the one speaking. Both engines hold a single generation, so once
   * another request has started, asking `speech` for one more chunk would take
   * that chunk from the other request.
   */
  async stream(requestId, speech, onSamples) {
    let steps = 0
    for await (const samples of speech) {
      if (!this.owns(requestId)) break
      onSamples(samples)
      steps += 1
      // Yield between small groups of model frames so cancellation and worker
      // control messages are observed without involving the page thread.
      if (steps % 4 === 0) {
        await new Promise((resolve) => setTimeout(resolve, 0))
        if (!this.owns(requestId)) break
      }
    }
  }
}
