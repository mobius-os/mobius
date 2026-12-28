/* CopiedPhotoOffer — a small "Paste photo" above the message box while a photo
 * was just copied. It draws nothing the rest of the time. */
import { useEffect, useId, useRef, useState, useSyncExternalStore } from 'react'
import { ImageSquare, X } from '@openai/apps-sdk-ui/components/Icon'
import { keepTypingFocus } from '../../lib/softKeyboard.js'
import { clipboardReadingBlocked, copiedPhoto, readCopiedPhotos } from './copiedPhoto.js'

const PROBLEMS = {
  blocked: 'Clipboard access is off for Möbius. Allow it in your browser’s site settings.',
  unreadable: 'Couldn’t read that photo. Try again.',
}

function Offer({ onAddFiles }) {
  const [reading, setReading] = useState(false)
  const [problem, setProblem] = useState(null)
  const problemId = useId()
  // Where the photo goes is decided when it arrives; null once this chat's
  // offer is gone, so a slow read never lands in another chat.
  const addFilesRef = useRef(null)
  useEffect(() => {
    addFilesRef.current = onAddFiles
    return () => { addFilesRef.current = null }
  }, [onAddFiles])

  async function paste() {
    if (reading) return
    setReading(true)
    setProblem(null)
    try {
      const photos = await readCopiedPhotos()
      if (!addFilesRef.current) return
      if (photos.length) addFilesRef.current(photos)
      copiedPhoto.forget()
    } catch (error) {
      if (error?.name !== 'NotAllowedError') setProblem('unreadable')
      // The permission question closed without an answer leaves the offer as it was.
      else if (await clipboardReadingBlocked()) setProblem('blocked')
    } finally {
      setReading(false)
    }
  }

  return (
    // Its buttons leave the keyboard as it is, up or down.
    <div className="chat__photo-offer" role="group" aria-label="Copied photo" onPointerDown={keepTypingFocus}>
      <button type="button" className="chat__photo-offer-paste" onClick={paste}
        aria-disabled={reading || undefined} aria-describedby={problem ? problemId : undefined}>
        <ImageSquare width={16} height={16} aria-hidden="true" />
        Paste photo
      </button>
      <button type="button" className="chat__photo-offer-dismiss" onClick={copiedPhoto.forget} aria-label="Dismiss copied photo">
        <X width={14} height={14} aria-hidden="true" />
      </button>
      {problem && <p id={problemId} className="chat__photo-offer-problem" role="alert">{PROBLEMS[problem]}</p>}
    </div>
  )
}

export default function CopiedPhotoOffer({ onAddFiles }) {
  const copy = useSyncExternalStore(copiedPhoto.subscribe, copiedPhoto.current, () => null)
  // A newer copy is a new offer: nothing of the last one's problem carries over.
  return copy === null ? null : <Offer key={copy} onAddFiles={onAddFiles} />
}
