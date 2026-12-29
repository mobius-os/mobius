/**
 * Whether Möbius may offer credits for sale here. Not in the iPhone app: App
 * Review guideline 3.1.1 lets an app sell digital goods only through Apple's
 * in-app purchase, and credits are paid with Stripe. Credits bought elsewhere
 * stay visible and can still be spent there.
 *
 * `openAiSharing` marks the iPhone app. The Android and desktop apps have
 * `MobiusNative` too, without it, and an iPad may call itself a Mac.
 */
export function canBuyCredits(native = globalThis.window?.MobiusNative) {
  return typeof native?.openAiSharing !== 'function'
}
