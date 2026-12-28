/** Settings → Session, only in a Möbius phone app that asks for consent to AI data sharing (iOS):
 * opens the app's own screen, where the user sees what is shared and can take the consent back.
 * The app shows it in place of this page, and loads the page again if they keep sharing. */
import ShieldCheck from 'lucide-react/dist/esm/icons/shield-check.mjs'

export default function AiSharingRow({ native = globalThis.window?.MobiusNative }) {
  if (typeof native?.openAiSharing !== 'function') return null
  return (
    <button type="button" className="settings-item" onClick={() => native.openAiSharing()}>
      <span className="settings-item__icon" aria-hidden="true"><ShieldCheck width={18} height={18} /></span>
      <span className="settings-item__body">
        <span className="settings-item__title">AI data sharing</span>
        <span className="settings-item__sub">What AI companies receive, and how to stop</span>
      </span>
    </button>
  )
}
